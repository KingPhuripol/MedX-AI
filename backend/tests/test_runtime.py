"""The Case Graph runtime in the backend: compile jobs, the Postgres RunStore, the runner, Regenerate,
the queue and the Gateway adapters. Synthetic data only; model calls go to a fake ModelPort.

The runtime is off in the app the `client` fixture builds; these tests make their own `Runtime` on the
app's sessionmaker and drive it on the app's event loop (`client.portal`), like test_events does.
"""

import asyncio
import json
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import boto3
import pytest
from botocore.config import Config as BotoConfig
from medx_contracts import FileRef, NodeStatus
from medx_contracts.common import stable_hash
from medx_contracts.graph import ProviderRef
from medx_contracts.model_io import (
    AbstainResponse,
    CareResponse,
    DepartmentResponse,
    ReaderResponse,
    RunContext,
    to_outputs,
)
from medx_contracts.nodes import NodeKind, ReasoningTask
from medx_contracts.outputs import Finding
from medx_gateway import CallAttempt, CallOutcome, CallStatus
from medx_gateway.files import FileRefused, FileStorageUnavailable
from medx_graph import (
    CacheScope,
    ExecutorConfig,
    FailureKind,
    LeaseLost,
    ModelResult,
    NodeFailure,
    default_registry,
    demo_profile,
    output_id_prefix,
    t1_registry,
)
from sqlalchemy import select

from medx_backend import checkpoints, live, models, store
from medx_backend.runtime import jobs, runner
from medx_backend.runtime import runstore as runstore_module
from medx_backend.runtime.gateway import (
    GatewayModelPort,
    PostgresCallSink,
    S3FileResolver,
    rules_only_gateway,
    runtime_profile,
)
from medx_backend.runtime.runner import Runtime
from medx_backend.runtime.runstore import PostgresRunStore
from medx_backend.seed import demo_png

from .conftest import login
from .pharmacy_fixtures import ALPHA_INGREDIENT, TMT_RELEASE, assert_reference_screening, selected_medications
from .test_events import parse

ENC = "enc-rt-1"


# ---------------------------------------------------------------- helpers


class FakeModel:
    """A ModelPort scripted per node_id: "ok" (default), "abstain", an asyncio.Event to wait on, or a
    NodeFailure to return. Records every call's node and graph."""

    def __init__(self, script: dict | None = None, delay: float = 0.0) -> None:
        self.script = {k: list(v) for k, v in (script or {}).items()}
        self.delay = delay
        self.calls: list[tuple[str, str]] = []
        self.started: defaultdict[str, asyncio.Event] = defaultdict(asyncio.Event)

    def count(self, node_id: str, graph_id: str | None = None) -> int:
        return sum(1 for g, n in self.calls if n == node_id and graph_id in (None, g))

    async def run_node(self, provider: ProviderRef, ctx: RunContext, inputs: list, *, max_calls: int = 2,
                       call_id_sink: list[str] | None = None) -> ModelResult:
        self.calls.append((ctx.graph_id, ctx.node_id))
        call_id = f"fake-{len(self.calls)}"
        if call_id_sink is not None:
            call_id_sink.append(call_id)
        self.started[ctx.node_id].set()
        queue = self.script.get(ctx.node_id, [])
        action = queue.pop(0) if queue else "ok"
        if isinstance(action, NodeFailure):
            return ModelResult(problem=action, call_ids=[call_id])
        if isinstance(action, asyncio.Event):
            await action.wait()
        await asyncio.sleep(self.delay)
        response = AbstainResponse(reason="unclear", missing_data=["x"]) if action == "abstain" else _reply(ctx, inputs)
        outputs, problems = to_outputs(response, ctx, inputs)
        assert not problems, problems
        return ModelResult(outputs=outputs, abstained=action == "abstain", call_ids=[call_id])


def _reply(ctx: RunContext, inputs: list):
    cites = [getattr(x, "item_id", None) or x.output_id for x in inputs]
    if ctx.kind is NodeKind.REASONING:
        if ctx.task is ReasoningTask.DEPARTMENT:
            return DepartmentResponse(cites=cites, summary="Synthetic summary.", department="internal_medicine",
                                      rationale="Synthetic rationale.")
        return CareResponse(cites=cites, summary="Synthetic summary.", rationale="Synthetic rationale.")
    return ReaderResponse(cites=cites, summary="Synthetic reading.", findings=[Finding(label="cough", evidence=cites[:1])])


def make_runtime(client, model=None, *, runner=None, profile=None, **kw) -> Runtime:
    kw.setdefault("executor", ExecutorConfig(node_deadline_s=10))
    return Runtime(client.app.state.sessionmaker, runner or t1_registry(model or FakeModel()),
                   profile or demo_profile(), **kw)


def new_patient(client, headers, encounter_id: str | None = ENC) -> str:
    body = {"display_name": "Synthetic R", "encounter_id": encounter_id}
    return client.post("/patients", json=body, headers=headers).json()["patient_id"]


def base(pid: str, item_id: str, data_type: str, **fields) -> dict:
    return {
        "data_type": data_type, "item_id": item_id, "patient_id": pid, "encounter_id": ENC,
        "available_at": "2020-01-01T00:00:00+07:00", "source": {"kind": "staff_entry"},
        "data_policy": "external_allowed", **fields,
    }


def intake(pid: str, item_id: str = "rt-intake") -> dict:
    return base(pid, item_id, "ClinicalText", kind="chief_complaint", language="en", text="Synthetic: cough for 3 days.")


def vitals(pid: str, item_id: str = "rt-vitals", **values) -> dict:
    return base(pid, item_id, "Vitals", **(values or {"heart_rate": 128, "spo2": 91, "sbp": 118}))


def lab(pid: str, item_id: str = "rt-lab") -> dict:
    result = {"name": "Creatinine", "value": 1.0, "unit": "mg/dL", "ref_low": 0.6, "ref_high": 1.2,
              "reported_at": "2019-12-31T23:00:00+07:00"}  # before the client's available_at
    return base(pid, item_id, "LabSeries", results=[result])


