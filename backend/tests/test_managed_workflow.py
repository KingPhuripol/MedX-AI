"""Managed encounter commands against the PostgreSQL and S3 test fixtures."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from medx_contracts import TypeName
from medx_contracts.nodes import NodeKind, ProviderKind
from medx_graph import FailureKind, NodeFailure
from sqlalchemy.exc import IntegrityError

from medx_backend import store, workflow, workflow_state
from medx_backend.runtime import jobs

from .conftest import login
from .test_runtime import (
    FakeModel,
    base,
    confirm_all,
    default_registry,
    intake,
    lab,
    make_runtime,
    post,
    runs,
    vitals,
    waiting,
)


def start_visit(client, nurse, patient_id, command_id="open", prior=None):
    result = client.post(
        f"/patients/{patient_id}/encounters", headers=nurse,
        json={"command_id": command_id, "expected_current_encounter_id": prior},
    )
    assert result.status_code == 201, result.text
    return result.json()


def new_visit(client, nurse):
    result = client.post("/patients", json={"display_name": "Synthetic workflow"}, headers=nurse)
    assert result.status_code == 201, result.text
    patient_id = result.json()["patient_id"]
    return patient_id, start_visit(client, nurse, patient_id)["encounter_id"]


def act(client, headers, encounter_id, work, kind, **fields):
    payload = {
        "work_item_id": work["work_item_id"], "expected_revision": work["revision"],
        "command_id": fields.pop("command_id", kind), "kind": kind, **fields,
    }
    return client.post(f"/encounters/{encounter_id}/actions", headers=headers, json=payload)


def work(client, headers, encounter_id, kind):
    result = client.get("/work-items", headers=headers, params={"encounter_id": encounter_id})
    assert result.status_code == 200, result.text
    [item] = [item for item in result.json() if item["kind"] == kind]
    return item


def visit_workflow(client, headers, encounter_id):
    response = client.get(f"/encounters/{encounter_id}/workflow", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def decision(client, headers, checkpoint):
    return client.post(
        f"/checkpoints/{checkpoint['checkpoint_id']}/decision", headers=headers, json=confirm_all(checkpoint)
    )


def handoff(client, runtime, nurse, patient_id, encounter_id):
    old = post(client, nurse, intake(patient_id) | {"encounter_id": encounter_id})
    current = post(client, nurse, vitals(patient_id) | {"encounter_id": encounter_id})
    client.portal.call(runtime.drain)
    [selected] = waiting(client, nurse, patient_id)
    assert selected["graph_id"] == current
    stale = client.post(f"/checkpoints/{old}:nurse_check/decision", headers=nurse, json=confirm_all(selected))
    assert (stale.status_code, stale.json()["code"]) == (409, "stale_checkpoint")
    response = decision(client, nurse, selected)
    assert response.status_code == 201, response.text


def test_manual_handoff_routes_an_intake_without_any_graph(client, db_rows):
    nurse, doctor = (login(client, name) for name in ("nurse-demo", "doctor-demo"))
    pid, eid = new_visit(client, nurse)
    intake_task = work(client, nurse, eid, "intake")
    command = {"department": "cardiology", "rationale": "Documented nursing selection."}
    assert any(option["kind"] == "refer_to_department"
               for option in visit_workflow(client, nurse, eid)["available_commands"])
    assert act(client, doctor, eid, intake_task, "refer_to_department", **command).status_code == 403
    assert act(client, nurse, eid, intake_task, "refer_to_department", department="unlisted").status_code == 422
    saved = act(client, nurse, eid, intake_task, "refer_to_department", **command)
    assert saved.status_code == 201, saved.text
    handoff = saved.json()
    assert handoff["kind"] == "nurse_handoff" and handoff["handoff_source"] == "manual"
    assert handoff["department"] == "cardiology" and handoff["reason"] == command["rationale"]
    assert handoff["graph_id"] is None and handoff["confirmation_item_id"] is None
    assert act(client, nurse, eid, intake_task, "refer_to_department", **command).json() == handoff
    assert visit_workflow(client, doctor, eid)["current_handoff_action_id"] == handoff["action_id"]
    assert work(client, doctor, eid, "doctor_consult")["status"] == "open"
    assert prescribe(client, doctor, pid, eid, "manual-referral-order").status_code == 201
    assert db_rows("SELECT graph_id FROM graphs WHERE patient_id = $1", pid) == []


def test_manual_handoff_pins_the_pending_t1_and_reopens_after_new_evidence(client):
    nurse, doctor = (login(client, name) for name in ("nurse-demo", "doctor-demo"))
    pid, eid = new_visit(client, nurse)
    graph_id = post(client, nurse, vitals(pid, "first-manual-vitals", spo2=97) | {"encounter_id": eid})
    waiting_task = work(client, nurse, eid, "t1_review")
    saved = act(client, nurse, eid, waiting_task, "refer_to_department", department="internal_medicine")
    assert saved.status_code == 201, saved.text
    handoff = saved.json()
    assert handoff["handoff_basis_graph_id"] == graph_id and handoff["graph_id"] is None
    assert work(client, doctor, eid, "doctor_consult")["status"] == "open"
    runtime = make_runtime(client, runner=default_registry(FakeModel()))
    client.portal.call(runtime.drain)
    assert waiting(client, nurse, pid) == []
    after = visit_workflow(client, doctor, eid)
    assert after["current_handoff_action_id"] == handoff["action_id"]
    assert after["reviews"][0]["graph_id"] == graph_id
    new_graph = post(client, nurse, vitals(pid, "updated-manual-vitals", spo2=98) | {"encounter_id": eid})
    assert new_graph != graph_id
    assert visit_workflow(client, doctor, eid)["current_handoff_action_id"] is None
    assert work(client, doctor, eid, "doctor_consult")["blocked_reason"] == "nurse_review_pending"
    stale = act(client, nurse, eid, waiting_task, "refer_to_department", command_id="again", department="neurology")
    assert (stale.status_code, stale.json()["code"]) == (409, "stale_work_item")
    new_task = work(client, nurse, eid, "t1_review")
    resent = act(client, nurse, eid, new_task, "refer_to_department", command_id="updated", department="neurology")
    assert resent.status_code == 201, resent.text
    assert visit_workflow(client, doctor, eid)["current_handoff_action_id"] == resent.json()["action_id"]


def test_medication_assessment_precondition_is_scoped_and_idempotent(client, db_rows):
    nurse, doctor, pharmacist = (login(client, role) for role in ("nurse-demo", "doctor-demo", "pharmacist-demo"))
    pid, encounter_id = new_visit(client, nurse)
    path = f"/patients/{pid}/items"
    first = base(pid, "allergy-basis", "AllergyHistory", encounter_id=encounter_id,
                 status="confirmed_none", allergens=[])
    latest = first | {"item_id": "allergy-correction", "status": "present", "allergens": ["Synthetic allergen"]}
    stale = first | {"item_id": "allergy-stale"}
    assert client.post(path, headers=nurse, params={"expected_latest_item_id": ""}, json=first).status_code == 201
    guard = {"expected_latest_item_id": first["item_id"]}
    correction = client.post(path, headers=pharmacist, params=guard, json=latest)
    assert correction.status_code == 201, correction.text
    conflict = client.post(path, headers=doctor, params=guard, json=stale)
    assert (conflict.status_code, conflict.json()["code"]) == (409, "stale_medication_evidence")
    assert client.post(path, headers=pharmacist, params=guard, json=latest).json() == correction.json()
    assert db_rows(
        "SELECT item_id, author_id FROM data_items WHERE encounter_id = $1 ORDER BY item_id", encounter_id,
    ) == [
        {"item_id": "allergy-basis", "author_id": "nurse-demo"},
        {"item_id": "allergy-correction", "author_id": "pharmacist-demo"},
    ]


def test_staff_lab_can_use_transaction_report_time(client):
    nurse, doctor = (login(client, role) for role in ("nurse-demo", "doctor-demo"))
    pid, encounter_id = new_visit(client, nurse)
    body = lab(pid, "server-lab-time") | {"encounter_id": encounter_id}
    path = f"/patients/{pid}/items"
    response = client.post(path, headers=doctor, json=body, params={"use_server_lab_report_time": True})
    assert response.status_code == 201, response.text
    timeline = client.get(f"/patients/{pid}/timeline", headers=doctor).json()
    [item] = [item for item in timeline if item["item_id"] == body["item_id"]]
    assert item["results"][0]["reported_at"] == item["available_at"]
    assert client.post(path, headers=doctor, json=body, params={"use_server_lab_report_time": True}).json() == response.json()


def test_cached_critical_alert_identifies_its_current_graph(client):
    nurse = login(client, "nurse-demo")
    pid, encounter_id = new_visit(client, nurse)
    runtime = make_runtime(client, runner=default_registry(FakeModel()))
    first_id = post(client, nurse, vitals(pid, "red-flag-vitals", spo2=84) | {"encounter_id": encounter_id})
    client.portal.call(runtime.drain)
    note = base(pid, "followup-note", "ClinicalText", encounter_id=encounter_id, kind="clinical_note",
                language="en", text="Fictional non-intake note added while the nurse review waits.")
    next_id = post(client, nurse, note)
    client.portal.call(runtime.drain)
    next_graph = client.get(f"/graphs/{next_id}", headers=nurse).json()
    assert runs(next_graph)["red_flag"]["status"] == "cached"
    report = next(output for output in next_graph["outputs"] if output["output_type"] == "Alerts")
    assert report["graph_id"] == first_id
    assert any(alert["severity"] == "critical" for alert in report["alerts"])
    workflow_after = visit_workflow(client, nurse, encounter_id)
    assert set(workflow_after["alert_graph_ids"][report["output_id"]]) == {first_id, next_id}
    assert [output["output_id"] for output in workflow_after["alerts"]].count(report["output_id"]) == 1


def test_managed_handoff_completes_without_medication_and_preserves_an_older_visit(client, db_rows):
    nurse, doctor, pharmacist = (login(client, u) for u in ("nurse-demo", "doctor-demo", "pharmacist-demo"))
    p, e = new_visit(client, doctor)
    runtime = make_runtime(client)
    handoff(client, runtime, nurse, p, e)
    consult = work(client, doctor, e, "doctor_consult")
    assert visit_workflow(client, nurse, e)["available_commands"] == []
    [option] = visit_workflow(client, doctor, e)["available_commands"]
    assert (option["kind"], option["work_item_id"], option["expected_revision"]) == (
        "complete_no_medication", consult["work_item_id"], consult["revision"],
    )
    first = act(client, doctor, e, consult, "complete_no_medication", command_id="open")
    assert first.status_code == 201, first.text
    assert first.json()["kind"] == "completed_no_medication"
    assert act(client, doctor, e, consult, "complete_no_medication", command_id="open").json() == first.json()
    changed = act(client, doctor, e, consult, "complete_no_medication", command_id="open", note="Different request")
    assert (changed.status_code, changed.json()["code"]) == (409, "idempotency_conflict")
    assert not db_rows("SELECT graph_id FROM compile_jobs WHERE encounter_id=$1 AND stage='t3'", e)
    assert client.get("/work-items", headers=pharmacist, params={"encounter_id": e}).json() == []

    next_visit = start_visit(client, nurse, p, command_id="second", prior=e)
    assert next_visit["encounter_id"] != e
    assert start_visit(client, doctor, p)["encounter_id"] == e  # opening receipt despite command reuse and rollover
    r = client.post(f"/patients/{p}/items", headers=nurse, json=intake(p, "unbound") | {"encounter_id": None})
    assert (r.status_code, r.json()["code"]) == (409, "encounter_required")
    [old, new] = sorted(
        client.get(f"/patients/{p}/encounters", headers=doctor).json(), key=lambda visit: visit["opened_at"]
    )
    assert old["retired_at"] and new["retired_at"] is None


def test_managed_holds_and_revisions_track_two_prescribers(client, raw_db):
    nurse, doctor, pharmacist = (login(client, u) for u in ("nurse-demo", "doctor-demo", "pharmacist-demo"))
    raw_db(
        "INSERT INTO users (user_id, username, display_name, role, password_hash, active, created_at)"
        " SELECT 'doctor-other', 'doctor-other', 'Other Synthetic Doctor', role, password_hash, true, now()"
        " FROM users WHERE user_id='doctor-demo'"
    )
    other = login(client, "doctor-other")
    p, e = new_visit(client, nurse)
    runtime = make_runtime(client, runner=default_registry(FakeModel()))
    handoff(client, runtime, nurse, p, e)

    def order(item_id, **extra):
        return base(p, item_id, "MedicationList", list_kind="new_order", entries=[{"name": "amoxicillin"}]) | {
            "encounter_id": e, **extra,
        }

    post(client, doctor, order("batch-a"))
    post(client, other, order("batch-b"))
    premature = client.post(
        f"/patients/{p}/items", headers=other, json=order("without-hold", supersedes_item_id="batch-a"),
    )
    assert (premature.status_code, premature.json()["code"]) == (409, "invalid_transition")
    client.portal.call(runtime.drain)
    review = work(client, pharmacist, e, "pharmacy_review")
    held = act(client, pharmacist, e, review, "hold_prescription", order_item_id="batch-a", reason="Clarify")
    assert held.status_code == 201, held.text
    assert act(client, pharmacist, e, review, "hold_prescription", order_item_id="batch-a",
               reason="Clarify").json() == held.json()
    admin = login(client, "admin-demo")

    def queue_has_visit(headers, role):
        result = client.get("/queue", headers=headers, params={"role": role})
        assert result.status_code == 200, result.text
        return any(entry["patient"]["patient_id"] == p for entry in result.json())

    assert queue_has_visit(admin, "doctor")
    assert queue_has_visit(doctor, "doctor")
    assert not queue_has_visit(other, "doctor")
    assert not queue_has_visit(nurse, "admin")
    review = work(client, pharmacist, e, "pharmacy_review")
    second = act(client, pharmacist, e, review, "hold_prescription", order_item_id="batch-b",
                 reason="Clarify second batch", command_id="hold-other")
    assert second.status_code == 201, second.text
    assert visit_workflow(client, pharmacist, e)["available_commands"] == []
    assert work(client, doctor, e, "order_revision")["order_item_id"] == "batch-a"
    assert work(client, other, e, "order_revision")["order_item_id"] == "batch-b"
    next_visit = start_visit(client, nurse, p, command_id="next", prior=e)["encounter_id"]
    assert work(client, nurse, next_visit, "intake")["status"] == "open"
    r = client.post(f"/patients/{p}/items", headers=other, json=order("wrong-owner", supersedes_item_id="batch-a"))
    assert (r.status_code, r.json()["code"]) == (403, "not_prescribing_doctor")
    post(client, doctor, order("batch-a-revised", supersedes_item_id="batch-a"))
    client.portal.call(runtime.drain)
    assert work(client, other, e, "order_revision")["order_item_id"] == "batch-b"
    assert work(client, pharmacist, e, "pharmacy_review")["blocked_reason"] == "active_hold"
    post(client, other, order("batch-b-revised", supersedes_item_id="batch-b"))
    client.portal.call(runtime.drain)

    [checkpoint] = waiting(client, pharmacist, p)
    blocked = decision(client, pharmacist, checkpoint)
    assert (blocked.status_code, blocked.json()["code"]) == (409, "use_encounter_action")
    review = work(client, pharmacist, e, "pharmacy_review")
    done = act(client, pharmacist, e, review, "record_pharmacy_review", decision=confirm_all(checkpoint))
    assert done.status_code == 201, done.text
    assert done.json()["reviewed_order_ids"] == ["batch-a-revised", "batch-b-revised"]
    assert done.json()["snapshot_hash"]
    assert client.get(f"/patients/{p}", headers=nurse).json()["encounter_id"] == next_visit


def test_failed_replacement_keeps_prior_review_readable_and_retry_recovers(client, raw_db):
    nurse, doctor = (login(client, username) for username in ("nurse-demo", "doctor-demo"))
    patient_id, encounter_id = new_visit(client, nurse)
    runtime = make_runtime(client)
    initial = post(client, nurse, intake(patient_id) | {"encounter_id": encounter_id})
    client.portal.call(runtime.drain)
    [prior] = waiting(client, nurse, patient_id)
    assert prior["graph_id"] == initial

    replacement = post(client, nurse, vitals(patient_id) | {"encounter_id": encounter_id})
    [processing] = visit_workflow(client, nurse, encounter_id)["reviews"]
    assert (processing["last_usable_graph_id"], processing["stale_reason"]) == (initial, "processing")
    raw_db("UPDATE compile_jobs SET status='failed', error='SyntheticFailure' WHERE graph_id=$1", replacement)
    client.portal.call(runtime.drain)
    failed = visit_workflow(client, nurse, encounter_id)
    [review] = failed["reviews"]
    assert (review["graph_id"], review["failure_code"], review["last_usable_graph_id"]) == (
        replacement, "compile_failed", initial,
    )
    assert client.get(f"/graphs/{initial}", headers=nurse).status_code == 200
    stale = decision(client, nurse, prior)
    assert (stale.status_code, stale.json()["code"]) == (409, "stale_checkpoint")
    assert visit_workflow(client, doctor, encounter_id)["available_commands"] == []

    failed_work = work(client, nurse, encounter_id, "t1_review")
    [retry_option] = [option for option in failed["available_commands"] if option["kind"] == "retry_stage"]
    assert any(option["kind"] == "refer_to_department" for option in failed["available_commands"])
    assert (retry_option["kind"], retry_option["work_item_id"]) == ("retry_stage", failed_work["work_item_id"])
    retry = act(client, nurse, encounter_id, failed_work, "retry_stage")
    assert retry.status_code == 201, retry.text
    client.portal.call(runtime.drain)
    [current] = waiting(client, nurse, patient_id)
    assert current["graph_id"] not in (initial, replacement)
    assert act(client, nurse, encounter_id, failed_work, "retry_stage").json() == retry.json()
    assert decision(client, nurse, current).status_code == 201


def test_reviewing_an_abstention_or_rejection_keeps_intake_with_the_nurse(client):
    nurse, doctor = (login(client, username) for username in ("nurse-demo", "doctor-demo"))
    patient_id, encounter_id = new_visit(client, nurse)
    runtime = make_runtime(client)
    post(client, nurse, intake(patient_id) | {"encounter_id": encounter_id})
    client.portal.call(runtime.drain)
    [abstention] = waiting(client, nurse, patient_id)
    assert any(output["output_type"] == TypeName.ABSTENTION for output in abstention["outputs"])
    assert decision(client, nurse, abstention).status_code == 201

    def assert_no_handoff():
        view = visit_workflow(client, doctor, encounter_id)
        assert not any(action["kind"] == "nurse_handoff" for action in view["actions"])
        assert view["available_commands"] == []
        assert work(client, nurse, encounter_id, "intake")["status"] == "open"
        order = prescribe(client, doctor, patient_id, encounter_id, "premature-order")
        assert (order.status_code, order.json()["code"]) == (409, "pending_review_exists")
        rollover = client.post(f"/patients/{patient_id}/encounters", headers=nurse, json={
            "command_id": "unfinished", "expected_current_encounter_id": encounter_id,
        })
        assert (rollover.status_code, rollover.json()["code"]) == (409, "active_encounter")

    assert_no_handoff()
    post(client, nurse, vitals(patient_id) | {"encounter_id": encounter_id})
    client.portal.call(runtime.drain)
    [recommendation] = waiting(client, nurse, patient_id)
    [department] = [o for o in recommendation["outputs"] if o["output_type"] == TypeName.DEPARTMENT_SUGGESTION]
    reviews = confirm_all(recommendation)
    for review in reviews["reviews"]:
        if review["output_id"] == department["output_id"]:
            review["decision"] = "reject"
    rejected = client.post(f"/checkpoints/{recommendation['checkpoint_id']}/decision", headers=nurse, json=reviews)
    assert rejected.status_code == 201, rejected.text
    assert_no_handoff()

    post(client, nurse, vitals(patient_id, "repeat-vitals") | {"encounter_id": encounter_id})
    client.portal.call(runtime.drain)
    [fresh] = waiting(client, nurse, patient_id)
    assert decision(client, nurse, fresh).status_code == 201
    assert work(client, doctor, encounter_id, "doctor_consult")["status"] == "open"


def test_checkpoint_and_work_are_ready_before_repair_scan(client, raw_db, db_rows):
    nurse = login(client, "nurse-demo")
    patient_id, encounter_id = new_visit(client, nurse)
    raw_db(
        "INSERT INTO encounters (encounter_id, patient_id, opened_by, opened_at, retired_at)"
        " SELECT 'a-retired-' || n, $1, 'nurse-demo', now(), now() FROM generate_series(1, 105) n",
        patient_id,
    )
    runtime = make_runtime(client)
    graph_id = post(client, nurse, intake(patient_id) | {"encounter_id": encounter_id})

    async def execute_without_periodic_repair():
        compiled = await jobs.compile_next(runtime.sessionmaker, runtime.profile)
        assert compiled is not None and compiled.graph_id == graph_id
        await runtime._execute(graph_id)

    client.portal.call(execute_without_periodic_repair)
    [event] = db_rows("SELECT type FROM events WHERE type='checkpoint_waiting' AND graph_id=$1", graph_id)
    assert event["type"] == "checkpoint_waiting"
    [checkpoint] = waiting(client, nurse, patient_id)
    assert checkpoint["graph_id"] == graph_id
    task = work(client, nurse, encounter_id, "t1_review")
    assert task["status"] == "open" and task["graph_id"] == graph_id
    assert client.portal.call(workflow_state.reconcile_workflows, runtime.sessionmaker) == ""


def test_new_vitals_refresh_t1_and_t2_without_replacing_either_stage_with_the_other(client):
    nurse, doctor = (login(client, name) for name in ("nurse-demo", "doctor-demo"))
    patient_id, encounter_id = new_visit(client, nurse)
    runtime = make_runtime(client)
    handoff(client, runtime, nurse, patient_id, encounter_id)
    original = post(client, doctor, lab(patient_id) | {"encounter_id": encounter_id})
    client.portal.call(runtime.drain)
    [old_checkpoint] = waiting(client, doctor, patient_id)
    assert old_checkpoint["graph_id"] == original and old_checkpoint["reviewer_role"] == "doctor"

    t1 = post(client, nurse, vitals(patient_id, "follow-up-vitals") | {"encounter_id": encounter_id})
    stale = decision(client, doctor, old_checkpoint)
    assert (stale.status_code, stale.json()["code"]) == (409, "stale_checkpoint")
    client.portal.call(runtime.drain)
    checkpoints = {cp["reviewer_role"]: cp for cp in waiting(client, doctor, patient_id)}
    assert checkpoints["nurse"]["graph_id"] == t1
    assert checkpoints["doctor"]["graph_id"] != original
    assert decision(client, doctor, checkpoints["doctor"]).status_code == 201
    assert work(client, doctor, encounter_id, "doctor_consult")["blocked_reason"] == "nurse_review_pending"
    assert decision(client, nurse, checkpoints["nurse"]).status_code == 201
    assert work(client, doctor, encounter_id, "doctor_consult")["status"] == "open"


def test_failed_reader_abstention_is_retryable_and_suppresses_waiting_event(client, db_rows):
    nurse = login(client, "nurse-demo")
    patient_id, encounter_id = new_visit(client, nurse)
    model = FakeModel({"read_text": [NodeFailure(FailureKind.REFUSED, "synthetic reader failure")]})
    runtime = make_runtime(client, model=model)
    post(client, nurse, intake(patient_id) | {"encounter_id": encounter_id})
    failed_id = post(client, nurse, vitals(patient_id) | {"encounter_id": encounter_id})

    async def execute_latest():
        # Compile the older intake without running it. The first Reader call fails on the selected attempt.
        await jobs.compile_next(runtime.sessionmaker, runtime.profile)
        await jobs.compile_next(runtime.sessionmaker, runtime.profile)
        await runtime._execute(failed_id)

    client.portal.call(execute_latest)
    task = work(client, nurse, encounter_id, "t1_review")
    assert (task["graph_id"], task["blocked_reason"]) == (failed_id, "reader_failed")
    assert waiting(client, nurse, patient_id) == []
    assert not db_rows("SELECT id FROM events WHERE graph_id=$1 AND type='checkpoint_waiting'", failed_id)
    assert act(client, nurse, encounter_id, task, "retry_stage").status_code == 201
    client.portal.call(runtime.drain)
    [fresh] = waiting(client, nurse, patient_id)
    assert decision(client, nurse, fresh).status_code == 201


def test_compile_failure_updates_work_without_periodic_repair(client, monkeypatch):
    nurse = login(client, "nurse-demo")
    patient_id, encounter_id = new_visit(client, nurse)
    runtime = make_runtime(client)

    def fail_compile(*args, **kwargs):
        raise jobs.CompileError(["synthetic compiler failure"])

    async def skip_periodic_repair(*args, **kwargs):
        return ""

    monkeypatch.setattr(jobs, "compile_graph", fail_compile)
    monkeypatch.setattr(workflow_state, "reconcile_workflows", skip_periodic_repair)
    graph_id = post(client, nurse, intake(patient_id) | {"encounter_id": encounter_id})
    client.portal.call(runtime.tick)
    task = work(client, nurse, encounter_id, "t1_review")
    [attempt] = visit_workflow(client, nurse, encounter_id)["reviews"]
    assert (task["blocked_reason"], attempt["graph_id"], attempt["failure_code"]) == (
        "compile_failed", graph_id, "compile_failed",
    )


def test_terminal_graph_failure_updates_work_without_periodic_repair(client):
    nurse = login(client, "nurse-demo")
    patient_id, encounter_id = new_visit(client, nurse)
    registry = default_registry(FakeModel())

    async def fail_red_flag(*args):
        return NodeFailure(FailureKind.REFUSED, "synthetic rules failure")

    registry.register(NodeKind.RED_FLAG, ProviderKind.RULES, fail_red_flag)
    runtime = make_runtime(client, runner=registry)
    graph_id = post(client, nurse, intake(patient_id) | {"encounter_id": encounter_id})

    async def compile_and_run():
        assert (await jobs.compile_next(runtime.sessionmaker, runtime.profile)).graph_id == graph_id
        await runtime._execute(graph_id)

    client.portal.call(compile_and_run)
    assert work(client, nurse, encounter_id, "t1_review")["blocked_reason"] == "graph_failed"
    assert waiting(client, nurse, patient_id) == []


def test_late_allergy_refreshes_both_actionable_visits_then_only_current(client, db_rows):
    nurse, doctor, pharmacist = (login(client, name) for name in ("nurse-demo", "doctor-demo", "pharmacist-demo"))
    patient_id, older = new_visit(client, nurse)
    runtime = make_runtime(client, runner=default_registry(FakeModel()))
    handoff(client, runtime, nurse, patient_id, older)
    assert prescribe(client, doctor, patient_id, older, "older-order").status_code == 201
    newer = start_visit(client, nurse, patient_id, command_id="next", prior=older)["encounter_id"]
    post(client, nurse, intake(patient_id, "newer-intake") | {"encounter_id": newer})
    post(client, nurse, vitals(patient_id, "newer-vitals") | {"encounter_id": newer})
    client.portal.call(runtime.drain)
    [nurse_checkpoint] = [cp for cp in waiting(client, nurse, patient_id) if cp["reviewer_role"] == "nurse"]
    assert decision(client, nurse, nurse_checkpoint).status_code == 201
    assert prescribe(client, doctor, patient_id, newer, "newer-order").status_code == 201
    client.portal.call(runtime.drain)
    previous = {encounter: work(client, pharmacist, encounter, "pharmacy_review") for encounter in (older, newer)}
    checkpoints = {cp["graph_id"]: cp for cp in waiting(client, pharmacist, patient_id)}

    def allergy(item_id):
        return base(patient_id, item_id, "AllergyHistory", encounter_id=newer,
                    status="present", allergens=["synthetic allergen"])

    post(client, nurse, allergy("cross-visit-allergy"))
    assert {row["managed_encounter_id"] for row in db_rows(
        "SELECT managed_encounter_id FROM compile_jobs WHERE trigger_item_id='cross-visit-allergy'",
    )} == {older, newer}
    for encounter, task in previous.items():
        stale = act(client, pharmacist, encounter, task, "record_pharmacy_review",
                    decision=confirm_all(checkpoints[task["graph_id"]]))
        assert (stale.status_code, stale.json()["code"]) == (409, "stale_work_item")

    client.portal.call(runtime.drain)
    checkpoints = {cp["graph_id"]: cp for cp in waiting(client, pharmacist, patient_id)}
    for encounter in (older, newer):
        task = work(client, pharmacist, encounter, "pharmacy_review")
        graph_id = task["graph_id"]
        snapshot = client.get(f"/graphs/{graph_id}/snapshot", headers=pharmacist).json()
        assert any(item["item_id"] == "cross-visit-allergy" for item in snapshot["items"])
        saved = act(client, pharmacist, encounter, task, "record_pharmacy_review",
                    decision=confirm_all(checkpoints[graph_id]))
        assert saved.status_code == 201, saved.text

    post(client, nurse, allergy("after-pharmacy-review"))
    assert db_rows(
        "SELECT managed_encounter_id FROM compile_jobs WHERE trigger_item_id='after-pharmacy-review'",
    ) == [{"managed_encounter_id": newer}]
    earlier_home_review = base(patient_id, "historical-home-review", "HomeMedicationReview",
                               encounter_id=older, entries=[])
    assert post(client, pharmacist, earlier_home_review) is None
    assert not any(item["status"] in ("open", "blocked") and item["kind"] == "pharmacy_review"
                   for item in visit_workflow(client, pharmacist, older)["work_items"])


def test_unrelated_decision_integrity_error_rolls_back_without_edit_conflict(client, monkeypatch):
    nurse = login(client, "nurse-demo")
    patient_id, encounter_id = new_visit(client, nurse)
    runtime = make_runtime(client)
    post(client, nurse, intake(patient_id) | {"encounter_id": encounter_id})
    post(client, nurse, vitals(patient_id) | {"encounter_id": encounter_id})
    client.portal.call(runtime.drain)
    [checkpoint] = waiting(client, nurse, patient_id)

    async def fail_ledger(*args, **kwargs):
        raise IntegrityError("synthetic ledger write", {}, ValueError("synthetic constraint failure"))

    with monkeypatch.context() as patch:
        patch.setattr(workflow, "record_action", fail_ledger)
        response = decision(client, nurse, checkpoint)
        assert response.status_code == 500, response.text
    assert decision(client, nurse, checkpoint).status_code == 201


def prescribe(client, doctor, patient_id, encounter_id, item_id):
    return client.post(f"/patients/{patient_id}/items", headers=doctor, json=base(
        patient_id, item_id, "MedicationList", encounter_id=encounter_id,
        list_kind="new_order", entries=[{"name": "amoxicillin"}],
    ))


def test_managed_close_and_order_commit_only_one_outcome(client, db_rows):
    nurse, doctor = (login(client, username) for username in ("nurse-demo", "doctor-demo"))
    patient_id, encounter_id = new_visit(client, nurse)
    handoff(client, make_runtime(client), nurse, patient_id, encounter_id)
    consult = work(client, doctor, encounter_id, "doctor_consult")
    ready = Barrier(2, timeout=5)

    def close():
        ready.wait()
        return act(client, doctor, encounter_id, consult, "complete_no_medication")

    def order():
        ready.wait()
        return prescribe(client, doctor, patient_id, encounter_id, "race-order")

    with ThreadPoolExecutor(max_workers=2) as executor:
        closing, ordering = executor.submit(close), executor.submit(order)
        closed, ordered = closing.result(timeout=10), ordering.result(timeout=10)
    assert sorted((closed.status_code, ordered.status_code)) == [201, 409]
    assert len(db_rows("SELECT id FROM compile_jobs WHERE trigger_item_id='race-order'")) == (ordered.status_code == 201)
    assert len(db_rows(
        "SELECT action_id FROM encounter_actions WHERE encounter_id=$1 AND kind='completed_no_medication'", encounter_id,
    )) == (closed.status_code == 201)


def test_pharmacy_hold_and_signature_commit_only_one_outcome(client, db_rows):
    nurse, doctor, pharmacist = (login(client, name) for name in ("nurse-demo", "doctor-demo", "pharmacist-demo"))
    patient_id, encounter_id = new_visit(client, nurse)
    runtime = make_runtime(client, runner=default_registry(FakeModel()))
    handoff(client, runtime, nurse, patient_id, encounter_id)
    assert prescribe(client, doctor, patient_id, encounter_id, "contested-order").status_code == 201
    client.portal.call(runtime.drain)
    [checkpoint] = waiting(client, pharmacist, patient_id)
    task = work(client, pharmacist, encounter_id, "pharmacy_review")
    ready = Barrier(2, timeout=5)

    def sign():
        ready.wait()
        return act(client, pharmacist, encounter_id, task, "record_pharmacy_review", decision=confirm_all(checkpoint))

    def hold():
        ready.wait()
        return act(client, pharmacist, encounter_id, task, "hold_prescription",
                   order_item_id="contested-order", reason="Clarify")

    with ThreadPoolExecutor(max_workers=2) as executor:
        signing, holding = executor.submit(sign), executor.submit(hold)
        signature, held = signing.result(timeout=10), holding.result(timeout=10)
    assert sorted((signature.status_code, held.status_code)) == [201, 409]
    [action] = db_rows(
        "SELECT kind FROM encounter_actions WHERE encounter_id=$1"
        " AND kind IN ('hold_prescription', 'pharmacy_review_recorded')", encounter_id,
    )
    assert action["kind"] == ("pharmacy_review_recorded" if signature.status_code == 201 else "hold_prescription")


def test_pharmacy_signature_and_receipt_rollback_together(client, db_rows, monkeypatch):
    nurse, doctor, pharmacist = (login(client, u) for u in ("nurse-demo", "doctor-demo", "pharmacist-demo"))
    runtime = make_runtime(client, runner=default_registry(FakeModel()))
    patient_id, encounter_id = new_visit(client, nurse)
    handoff(client, runtime, nurse, patient_id, encounter_id)
    assert prescribe(client, doctor, patient_id, encounter_id, "rollback-order").status_code == 201
    client.portal.call(runtime.drain)
    [checkpoint] = waiting(client, pharmacist, patient_id)
    task = work(client, pharmacist, encounter_id, "pharmacy_review")
    before = visit_workflow(client, pharmacist, encounter_id)

    async def fail(*args, **kwargs):
        raise RuntimeError("injected before commit")

    # The first failure follows the clinical flush. The second follows the ledger and projection flushes.
    for target, name in ((workflow, "record_action"), (workflow.events, "workflow_updated")):
        with monkeypatch.context() as patch:
            patch.setattr(target, name, fail)
            result = act(client, pharmacist, encounter_id, task, "record_pharmacy_review",
                         decision=confirm_all(checkpoint))
            assert result.status_code == 500, result.text
        assert visit_workflow(client, pharmacist, encounter_id) == before
        assert not db_rows("SELECT graph_id FROM checkpoint_decisions WHERE graph_id=$1", checkpoint["graph_id"])

    assert act(client, pharmacist, encounter_id, task, "record_pharmacy_review",
               decision=confirm_all(checkpoint)).status_code == 201


def test_concurrent_pharmacy_edits_keep_the_losing_encounter_open(client, db_rows, monkeypatch):
    nurse, doctor, pharmacist = (login(client, u) for u in ("nurse-demo", "doctor-demo", "pharmacist-demo"))
    runtime = make_runtime(client, runner=default_registry(FakeModel()))
    cases = []
    for n in range(2):
        patient_id, encounter_id = new_visit(client, nurse)
        post(client, nurse, intake(patient_id, f"edit-intake-{n}") | {"encounter_id": encounter_id})
        post(client, nurse, vitals(patient_id, f"edit-vitals-{n}") | {"encounter_id": encounter_id})
        client.portal.call(runtime.drain)
        [checkpoint] = waiting(client, nurse, patient_id)
        assert decision(client, nurse, checkpoint).status_code == 201
        assert prescribe(client, doctor, patient_id, encounter_id, f"edit-order-{n}").status_code == 201
        client.portal.call(runtime.drain)
        [checkpoint] = waiting(client, pharmacist, patient_id)
        body = confirm_all(checkpoint)
        body["reviews"][0].update(decision="edit", edited_output={
            **checkpoint["outputs"][0], "output_id": "concurrent-pharmacy-edit",
        })
        cases.append((encounter_id, work(client, pharmacist, encounter_id, "pharmacy_review"), body))

    original = store.add_item_row
    arrived = asyncio.Event()
    graph_ids = set()

    async def sync_before_output_insert(session, item, **kwargs):
        row = await original(session, item, **kwargs)
        if item.data_type == TypeName.CONFIRMED_RESULT:
            graph_ids.add(item.graph_id)
            if len(graph_ids) == 2:
                arrived.set()
            await asyncio.wait_for(arrived.wait(), timeout=5)
        return row

    monkeypatch.setattr(store, "add_item_row", sync_before_output_insert)

    def sign(case):
        encounter_id, task, body = case
        return act(client, pharmacist, encounter_id, task, "record_pharmacy_review", decision=body)

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(sign, cases))
    assert sorted(response.status_code for response in responses) == [201, 409]
    loser = next(i for i, response in enumerate(responses) if response.status_code == 409)
    assert responses[loser].json()["code"] == "id_conflict"
    assert work(client, pharmacist, cases[loser][0], "pharmacy_review")["status"] == "open"
    assert len(db_rows("SELECT action_id FROM encounter_actions WHERE kind='pharmacy_review_recorded'")) == 1


def test_repair_rebuilds_work_without_waiting_on_another_patient(client, raw_db):
    nurse = login(client, "nurse-demo")
    first, second = sorted((new_visit(client, nurse), new_visit(client, nurse)), key=lambda visit: visit[1])
    raw_db("DELETE FROM work_items WHERE encounter_id IN ($1, $2)", first[1], second[1])
    sessions = client.app.state.sessionmaker

    async def repair_with_first_locked():
        async with sessions.begin() as busy:
            await store.lock_patient(busy, first[0])
            cursor = await asyncio.wait_for(workflow_state.reconcile_workflows(sessions, limit=1), timeout=3)
            assert cursor == first[1]
            cursor = await workflow_state.reconcile_workflows(sessions, after_id=cursor, limit=1)
            assert cursor == second[1]

    client.portal.call(repair_with_first_locked)
    assert visit_workflow(client, nurse, first[1])["work_items"] == []
    assert work(client, nurse, second[1], "intake")["status"] == "open"
    client.portal.call(make_runtime(client).drain)
    restored = visit_workflow(client, nurse, first[1])
    [item] = restored["work_items"]
    assert item["kind"] == "intake" and item["status"] == "open"
    client.portal.call(make_runtime(client).drain)
    assert visit_workflow(client, nurse, first[1]) == restored


def test_finished_work_is_listed_by_status_time_and_limit(client):
    nurse, doctor, pharmacist = (login(client, u) for u in ("nurse-demo", "doctor-demo", "pharmacist-demo"))
    p, e = new_visit(client, nurse)
    runtime = make_runtime(client)
    handoff(client, runtime, nurse, p, e)
    consult = work(client, doctor, e, "doctor_consult")
    assert act(client, doctor, e, consult, "complete_no_medication").status_code == 201

    def listed(headers, **params):
        response = client.get("/work-items", headers=headers, params=params)
        assert response.status_code == 200, response.text
        return [(item["work_item_id"], item["status"]) for item in response.json() if item["encounter_id"] == e]

    assert listed(doctor, encounter_id=e) == []  # open and blocked by default
    assert listed(doctor, status="completed") == [(consult["work_item_id"], "completed")]
    assert listed(doctor, status=["completed", "superseded"], updated_since=consult["created_at"]) == [
        (consult["work_item_id"], "completed"),
    ]
    assert listed(doctor, status="completed", updated_since="2999-01-01T00:00:00Z") == []
    assert all(status == "completed" for _, status in listed(nurse, status="completed"))
    assert listed(pharmacist, status="completed") == []  # another role's finished work stays out
    newest = client.get("/work-items", headers=doctor, params={"status": "completed", "limit": 1}).json()
    assert [item["work_item_id"] for item in newest] == [consult["work_item_id"]]
    assert client.get("/work-items", headers=doctor, params={"status": "done"}).status_code == 422
    assert client.get("/work-items", headers=doctor, params={"limit": 0}).status_code == 422


# ---------------------------------------------------------------- Encounter diagnosis


def diagnosis(patient_id, encounter_id, item_id="dx-1", text="Acute bronchitis", **fields):
    return base(patient_id, item_id, "EncounterDiagnosis", encounter_id=encounter_id,
                diagnoses=[{"text": text, "primary": True}], **fields)


def test_only_a_doctor_records_a_diagnosis(client):
    nurse, doctor, pharmacist, admin = (
        login(client, user) for user in ("nurse-demo", "doctor-demo", "pharmacist-demo", "admin-demo")
    )
    patient_id, encounter_id = new_visit(client, nurse)
    url = f"/patients/{patient_id}/items"
    for headers in (nurse, pharmacist, admin):
        denied = client.post(url, json=diagnosis(patient_id, encounter_id), headers=headers)
        assert denied.status_code == 403 and denied.json()["code"] == "forbidden"
        assert "only a doctor can record a diagnosis" in denied.json()["detail"]
    saved = client.post(url, json=diagnosis(patient_id, encounter_id), headers=doctor)
    assert saved.status_code == 201 and saved.json() == {"item_id": "dx-1", "graph_id": None}


def test_an_import_cannot_create_a_diagnosis(client):
    nurse, admin = login(client, "nurse-demo"), login(client, "admin-demo")
    patient_id, encounter_id = new_visit(client, nurse)
    for kind in ("synthetic", "hospital"):
        item = diagnosis(patient_id, encounter_id, source={"kind": kind})
        del item["data_policy"]
        assert client.post(f"/patients/{patient_id}/items", json=item, headers=admin).status_code == 422


def test_a_diagnosis_needs_an_encounter_of_this_patient(client):
    nurse, doctor = login(client, "nurse-demo"), login(client, "doctor-demo")
    patient_id, _ = new_visit(client, nurse)
    _, other_encounter = new_visit(client, nurse)
    url = f"/patients/{patient_id}/items"
    unknown = client.post(url, json=diagnosis(patient_id, "no-such-visit"), headers=doctor)
    assert unknown.status_code == 404 and unknown.json()["code"] == "not_found"
    foreign = client.post(url, json=diagnosis(patient_id, other_encounter), headers=doctor)
    assert foreign.status_code == 422 and foreign.json()["code"] == "wrong_encounter"
    assert client.post(url, json=diagnosis(patient_id, None), headers=doctor).status_code == 422


def test_diagnoses_are_on_the_timeline_start_no_compile_and_retry_safely(client, db_rows):
    nurse, doctor = login(client, "nurse-demo"), login(client, "doctor-demo")
    patient_id, encounter_id = new_visit(client, nurse)
    url = f"/patients/{patient_id}/items"
    assert client.post(url, json=intake(patient_id, "dx-intake") | {"encounter_id": encounter_id},
                       headers=nurse).status_code == 201
    work_before = visit_workflow(client, nurse, encounter_id)["work_items"]
    jobs_before = db_rows("SELECT id FROM compile_jobs WHERE patient_id=$1", patient_id)

    first = diagnosis(patient_id, encounter_id, "dx-1")
    assert client.post(url, json=first, headers=doctor).json()["graph_id"] is None
    again = client.post(url, json=first, headers=doctor)  # same item_id and body: a retry
    assert again.status_code == 201 and again.json() == {"item_id": "dx-1", "graph_id": None}
    changed = client.post(url, json=diagnosis(patient_id, encounter_id, "dx-1", text="Pneumonia"), headers=doctor)
    assert changed.status_code == 409 and changed.json()["code"] == "id_conflict"
    second = diagnosis(patient_id, encounter_id, "dx-2", text="Pneumonia")
    assert client.post(url, json=second, headers=doctor).status_code == 201

    assert db_rows("SELECT id FROM compile_jobs WHERE patient_id=$1", patient_id) == jobs_before
    assert not db_rows("SELECT id FROM compile_jobs WHERE trigger_item_id IN ('dx-1', 'dx-2')")
    assert visit_workflow(client, nurse, encounter_id)["work_items"] == work_before

    timeline = client.get(f"/patients/{patient_id}/timeline", headers=nurse).json()
    saved = [item for item in timeline if item["data_type"] == "EncounterDiagnosis"]
    assert [item["item_id"] for item in saved] == ["dx-1", "dx-2"]  # the last one is the current diagnosis
    assert saved[1]["diagnoses"][0]["text"] == "Pneumonia"


def test_a_diagnosis_can_be_recorded_on_a_retired_encounter(client, raw_db):
    nurse, doctor = login(client, "nurse-demo"), login(client, "doctor-demo")
    patient_id, old = new_visit(client, nurse)
    raw_db("UPDATE encounters SET retired_at=now() WHERE encounter_id=$1", old)
    saved = client.post(f"/patients/{patient_id}/items", json=diagnosis(patient_id, old), headers=doctor)
    assert saved.status_code == 201, saved.text


def test_the_server_records_who_wrote_the_diagnosis(client):
    nurse, doctor = login(client, "nurse-demo"), login(client, "doctor-demo")
    patient_id, encounter_id = new_visit(client, nurse)
    item = diagnosis(patient_id, encounter_id) | {"recorded_by": "someone-else"}
    assert client.post(f"/patients/{patient_id}/items", json=item, headers=doctor).status_code == 201
    [saved] = [i for i in client.get(f"/patients/{patient_id}/timeline", headers=nurse).json()
               if i["data_type"] == "EncounterDiagnosis"]
    assert saved["recorded_by"] == "doctor-demo"


def test_a_diagnosis_retry_that_echoes_the_author_is_still_a_retry(client):
    nurse, doctor = login(client, "nurse-demo"), login(client, "doctor-demo")
    patient_id, encounter_id = new_visit(client, nurse)
    url = f"/patients/{patient_id}/items"
    item = diagnosis(patient_id, encounter_id, "dx-echo")
    assert client.post(url, json=item, headers=doctor).status_code == 201
    again = client.post(url, json=item | {"recorded_by": "doctor-demo"}, headers=doctor)
    assert again.status_code == 201, again.text