def post(client, headers, item: dict) -> str | None:
    r = client.post(f"/patients/{item['patient_id']}/items", json=item, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["graph_id"]


def graph(client, headers, graph_id: str) -> dict:
    r = client.get(f"/graphs/{graph_id}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def runs(detail: dict) -> dict[str, dict]:
    return {r["node_id"]: r for r in detail["node_runs"]}


def waiting(client, headers, pid: str) -> list[dict]:
    return client.get("/checkpoints", params={"patient_id": pid}, headers=headers).json()


def confirm_all(checkpoint: dict) -> dict:
    return {"reviews": [{"output_id": o["output_id"], "decision": "confirm"} for o in checkpoint["outputs"]]}


def decide(client, headers, checkpoint_id: str, cp_outputs: list[dict]):
    body = {"reviews": [{"output_id": o["output_id"], "decision": "confirm"} for o in cp_outputs]}
    return client.post(f"/checkpoints/{checkpoint_id}/decision", json=body, headers=headers)


# ---------------------------------------------------------------- jobs


def test_item_write_saves_a_job_with_its_cutoff(client, db_rows):
    nurse = login(client, "nurse-demo")
    pid = new_patient(client, nurse)
    gid = post(client, nurse, vitals(pid))
    [job] = db_rows("SELECT * FROM compile_jobs")
    [item] = db_rows("SELECT available_at, seq FROM data_items WHERE item_id = 'rt-vitals'")
    assert (job["trigger_item_id"], job["stage"], job["status"], job["graph_id"]) == ("rt-vitals", "t1", "pending", gid)
    assert (job["cutoff"], job["trigger_seq"]) == (item["available_at"], item["seq"]) and item["seq"] == 1
    assert job["encounter_id"] == ENC

    # A repost gives the same graph id and no second job; a note starts nothing.
    assert post(client, nurse, vitals(pid)) == gid
    note = base(pid, "rt-note", "ClinicalText", kind="clinical_note", text="Synthetic note.")
    assert post(client, nurse, note) is None
    assert len(db_rows("SELECT id FROM compile_jobs")) == 1


# ---------------------------------------------------------------- end to end


def test_item_write_reaches_a_checkpoint_and_a_decision_completes_it(client, db_rows):
    nurse = login(client, "nurse-demo")
    pid = new_patient(client, nurse)
    g1 = post(client, nurse, intake(pid))
    g2 = post(client, nurse, vitals(pid))
    model = FakeModel()
    rt = make_runtime(client, model)
    client.portal.call(rt.drain)

    assert [j["status"] for j in db_rows("SELECT status FROM compile_jobs ORDER BY id")] == ["done", "done"]
    d2 = graph(client, nurse, g2)
    assert d2["status"] == "waiting_confirmation"
    by_node = runs(d2)
    assert by_node["read_vitals"]["status"] == "done" and by_node["red_flag"]["status"] == "done"
    assert by_node["read_text"]["status"] in ("done", "cached")
    assert by_node["reasoning"]["status"] == "done"
    assert by_node["nurse_check"]["status"] == "waiting_confirmation"
    assert model.count("reasoning", g2) == 1
    assert {o["output_type"] for o in d2["outputs"]} >= {"Findings", "Alerts", "CaseSummary", "DepartmentSuggestion"}
    # g1 had no vitals yet: Reasoning abstained by rule (no model call) and the checkpoint still opened.
    d1 = graph(client, nurse, g1)
    assert d1["status"] == "waiting_confirmation" and model.count("reasoning", g1) == 0

    [cp] = [c for c in waiting(client, nurse, pid) if c["graph_id"] == g2]
    assert cp["checkpoint_id"] == f"{g2}:nurse_check" and cp["alerts"]
    r = client.post(f"/checkpoints/{cp['checkpoint_id']}/decision", json=confirm_all(cp), headers=nurse)
    assert r.status_code == 201, r.text
    assert graph(client, nurse, g2)["status"] == "completed"
    assert not db_rows("SELECT graph_id FROM graph_leases")  # leases released

    # SSE: the stream replays this patient's events in commit order.
    n = len(db_rows("SELECT id FROM events WHERE patient_id = $1", pid))

    async def read_all() -> list[str]:
        gen = live.stream(client.app.state.events, client.app.state.sessionmaker, heartbeat=60, last_event_id=0,
                          patient_id=pid)
        try:
            return [await asyncio.wait_for(anext(gen), 5) for _ in range(n + 1)][1:]
        finally:
            await gen.aclose()

    messages = [parse(m) for m in client.portal.call(read_all)]
    ids = [i for i, _, _ in messages]
    assert ids == sorted(ids)
    g2_events = [(e.type.value, e.node_id) for _, _, e in messages if e.graph_id == g2]
    assert g2_events[0] == ("graph_compiled", None)
    assert g2_events[-3:] == [("node_updated", "nurse_check"), ("checkpoint_waiting", "nurse_check"),
                              ("checkpoint_decided", "nurse_check")]
    red_flag = g2_events.index(("node_updated", "red_flag"))
    assert red_flag < g2_events.index(("checkpoint_waiting", "nurse_check"))


def test_reviewed_graph_with_a_failed_reasoning_node_completes(client):
    nurse = login(client, "nurse-demo")
    pid = new_patient(client, nurse)
    post(client, nurse, intake(pid))
    g2 = post(client, nurse, vitals(pid))
    model = FakeModel({"reasoning": [NodeFailure(FailureKind.REFUSED, "synthetic refusal")]})
    client.portal.call(make_runtime(client, model).drain)

    detail = graph(client, nurse, g2)
    assert runs(detail)["reasoning"]["status"] == "failed"
    assert detail["status"] == "waiting_confirmation"  # the checkpoint opened with the Alerts
    [cp] = [c for c in waiting(client, nurse, pid) if c["graph_id"] == g2]
    assert [o["output_type"] for o in cp["outputs"]] == ["Alerts"]
    assert client.post(f"/checkpoints/{cp['checkpoint_id']}/decision", json=confirm_all(cp), headers=nurse).status_code == 201
    assert graph(client, nurse, g2)["status"] == "completed"


def test_a_vital_posted_after_the_trigger_is_not_in_its_snapshot(client):
    nurse = login(client, "nurse-demo")
    pid = new_patient(client, nurse)
    g1 = post(client, nurse, vitals(pid, "rt-v1"))
    g2 = post(client, nurse, vitals(pid, "rt-v2", heart_rate=70))  # saved before the runtime compiles g1
    client.portal.call(make_runtime(client).drain)
    snap1 = client.get(f"/graphs/{g1}/snapshot", headers=nurse).json()
    snap2 = client.get(f"/graphs/{g2}/snapshot", headers=nurse).json()
    assert [i["item_id"] for i in snap1["items"]] == ["rt-v1"]
    assert sorted(i["item_id"] for i in snap2["items"]) == ["rt-v1", "rt-v2"]
    assert datetime.fromisoformat(snap1["assessment_time"]) < datetime.fromisoformat(snap2["assessment_time"])


def test_job_is_not_lost_when_the_wake_up_hint_fails(client, db_rows):
    nurse = login(client, "nurse-demo")
    pid = new_patient(client, nurse)
    rt = make_runtime(client, scan_s=0.2)

    async def broken(patient_id: str, item_id: str) -> None:
        raise RuntimeError("hint lost")

    client.app.state.compile_trigger = broken
    gid = post(client, nurse, vitals(pid))
    assert db_rows("SELECT status FROM compile_jobs") == [{"status": "pending"}]

    async def run_until_waiting() -> str | None:
        rt.start()
        try:
            return await wait_for_status(client, gid, "waiting_confirmation")
        finally:
            await rt.stop()

    assert client.portal.call(run_until_waiting) == "waiting_confirmation"  # found by the periodic scan


def test_the_wake_up_hint_starts_work_without_waiting_for_a_scan(client):
    nurse = login(client, "nurse-demo")
    pid = new_patient(client, nurse)
    rt = make_runtime(client, scan_s=3600)

    async def start() -> None:
        rt.start()
        await asyncio.sleep(0.2)  # the first tick finds nothing; the next one waits for a wake-up

    client.portal.call(start)
    client.app.state.compile_trigger = rt.trigger
    gid = post(client, nurse, vitals(pid))

    async def wait() -> str | None:
        try:
            return await wait_for_status(client, gid, "waiting_confirmation")
        finally:
            await rt.stop()

    assert client.portal.call(wait) == "waiting_confirmation"


async def wait_for_status(client, graph_id: str, wanted: str, seconds: float = 10.0) -> str | None:
    """Poll the graph's status on the app's loop (TestClient calls from here would deadlock)."""
    status = None
    for _ in range(int(seconds / 0.1)):
        async with client.app.state.sessionmaker() as s:
            row = await s.get(models.Graph, graph_id)
            status = row.status if row is not None else None
        if status == wanted:
            break
        await asyncio.sleep(0.1)
    return status


# ---------------------------------------------------------------- leases and recovery


def test_expired_lease_is_reclaimed_without_duplicate_outputs(client, db_rows, raw_db):
    nurse = login(client, "nurse-demo")
    pid = new_patient(client, nurse)
    post(client, nurse, intake(pid))
    hold = asyncio.Event()
    model_a = FakeModel({"read_text": [hold]})
    rt_a = make_runtime(client, model_a, lease_s=30, owner="worker-a")  # no renewal before B takes over
    rt_b = make_runtime(client, FakeModel(), owner="worker-b")

    async def scenario():
        await rt_a.tick()
        [task_a] = list(rt_a.tasks.values())
        await asyncio.wait_for(model_a.started["read_text"].wait(), 5)
        assert await rt_b.tick() == []  # A holds a live lease
        return task_a

    task_a = client.portal.call(scenario)
    [gid] = [r["graph_id"] for r in db_rows("SELECT graph_id FROM graphs WHERE patient_id = $1", pid)]
    assert runs(graph(client, nurse, gid))["read_text"]["status"] == "running"
    # Worker A "dies": its lease runs out.
    raw_db("UPDATE graph_leases SET expires_at = now() - interval '1 second'")

    async def recover():
        await rt_b.drain()
        hold.set()  # A's model call returns now: its finish_node must fail on the stale lease
        return await asyncio.wait_for(task_a, 10)

    assert client.portal.call(recover) is None  # A lost its lease
    detail = graph(client, nurse, gid)
    assert detail["status"] == "waiting_confirmation"
    assert runs(detail)["read_text"]["status"] == "done"
    counts = db_rows("SELECT node_id, count(*) AS n FROM outputs WHERE graph_id = $1 GROUP BY node_id", gid)
    assert {r["node_id"]: r["n"] for r in counts}["read_text"] == 1
    assert all(r["n"] <= 2 for r in counts)  # Reasoning makes CaseSummary + result; nothing twice


def test_two_runners_do_not_double_run(client, db_rows):
    nurse = login(client, "nurse-demo")
    pid = new_patient(client, nurse)
    post(client, nurse, intake(pid))
    g2 = post(client, nurse, vitals(pid))
    models_ = [FakeModel(delay=0.05), FakeModel(delay=0.05)]
    rts = [make_runtime(client, m, owner=f"w{i}") for i, m in enumerate(models_)]

    async def both():
        await asyncio.gather(*(rt.drain() for rt in rts))

    client.portal.call(both)
    assert [j["status"] for j in db_rows("SELECT status FROM compile_jobs ORDER BY id")] == ["done", "done"]
    assert len(db_rows("SELECT graph_id FROM graphs WHERE patient_id = $1", pid)) == 2
    assert sum(m.count("reasoning", g2) for m in models_) == 1
    assert graph(client, nurse, g2)["status"] == "waiting_confirmation"
    for g in db_rows("SELECT graph_id FROM graphs WHERE patient_id = $1", pid):
        detail = graph(client, nurse, g["graph_id"])
        ids = [o["output_id"] for o in detail["outputs"]]
        assert len(ids) == len(set(ids))


def test_compile_error_is_kept_as_a_failed_job(client, db_rows):
    nurse = login(client, "nurse-demo")
    pid = new_patient(client, nurse)
    graph_id = post(client, nurse, vitals(pid))
    assert client.get(f"/graphs/{graph_id}", headers=nurse).json()["code"] == "graph_pending"
    profile = demo_profile()
    broken = profile.model_copy(update={"defaults": {k: v for k, v in profile.defaults.items() if k != "red_flag"}})
    client.portal.call(make_runtime(client, profile=broken).drain)
    [job] = db_rows("SELECT status, error FROM compile_jobs")
    assert job["status"] == "failed" and "red_flag" in job["error"]
    assert db_rows("SELECT action FROM audit_log WHERE action = 'compile_failed'")
    r = client.get(f"/graphs/{graph_id}", headers=nurse)
    assert r.status_code == 404 and r.json()["code"] == "compile_failed" and "red_flag" in r.json()["detail"]


# ---------------------------------------------------------------- Regenerate and the queue


def test_regenerate_makes_an_experiment_kept_out_of_the_queue_and_snapshots(client, db_rows):
    nurse = login(client, "nurse-demo")
    pid = new_patient(client, nurse)
    post(client, nurse, intake(pid))
    g2 = post(client, nurse, vitals(pid))
    rt = make_runtime(client)
    client.app.state.runtime = rt
    client.app.state.graph_profile = rt.profile
    client.portal.call(rt.drain)

    bad = client.post(f"/graphs/{g2}/regenerate", json={"remove_node_ids": ["red_flag"]}, headers=nurse)
    assert bad.status_code == 422 and bad.json()["code"] == "regenerate_invalid"
    unapproved = {"provider_overrides": {"reasoning": {"kind": "external_model", "name": "external:x"}}}
    assert client.post(f"/graphs/{g2}/regenerate", json=unapproved, headers=nurse).status_code == 422

    r = client.post(f"/graphs/{g2}/regenerate", json={"remove_node_ids": ["read_text"]}, headers=nurse)
    assert r.status_code == 201, r.text
    child = r.json()
    assert (child["reason"], child["version"], child["status"]) == ("ablation", 2, "compiled")
    client.portal.call(rt.drain)
    detail = graph(client, nurse, child["graph_id"])
    assert detail["graph"]["parent_graph_id"] == g2 and "read_text" not in runs(detail)
    assert detail["status"] == "waiting_confirmation"
    assert db_rows("SELECT experiment FROM graphs WHERE graph_id = $1", child["graph_id"]) == [{"experiment": True}]

    # Out of the live queue and the checkpoint list.
    assert all(c["graph_id"] != child["graph_id"] for c in waiting(client, nurse, pid))
    entry = next(e for e in client.get("/queue", headers=nurse).json() if e["patient"]["patient_id"] == pid)
    assert entry["latest_graph_id"] != child["graph_id"]

    # Its decision never enters a live Snapshot; a live decision does.
    cp_id = f"{child['graph_id']}:nurse_check"
    shown = graph(client, nurse, child["graph_id"])["outputs"]
    reaching = [o for o in shown if o["node_id"] in ("red_flag", "reasoning")]
    r = decide(client, nurse, cp_id, reaching)
    assert r.status_code == 201, r.text
    experiment_cr = r.json()["item_id"]
    [live_cp] = [c for c in waiting(client, nurse, pid) if c["graph_id"] == g2]
    live_cr = client.post(f"/checkpoints/{live_cp['checkpoint_id']}/decision", json=confirm_all(live_cp),
                          headers=nurse).json()["item_id"]
    g3 = post(client, nurse, vitals(pid, "rt-v3", heart_rate=80))
    client.portal.call(rt.drain)
    items = {i["item_id"] for i in client.get(f"/graphs/{g3}/snapshot", headers=nurse).json()["items"]}
    assert live_cr in items and experiment_cr not in items


def test_queue_keeps_an_earlier_t1_for_the_nurse_when_t2_starts(client):
    nurse, doctor = login(client, "nurse-demo"), login(client, "doctor-demo")
    pid = new_patient(client, nurse)
    post(client, nurse, intake(pid))
    t1 = post(client, nurse, vitals(pid))
    rt = make_runtime(client)
    client.portal.call(rt.drain)

    # The doctor reviews T2 only after the nurse's T1 decision normally; here T1 is still pending.
    t2 = post(client, doctor, lab(pid))
    client.portal.call(rt.drain)
    assert graph(client, doctor, t2)["status"] == "waiting_confirmation"

    def entry(headers) -> dict:
        return next(e for e in client.get("/queue", headers=headers).json() if e["patient"]["patient_id"] == pid)

    for_nurse, for_doctor = entry(nurse), entry(doctor)
    assert (for_nurse["stage"], for_nurse["waiting_for"]) == ("t1_nurse", "nurse")
    assert for_nurse["pending_checkpoints"] == 2  # the intake-only T1 graph and the full one
    assert for_nurse["latest_graph_id"] == t1  # the newest nurse graph, not the newer T2 one
    assert (for_doctor["stage"], for_doctor["latest_graph_id"]) == ("t2_doctor", t2)

    # After the nurse decides both, the nurse no longer sees the patient; the doctor still does.
    for cp in waiting(client, nurse, pid):
        if cp["reviewer_role"] == "nurse":
            assert client.post(f"/checkpoints/{cp['checkpoint_id']}/decision", json=confirm_all(cp),
                               headers=nurse).status_code == 201
    assert all(e["patient"]["patient_id"] != pid for e in client.get("/queue", headers=nurse).json())
    assert entry(doctor)["latest_graph_id"] == t2


# ---------------------------------------------------------------- the Gateway adapters


def test_without_model_providers_rules_still_run_and_model_nodes_are_unsupported(client, db_rows):
    nurse = login(client, "nurse-demo")
    pid = new_patient(client, nurse)
    post(client, nurse, intake(pid))
    g2 = post(client, nurse, vitals(pid))
    gateway = rules_only_gateway(PostgresCallSink(client.app.state.sessionmaker))
    rt = make_runtime(client, runner=t1_registry(GatewayModelPort(gateway)), profile=runtime_profile(gateway))
    client.portal.call(rt.drain)

    by_node = runs(graph(client, nurse, g2))
    assert by_node["read_text"]["status"] == "failed" and by_node["read_text"]["error"].startswith("unsupported")
    assert by_node["read_vitals"]["status"] == "done" and by_node["red_flag"]["status"] == "done"
    assert by_node["reasoning"]["status"] == "done"  # abstained by rule: no intake Findings reached it
    assert by_node["nurse_check"]["status"] == "waiting_confirmation"
    # The refused attempt is in the Postgres call log, with no egress, and tied to the run.
    call_ids = by_node["read_text"]["gateway_call_ids"]
    rows = db_rows("SELECT call_id, egress, status, node_run_id FROM gateway_calls WHERE graph_id = $1", g2)
    assert {r["call_id"] for r in rows} >= set(call_ids) and call_ids
    assert all(r["egress"] is False and r["status"] == "refused" for r in rows)
    assert rows[0]["node_run_id"] == f"{g2}:read_text"


def test_postgres_call_sink_start_then_finish_is_safe_to_repeat(client, db_rows):
    sink = PostgresCallSink(client.app.state.sessionmaker)
    now = datetime.now(UTC)
    attempt = CallAttempt(call_id="gc-test-1", started_at=now, provider_name="qwen3.5-9b", egress=True)
    outcome = CallOutcome(status=CallStatus.OK, finished_at=now + timedelta(seconds=1), latency_ms=1000.0)

    async def go():
        await sink.start(attempt)
        await sink.finish("gc-test-1", outcome)
        await sink.finish("gc-test-1", outcome.model_copy(update={"status": CallStatus.ERROR}))  # no-op
        await sink.finish("gc-missing", outcome)  # no start row: a no-op, logged at debug, never an error
        with pytest.raises(Exception):  # noqa: B017 - a duplicate call_id is refused by the primary key
            await sink.start(attempt)

    client.portal.call(go)
    assert not db_rows("SELECT call_id FROM gateway_calls WHERE call_id = 'gc-missing'")
    [row] = db_rows("SELECT status, provider_kind, outcome FROM gateway_calls")
    assert row["status"] == "ok" and row["provider_kind"] is None


def test_file_resolver_refuses_another_patients_file(client, s3, settings):
    nurse = login(client, "nurse-demo")
    owner, other = new_patient(client, nurse), new_patient(client, nurse)
    png = demo_png(16)
    r = client.post(f"/patients/{owner}/files", files={"file": ("x.png", png, "image/png")}, headers=nurse)
    ref = FileRef.model_validate(r.json())
    resolver = S3FileResolver(client.app.state.sessionmaker, client.app.state.s3)

    async def go():
        assert await resolver.read(owner, ref, max_bytes=1 << 20) == png
        with pytest.raises(FileRefused):
            await resolver.read(other, ref, max_bytes=1 << 20)
        with pytest.raises(FileRefused):
            await resolver.read(owner, ref.model_copy(update={"sha256": "0" * 64}), max_bytes=1 << 20)
        down = boto3.client(
            "s3", endpoint_url="http://127.0.0.1:9", aws_access_key_id="x", aws_secret_access_key="y",
            region_name="us-east-1", config=BotoConfig(connect_timeout=0.5, retries={"max_attempts": 1}),
        )
        with pytest.raises(FileStorageUnavailable):
            await S3FileResolver(client.app.state.sessionmaker, down).read(owner, ref, max_bytes=1 << 20)

    client.portal.call(go)


def test_job_helpers_are_idempotent_per_item_and_stage(client, db_rows):
    nurse = login(client, "nurse-demo")
    pid = new_patient(client, nurse)
    post(client, nurse, vitals(pid))
    with pytest.raises(Exception, match="uq_compile_jobs_trigger_stage"):
        db_rows(
            "INSERT INTO compile_jobs (patient_id, trigger_item_id, stage, cutoff, trigger_seq, graph_id, status,"
            " attempts, created_at) SELECT patient_id, trigger_item_id, stage, cutoff, trigger_seq, 'g-dup',"
            " 'pending', 0, created_at FROM compile_jobs"
        )
    assert jobs.new_graph_id() != jobs.new_graph_id()


# ---------------------------------------------------------------- review fixes (Codex gpt-6.2-sol, 18 Nov 2026)


def _item(data: dict):
    return store.ITEM.validate_python(data)


def test_patient_writes_are_serialised_so_a_snapshot_does_not_depend_on_commit_timing(client, db_rows):
    """P1-1: a lab saved (with its T2 job) while a nurse's T1 decision is in flight. The decision waits for the
    patient's lock, so it is stamped and numbered after the lab, and the T2 Snapshot leaves it out every time."""
    nurse, doctor = login(client, "nurse-demo"), login(client, "doctor-demo")
    pid = new_patient(client, nurse)
    post(client, nurse, intake(pid))
    g_t1 = post(client, nurse, vitals(pid))
    rt = make_runtime(client)
    client.portal.call(rt.drain)
    [cp] = [c for c in waiting(client, nurse, pid) if c["graph_id"] == g_t1]

    locked, go = threading.Event(), asyncio.Event()

    async def save_lab_and_hold():
        now = store.now()
        item = _item(lab(pid, "rt-lab-race") | {"available_at": now.isoformat()})
        async with client.app.state.sessionmaker() as s:
            row = await store.add_item_row(s, item, request_hash=stable_hash(item), author_id="doctor-demo",
                                           created_at=now)
            await s.flush()  # the item before the job that points to it
            job = jobs.enqueue(s, item, seq=row.seq, created_at=now)
            locked.set()
            await go.wait()
            await s.commit()
            return row.seq, job.graph_id

    future = client.portal.start_task_soon(save_lab_and_hold)
    assert locked.wait(5)
    answers = []
    decision = threading.Thread(target=lambda: answers.append(
        client.post(f"/checkpoints/{cp['checkpoint_id']}/decision", json=confirm_all(cp), headers=nurse)))
    decision.start()
    decision.join(0.5)
    assert decision.is_alive()  # waiting for the patient's lock
    client.portal.call(go.set)
    lab_seq, g_t2 = future.result(5)
    decision.join(5)
    assert answers[0].status_code == 201, answers[0].text
    cr = answers[0].json()["item_id"]
    [row] = db_rows("SELECT seq FROM data_items WHERE item_id = $1", cr)
    assert row["seq"] == lab_seq + 1

    client.portal.call(rt.drain)
    items = {i["item_id"] for i in client.get(f"/graphs/{g_t2}/snapshot", headers=doctor).json()["items"]}
    assert "rt-lab-race" in items and cr not in items


def test_snapshot_uses_the_trigger_seq_not_time_stamps(client, db_rows):
    """P1-1: an item numbered after the trigger is left out even when its available_at is earlier."""
    nurse = login(client, "nurse-demo")
    pid = new_patient(client, nurse)
    gid = post(client, nurse, vitals(pid, "rt-v1"))
    backdated = _item(vitals(pid, "rt-backdated", heart_rate=60))  # available_at in 2020, before the trigger's

    async def add():
        async with client.app.state.sessionmaker() as s:
            await store.add_item_row(s, backdated, request_hash="x", author_id="nurse-demo", created_at=store.now())
            await s.commit()

    client.portal.call(add)
    assert [r["seq"] for r in db_rows("SELECT seq FROM data_items WHERE patient_id = $1 ORDER BY seq", pid)] == [1, 2]
    client.portal.call(make_runtime(client).drain)
    assert [i["item_id"] for i in client.get(f"/graphs/{gid}/snapshot", headers=nurse).json()["items"]] == ["rt-v1"]


def test_jobs_compile_in_trigger_seq_order_and_a_claim_is_persisted(client, db_rows, monkeypatch):
    """P1-2 and P2-6: the claim counts the attempt and sets not_before before compiling, so after a rollback no
    worker retries at once; while the earlier job backs off, the patient's later job waits too."""
    nurse = login(client, "nurse-demo")
    pid = new_patient(client, nurse)
    g1 = post(client, nurse, vitals(pid, "rt-v1"))
    g2 = post(client, nurse, vitals(pid, "rt-v2", heart_rate=70))
    real = jobs.build_snapshot
    calls = []

    async def flaky(session, *a, **kw):
        calls.append(a)
        if len(calls) == 1:
            raise ConnectionError("synthetic database hiccup")
        return await real(session, *a, **kw)

    monkeypatch.setattr(jobs, "build_snapshot", flaky)
    sm, profile = client.app.state.sessionmaker, demo_profile()

    async def first_two():
        return await jobs.compile_next(sm, profile), await jobs.compile_next(sm, profile)

    first, second = client.portal.call(first_two)
    assert (first.graph_id, first.status) == (g1, "pending")
    assert second is None  # g1 backs off and g2 must not overtake it
    rows = db_rows("SELECT graph_id, attempts, not_before > clock_timestamp() AS later FROM compile_jobs ORDER BY id")
    assert rows == [{"graph_id": g1, "attempts": 1, "later": True}, {"graph_id": g2, "attempts": 0, "later": None}]

    # A claim alone (a worker that dies right after it) also hides the job from other workers.
    db_rows("UPDATE compile_jobs SET not_before = NULL WHERE graph_id = $1", g1)
    assert client.portal.call(jobs._claim, sm).graph_id == g1
    assert client.portal.call(jobs.compile_next, sm, profile) is None
    db_rows("UPDATE compile_jobs SET not_before = NULL WHERE graph_id = $1", g1)

    async def all_jobs():
        done = []
        while (c := await jobs.compile_next(sm, profile)) is not None:
            done.append(c.graph_id)
        return done

    assert client.portal.call(all_jobs) == [g1, g2]
    assert [r["attempts"] for r in db_rows("SELECT attempts FROM compile_jobs ORDER BY id")] == [3, 1]


def test_a_compile_job_fails_after_its_attempts_are_used_up(client, db_rows):
    nurse = login(client, "nurse-demo")
    pid = new_patient(client, nurse)
    post(client, nurse, vitals(pid))
    db_rows("UPDATE compile_jobs SET attempts = $1", jobs.MAX_ATTEMPTS)
    done = client.portal.call(jobs.compile_next, client.app.state.sessionmaker, demo_profile())
    assert done.status == "failed"
    [job] = db_rows("SELECT status, error FROM compile_jobs")
    assert job["status"] == "failed" and "gave up" in job["error"]


def test_a_critical_red_flag_moves_the_patient_up_before_the_checkpoint_opens(client, db_rows):
    nurse = login(client, "nurse-demo")
    calm = new_patient(client, nurse)
    post(client, nurse, intake(calm, "rt-calm"))
    pid = new_patient(client, nurse)
    post(client, nurse, intake(pid))
    post(client, nurse, vitals(pid, spo2=85, heart_rate=90, sbp=118))
    hold = asyncio.Event()
    model = FakeModel({"reasoning": [hold, hold, hold]})
    rt = make_runtime(client, model)

    async def until_red_flag():
        for _ in range(100):
            await rt.tick()
            async with client.app.state.sessionmaker() as s:
                alerts = await s.scalars(
                    select(models.Output.payload).join(models.Graph, models.Graph.graph_id == models.Output.graph_id)
                    .where(models.Output.output_type == "Alerts", models.Graph.patient_id == pid)
                )
                if any(a["severity"] == "critical" for p in alerts for a in p["alerts"]):
                    return True
            await asyncio.sleep(0.05)
        return False

    try:
        assert client.portal.call(until_red_flag)
        # The intake-only T1 waits (its Reasoning abstained without vitals); the one with the SpO2 85 still runs.
        assert db_rows("SELECT 1 FROM graphs WHERE patient_id = $1 AND status = 'running'", pid)
        order = [(e["patient"]["patient_id"], e["critical_alerts"]) for e in client.get("/queue", headers=nurse).json()]
        assert (pid, 1) in order and order.index((pid, 1)) < [p for p, _ in order].index(calm)
    finally:
        async def finish():
            hold.set()
            await rt.drain()
        client.portal.call(finish)


def test_a_symptom_red_flag_reaches_the_queue_and_checkpoint_while_models_stall(client, db_rows):
    """Red-flag synthetic-0.2: the patient's own words raise a critical Alert without waiting for any model."""
    nurse = login(client, "nurse-demo")
    calm = new_patient(client, nurse)
    post(client, nurse, intake(calm, "rt-calm"))
    pid = new_patient(client, nurse)
    words = base(pid, "rt-cp", "ClinicalText", kind="chief_complaint", language="en",
                 text="Synthetic: crushing chest pain since this morning, no fever.")
    post(client, nurse, words)
    post(client, nurse, vitals(pid, spo2=98, heart_rate=80, sbp=125))
    hold = asyncio.Event()
    model = FakeModel({"read_text": [hold, hold, hold], "reasoning": [hold, hold, hold]})
    rt = make_runtime(client, model)

    async def until_alert():
        for _ in range(100):
            await rt.tick()
            async with client.app.state.sessionmaker() as s:
                payloads = await s.scalars(
                    select(models.Output.payload).join(models.Graph, models.Graph.graph_id == models.Output.graph_id)
                    .where(models.Output.output_type == "Alerts", models.Graph.patient_id == pid)
                )
                found = [a for p in payloads for a in p["alerts"] if a["rule_id"] == "symptom.chest_pain"]
                if found:
                    return found
            await asyncio.sleep(0.05)
        return []

    try:
        [alert, *_] = client.portal.call(until_alert)
        assert alert["severity"] == "critical" and alert["evidence"] == ["rt-cp"]
        order = [(e["patient"]["patient_id"], e["critical_alerts"]) for e in client.get("/queue", headers=nurse).json()]
        assert (pid, 1) in order and order.index((pid, 1)) < [p for p, _ in order].index(calm)
    finally:
        async def finish():
            hold.set()
            await rt.drain()
        client.portal.call(finish)
    # Once the models finish, every graph waiting for the nurse carries the same Alert to the checkpoint.
    waiting = db_rows("SELECT graph_id FROM graphs WHERE patient_id = $1 AND status = 'waiting_confirmation'", pid)
    assert waiting
    for g in waiting:
        [row] = db_rows("SELECT payload FROM outputs WHERE graph_id = $1 AND output_type = 'Alerts'", g["graph_id"])
        payload = row["payload"] if isinstance(row["payload"], dict) else json.loads(row["payload"])
        assert "symptom.chest_pain" in [a["rule_id"] for a in payload["alerts"]]


def test_queue_prefers_the_graph_with_the_later_trigger_not_the_later_compile(client, db_rows):
    """P1-2: g1 (earlier data) compiled after g2; the nurse's queue entry still points at g2."""
    nurse = login(client, "nurse-demo")
    pid = new_patient(client, nurse)
    g1 = post(client, nurse, vitals(pid, "rt-v1"))
    g2 = post(client, nurse, vitals(pid, "rt-v2", heart_rate=70))
    rt = make_runtime(client)
    db_rows("UPDATE compile_jobs SET status = 'done' WHERE graph_id = $1", g1)  # let g2 compile first
    client.portal.call(rt.drain)
    db_rows("UPDATE compile_jobs SET status = 'pending' WHERE graph_id = $1", g1)
    client.portal.call(rt.drain)
    made = {r["graph_id"]: r["created_at"] for r in db_rows("SELECT graph_id, created_at FROM graphs")}
    assert made[g1] > made[g2]
    entry = next(e for e in client.get("/queue", headers=nurse).json() if e["patient"]["patient_id"] == pid)
    assert entry["latest_graph_id"] == g2


def test_a_staff_edit_cannot_take_the_id_a_pending_node_will_generate(client, db_rows):
    """P1-3a: an edit is stored as edit-<id>, so the pending Regenerate child still stores its own outputs."""
    nurse = login(client, "nurse-demo")
    pid = new_patient(client, nurse)
    post(client, nurse, intake(pid))
    g2 = post(client, nurse, vitals(pid))
    rt = make_runtime(client)
    client.app.state.runtime, client.app.state.graph_profile = rt, rt.profile
    client.portal.call(rt.drain)
    child = client.post(f"/graphs/{g2}/regenerate", json={"remove_node_ids": ["read_text"]}, headers=nurse).json()
    # What the child's Reasoning will write (it runs again: its inputs differ from g2's). Alerts cannot be edited.
    prefix = output_id_prefix(child["graph_id"], "reasoning")
    take = {"CaseSummary": f"{prefix}-abstain"}  # the id the child's Reasoning abstains with here

    [cp] = [c for c in waiting(client, nurse, pid) if c["graph_id"] == g2]
    reviews = []
    for o in cp["outputs"]:
        if o["output_type"] in take:
            edited = dict(o, output_id=take[o["output_type"]])
            reviews.append({"output_id": o["output_id"], "decision": "edit", "edited_output": edited})
        else:
            reviews.append({"output_id": o["output_id"], "decision": "confirm"})
    r = client.post(f"/checkpoints/{cp['checkpoint_id']}/decision", json={"reviews": reviews}, headers=nurse)
    assert r.status_code == 201, r.text
    stored = sorted(rv["final_output"]["output_id"] for rv in r.json()["reviews"] if rv["decision"] == "edit")
    assert stored == sorted(checkpoints.edit_output_id(i) for i in take.values()) == sorted("edit-" + i for i in take.values())

    client.portal.call(rt.drain)
    detail = graph(client, nurse, child["graph_id"])
    reasoning = runs(detail)["reasoning"]
    assert reasoning["status"] == "done" and detail["status"] == "waiting_confirmation"
    assert set(reasoning["output_ids"]) & set(take.values())  # the child wrote one of the ids the edits asked for
    for oid in set(reasoning["output_ids"]) & set(take.values()):
        assert db_rows("SELECT origin FROM outputs WHERE output_id = $1", oid) == [{"origin": "node"}]


class BrokenLoad(PostgresRunStore):
    """A RunStore whose load() fails for some graphs (an unexpected error out of execute)."""

    def __init__(self, sessionmaker, broken: set[str]) -> None:
        super().__init__(sessionmaker)
        self.broken = broken

    async def load(self, graph_id: str):
        if graph_id in self.broken:
            raise RuntimeError("synthetic unexpected failure")
        return await super().load(graph_id)


def test_a_graph_that_keeps_failing_backs_off_and_is_then_marked_failed(client, db_rows):
    """P1-3b: per-graph attempts and backoff; the scan takes the earliest eligible graph; after the last
    attempt the graph is failed with an audit entry."""
    nurse = login(client, "nurse-demo")
    bad = post(client, nurse, vitals(new_patient(client, nurse), "rt-bad"))
    good = post(client, nurse, vitals(new_patient(client, nurse), "rt-good"))
    sm = client.app.state.sessionmaker

    async def compile_all():
        while await jobs.compile_next(sm, demo_profile()) is not None:
            pass

    client.portal.call(compile_all)
    rt = make_runtime(client)
    rt.store = BrokenLoad(sm, {bad})
    assert client.portal.call(rt.runnable)[:2] == [bad, good]  # oldest first while nothing has failed

    async def tick_and_wait():
        started = await rt.tick()
        await asyncio.gather(*list(rt.tasks.values()), return_exceptions=True)
        return started

    assert set(client.portal.call(tick_and_wait)) == {bad, good}
    [retry] = db_rows("SELECT attempts, error, not_before > clock_timestamp() AS later FROM graph_retries")
    assert retry == {"attempts": 1, "error": "RuntimeError", "later": True}
    assert bad not in client.portal.call(rt.runnable)  # backing off
    assert graph(client, nurse, good)["status"] == "waiting_confirmation"

    # Eligible again, but later than another runnable graph was created: that one comes first.
    other = post(client, nurse, vitals(new_patient(client, nurse), "rt-other"))
    client.portal.call(compile_all)
    db_rows("UPDATE graph_retries SET not_before = clock_timestamp() - interval '1 millisecond'")
    assert client.portal.call(rt.runnable)[:2] == [other, bad]

    db_rows("UPDATE graph_retries SET attempts = $1, not_before = clock_timestamp()", runner.MAX_GRAPH_ATTEMPTS - 1)
    client.portal.call(tick_and_wait)
    assert graph(client, nurse, bad)["status"] == "failed"
    [entry] = db_rows("SELECT target_id, detail FROM audit_log WHERE action = 'graph_run_failed'")
    assert entry["target_id"] == bad
    assert bad not in client.portal.call(rt.runnable)
    assert not db_rows("SELECT graph_id FROM graph_leases")


def _compiled_graph(client, item_id: str = "rt-vitals") -> str:
    nurse = login(client, "nurse-demo")
    gid = post(client, nurse, vitals(new_patient(client, nurse), item_id))
    client.portal.call(jobs.compile_next, client.app.state.sessionmaker, demo_profile())
    return gid


def test_runstore_writes_check_the_claimed_graph(client):
    """P2-4: a run of another graph can't be written under this graph's lease."""
    g1, g2 = _compiled_graph(client, "rt-v1"), _compiled_graph(client, "rt-v2")
    rs = PostgresRunStore(client.app.state.sessionmaker)

    async def go():
        claim = await rs.claim(g1, "w")
        other = (await rs.load(g2)).runs["read_vitals"]
        with pytest.raises(ValueError, match="under the lease"):
            await rs.start_node(claim, other.model_copy(update={"status": NodeStatus.RUNNING}))
        with pytest.raises(ValueError, match="under the lease"):
            await rs.open_checkpoint(claim, other)
        await rs.release(claim)

    client.portal.call(go)


def test_a_lease_that_runs_out_during_the_write_commits_nothing(client, db_rows, monkeypatch):
    """P2-4: expiry is checked with the database clock right before commit, not only at the start."""
    gid = _compiled_graph(client)
    rs = PostgresRunStore(client.app.state.sessionmaker, lease_s=0.3)
    real = runstore_module.events.node_updated

    async def slow(*a, **kw):
        await asyncio.sleep(0.5)  # the lease runs out while this transaction holds its locks
        return await real(*a, **kw)

    monkeypatch.setattr(runstore_module.events, "node_updated", slow)

    async def go():
        claim = await rs.claim(gid, "w")
        run = (await rs.load(gid)).runs["read_vitals"]
        with pytest.raises(LeaseLost, match="ran out"):
            await rs.start_node(claim, run.model_copy(update={"status": NodeStatus.RUNNING}))

    client.portal.call(go)
    assert db_rows("SELECT status FROM node_runs WHERE graph_id = $1 AND node_id = 'read_vitals'", gid) == [
        {"status": "pending"}]
    assert not db_rows("SELECT id FROM events WHERE graph_id = $1 AND type = 'node_updated'", gid)


def test_experiment_graphs_stay_out_of_events_queue_timeline_confirmations_and_cache(client, db_rows):
    """P2-5."""
    nurse = login(client, "nurse-demo")
    pid = new_patient(client, nurse)
    post(client, nurse, intake(pid))
    g2 = post(client, nurse, vitals(pid))
    rt = make_runtime(client)
    client.app.state.runtime, client.app.state.graph_profile = rt, rt.profile
    client.portal.call(rt.drain)

    def entry() -> dict:
        return next(e for e in client.get("/queue", headers=nurse).json() if e["patient"]["patient_id"] == pid)

    before = entry()["updated_at"]
    child = client.post(f"/graphs/{g2}/regenerate", json={"remove_node_ids": ["read_text"]}, headers=nurse).json()
    cid = child["graph_id"]
    client.portal.call(rt.drain)
    shown = [o for o in graph(client, nurse, cid)["outputs"] if o["node_id"] in ("red_flag", "reasoning")]
    r = decide(client, nurse, f"{cid}:nurse_check", shown)
    assert r.status_code == 201, r.text
    experiment_cr = r.json()["item_id"]

    assert not db_rows("SELECT type FROM events WHERE graph_id = $1 OR item_id = $2", cid, experiment_cr)
    assert entry()["updated_at"] == before
    assert experiment_cr not in {i["item_id"] for i in client.get(f"/patients/{pid}/timeline", headers=nurse).json()}
    assert client.get(f"/patients/{pid}/confirmations", headers=nurse).json() == []

    # The child's Reasoning ran on other inputs, so its cache key exists only in the experiment: never a live hit.
    [run] = db_rows("SELECT cache_key FROM node_runs WHERE graph_id = $1 AND node_id = 'reasoning'", cid)
    live_keys = {r["cache_key"] for r in db_rows("SELECT cache_key FROM node_runs WHERE graph_id = $1", g2)}
    assert run["cache_key"] and run["cache_key"] not in live_keys
    rs = PostgresRunStore(client.app.state.sessionmaker)
    assert client.portal.call(rs.lookup_cache, CacheScope(pid, ENC), run["cache_key"]) is None


def test_stop_gives_up_after_its_deadline(client, monkeypatch):
    """P3-8."""
    rt = make_runtime(client, stop_timeout_s=0.2)
    warnings = []
    monkeypatch.setattr(runner.log, "warning", lambda msg, *a: warnings.append(msg % a))

    async def stubborn():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(2)  # ignores the first cancel for a while

    async def go():
        rt.tasks["g-stubborn"] = asyncio.create_task(stubborn())
        await asyncio.sleep(0.05)  # let it start, so the cancel reaches its handler
        start = time.monotonic()
        await rt.stop()
        took = time.monotonic() - start
        task = rt.tasks["g-stubborn"]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return took

    assert client.portal.call(go) < 1.5
    assert any("giving up" in w for w in warnings)


@pytest.mark.parametrize("current_visit", [ENC, None])
def test_queue_uses_only_current_encounter_activity(client, current_visit):
    nurse, doctor = login(client, "nurse-demo"), login(client, "doctor-demo")
    pid = new_patient(client, nurse, current_visit)

    def rows(headers):
        return [e for e in client.get("/queue", headers=headers).json() if e["patient"]["patient_id"] == pid]

    before = rows(nurse)
    rt = make_runtime(client)
    historical = lab(pid) | {"encounter_id": "previous", "source": {"kind": "synthetic"}}
    historical_graph = post(client, login(client, "admin-demo"), historical)
    client.portal.call(rt.drain)
    assert any(cp["graph_id"] == historical_graph for cp in waiting(client, doctor, pid))
    assert rows(nurse) == before and not rows(doctor)

    current = vitals(pid)
    del current["encounter_id"]
    current_graph = post(client, nurse, current)
    assert post(client, nurse, current) == current_graph
    client.portal.call(rt.drain)
    assert graph(client, nurse, current_graph)["graph"]["encounter_id"] == current_visit
    [entry] = rows(nurse)
    assert entry["latest_graph_id"] == current_graph and entry["pending_checkpoints"] == 1
    assert not rows(doctor)


def test_order_replacement_validates_target_and_preserves_graph_history(client):
    doctor = login(client, "doctor-demo")
    admin = login(client, "admin-demo")
    pid = new_patient(client, doctor)
    foreign = new_patient(client, doctor)

    def order(item_id, **fields):
        return base(pid, item_id, "MedicationList", list_kind="new_order", entries=[{"name": "Synthetic A"}]) | fields

    def replace(item_id, target, **fields):
        return order(item_id, supersedes_item_id=target, **fields)

    def rejected(body, code, status, headers=doctor):
        reply = client.post(f"/patients/{pid}/items", headers=headers, json=body)
        assert (reply.status_code, reply.json()["code"]) == (status, code)

    before = post(client, doctor, order("initial"))
    post(client, doctor, order("unrelated"))
    next_order = replace("revised", "initial")
    del next_order["encounter_id"]
    revised = post(client, doctor, next_order)
    assert post(client, doctor, next_order) == revised
    final = post(client, doctor, replace("latest", "revised"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(client.post, f"/patients/{pid}/items", headers=doctor,
                               json=replace(key, "latest")) for key in ("race-a", "race-b")]
        assert sorted(f.result().status_code for f in futures) == [201, 409]
    rejected(replace("stale", "initial"), "order_already_replaced", 409)
    post(client, doctor, order("foreign", patient_id=foreign))
    rejected(replace("cross-patient", "foreign"), "invalid_order_target", 422)
    post(client, doctor, order("old", encounter_id="previous"))
    rejected(replace("cross-visit", "old"), "invalid_order_target", 422)
    post(client, doctor, intake(pid, "text"))
    rejected(replace("wrong-type", "text"), "invalid_order_target", 422)
    rejected(replace("missing", "absent"), "invalid_order_target", 422)
    rejected(replace("backdated", "latest", source={"kind": "synthetic"}), "invalid_order_target", 422, admin)

    client.portal.call(make_runtime(client).drain)
    for gid, expected in [(before, ["initial"]), (revised, ["unrelated", "revised"]), (final, ["unrelated", "latest"])]:
        node = next(n for n in graph(client, doctor, gid)["graph"]["nodes"] if n["node_id"] == "pharma")
        assert node["input_item_ids"] == expected


def test_home_review_refreshes_only_this_visit_and_retires_stale_checkpoint(client, monkeypatch):
    doctor = login(client, "doctor-demo")
    pharmacist = login(client, "pharmacist-demo")
    admin = login(client, "admin-demo")
    pid = new_patient(client, doctor)
    review = base(pid, "home-first", "HomeMedicationReview", entries=[])
    assert client.post(f"/patients/{pid}/items", json=review, headers=admin).status_code == 403
    assert post(client, pharmacist, review) is None
    original = post(client, doctor, base(
        pid, "home-order", "MedicationList", list_kind="new_order", entries=[{"name": "amoxicillin"}],
    ))
    runtime = make_runtime(client, runner=default_registry(FakeModel()))
    client.portal.call(runtime.drain)
    [old] = waiting(client, pharmacist, pid)
    assert old["graph_id"] == original
    assert post(client, pharmacist, review | {"item_id": "historic-review", "encounter_id": "historic"}) is None
    assert waiting(client, pharmacist, pid) == [old]

    updated = review | {"item_id": "home-second", "entries": [
        {"medication": {"name": "historical medicine"}, "current_use": "unsure"},
    ]}
    original_cutoff = datetime.fromisoformat(graph(client, doctor, original)["graph"]["assessment_time"])
    with monkeypatch.context() as clock:
        clock.setattr(store, "now", lambda: original_cutoff)
        refreshed = post(client, pharmacist, updated)
    assert refreshed and post(client, pharmacist, updated) == refreshed
    assert waiting(client, pharmacist, pid) == []
    rejected = decide(client, pharmacist, old["checkpoint_id"], old["outputs"])
    assert (rejected.status_code, rejected.json()["code"]) == (409, "stale_pharmacy_review")
    client.portal.call(runtime.drain)
    [current] = waiting(client, pharmacist, pid)
    assert current["graph_id"] == refreshed
    result = next(o for o in current["outputs"] if o["output_type"] == "MedicationIssues")
    assert set(result["cites"]) == {"home-order", "home-second"}
    assert "pharma.home_use_unsure" in {issue["rule_id"] for issue in result["issues"]}
    additional = post(client, doctor, base(
        pid, "home-order-add", "MedicationList", list_kind="new_order", entries=[{"name": "simvastatin"}],
    ))
    client.portal.call(runtime.drain)
    [latest] = waiting(client, pharmacist, pid)
    assert latest["graph_id"] == additional
    meds = next(o for o in latest["outputs"] if o["output_type"] == "MedicationIssues")
    assert set(meds["cites"]) == {"home-order", "home-order-add", "home-second"}
    assert decide(client, pharmacist, latest["checkpoint_id"], latest["outputs"]).status_code == 201


def test_new_allergy_refreshes_t3_and_retires_stale_checkpoint(pharmacy_client, request):
    """An allergy recorded after T3 opens must reach the pharmacist: the old report can't be signed."""
    client = pharmacy_client
    state = client.app.state
    # Drive the production rules-only runtime on demand so the test can observe the gap before recompilation.
    runtime = runner.build_runtime(state.settings, state.sessionmaker, state.s3, references=state.pharmacy)
    request.addfinalizer(lambda: client.portal.call(runtime.stop))
    doctor = login(client, "doctor-demo")
    nurse = login(client, "nurse-demo")
    pharmacist = login(client, "pharmacist-demo")
    pid = new_patient(client, doctor)

    def allergy(item_id, **fields):
        return base(pid, item_id, "AllergyHistory", status="present", allergens=["fixture allergen"]) | fields

    assert post(client, nurse, allergy("allergy-before-orders")) is None  # no orders yet: nothing to refresh
    original = post(client, doctor, base(
        pid, "allergy-order", "MedicationList", list_kind="new_order", entries=selected_medications(),
    ))
    client.portal.call(runtime.drain)
    [old] = waiting(client, pharmacist, pid)
    assert old["graph_id"] == original
    # An allergy recorded under another visit still reaches this visit's T3 (the Compiler reads every visit's).
    other_visit = post(client, nurse, allergy(
        "allergy-other-visit", encounter_id="historic", allergens=["other fixture allergen"],
    ))
    assert other_visit and waiting(client, pharmacist, pid) == []
    stale = decide(client, pharmacist, old["checkpoint_id"], old["outputs"])
    assert (stale.status_code, stale.json()["code"]) == (409, "stale_pharmacy_review")
    client.portal.call(runtime.drain)
    [old] = waiting(client, pharmacist, pid)
    assert old["graph_id"] == other_visit
    node = next(n for n in graph(client, pharmacist, other_visit)["graph"]["nodes"] if n["node_id"] == "pharma")
    assert "allergy-other-visit" in node["input_item_ids"]
    before = next(o for o in old["outputs"] if o["output_type"] == "MedicationIssues")
    assert all(issue["issue_type"] != "allergy_conflict" for issue in before["issues"])

    latest = allergy("allergy-after-orders", allergens=[ALPHA_INGREDIENT])
    refreshed = post(client, nurse, latest)
    assert refreshed and post(client, nurse, latest) == refreshed
    assert waiting(client, pharmacist, pid) == []
    rejected = decide(client, pharmacist, old["checkpoint_id"], old["outputs"])
    assert (rejected.status_code, rejected.json()["code"]) == (409, "stale_pharmacy_review")
    client.portal.call(runtime.drain)
    [current] = waiting(client, pharmacist, pid)
    assert current["graph_id"] == refreshed
    node = next(n for n in graph(client, pharmacist, refreshed)["graph"]["nodes"] if n["node_id"] == "pharma")
    assert {"allergy-order", "allergy-after-orders"} <= set(node["input_item_ids"])
    output = next(o for o in current["outputs"] if o["output_type"] == "MedicationIssues")
    assert {"allergy-order", "allergy-after-orders"} <= set(output["cites"])
    [issue] = [issue for issue in output["issues"] if issue["issue_type"] == "allergy_conflict"]
    assert issue["rule_id"] == "pharma.tmt.allergy_overlap"
    assert set(issue["conflicting_sources"]) == {"allergy-order", "allergy-after-orders"}
    [drug] = issue["drugs"]
    assert (drug["code_system"], drug["code"], drug["tmt_release"]) == ("tmt", "101", TMT_RELEASE)
    assert_reference_screening(output["fest_screening"], ["allergy-order:0", "allergy-order:1"])
    assert decide(client, pharmacist, current["checkpoint_id"], current["outputs"]).status_code == 201


def test_new_allergy_makes_every_pending_pharmacy_review_of_the_patient_stale(client):
    """T3 reads allergies from every visit, so a pending review in another visit can't be signed either."""
    doctor = login(client, "doctor-demo")
    nurse = login(client, "nurse-demo")
    pharmacist = login(client, "pharmacist-demo")
    pid = new_patient(client, doctor)
    order = {"list_kind": "new_order", "entries": [{"name": "amoxicillin"}]}
    post(client, doctor, base(pid, "old-visit-order", "MedicationList", encounter_id="historic", **order))
    post(client, doctor, base(pid, "this-visit-order", "MedicationList", **order))
    runtime = make_runtime(client, runner=default_registry(FakeModel()))
    client.portal.call(runtime.drain)
    pending = waiting(client, pharmacist, pid)
    assert len(pending) == 2
    assert post(client, nurse, base(pid, "late-allergy", "AllergyHistory", status="present", allergens=["penicillin"]))
    for review in pending:
        r = decide(client, pharmacist, review["checkpoint_id"], review["outputs"])
        assert (r.status_code, r.json()["code"]) == (409, "stale_pharmacy_review")


def test_replaced_order_retires_t3_and_suppresses_stale_waiting_event(client, db_rows):
    doctor = login(client, "doctor-demo")
    pharmacist = login(client, "pharmacist-demo")
    pid = new_patient(client, doctor)
    first = base(pid, "first-order", "MedicationList", list_kind="new_order", entries=[{"name": "amoxicillin"}])
    original = post(client, doctor, first)
    runtime = make_runtime(client, runner=default_registry(FakeModel()))
    client.portal.call(runtime.drain)
    [old] = waiting(client, pharmacist, pid)
    assert old["graph_id"] == original

    second = first | {"item_id": "second-order", "supersedes_item_id": first["item_id"]}
    superseded = post(client, doctor, second)
    newest = post(client, doctor, second | {"item_id": "latest-order", "supersedes_item_id": second["item_id"]})
    assert decide(client, pharmacist, old["checkpoint_id"], old["outputs"]).json()["code"] == "stale_pharmacy_review"
    client.portal.call(runtime.drain)
    [current] = waiting(client, pharmacist, pid)
    assert current["graph_id"] == newest
    events = db_rows("SELECT graph_id FROM events WHERE patient_id = $1 AND type = 'checkpoint_waiting'", pid)
    assert {event["graph_id"] for event in events} == {original, newest}
    assert graph(client, pharmacist, superseded)["status"] == "waiting_confirmation"
