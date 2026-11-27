"""Managed encounter commands against the PostgreSQL and S3 test fixtures."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from medx_contracts import TypeName

from medx_backend import store, workflow, workflow_state

from .conftest import login
from .test_runtime import FakeModel, base, confirm_all, default_registry, intake, make_runtime, post, vitals, waiting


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


def test_managed_handoff_completes_without_medication_and_preserves_an_older_visit(client, db_rows):
    nurse, doctor, pharmacist = (login(client, u) for u in ("nurse-demo", "doctor-demo", "pharmacist-demo"))
    p, e = new_visit(client, nurse)
    runtime = make_runtime(client)
    handoff(client, runtime, nurse, p, e)
    consult = work(client, doctor, e, "doctor_consult")
    assert visit_workflow(client, nurse, e)["available_commands"] == []
    [option] = visit_workflow(client, doctor, e)["available_commands"]
    assert (option["kind"], option["work_item_id"], option["expected_revision"]) == (
        "complete_no_medication", consult["work_item_id"], consult["revision"],
    )
    first = act(client, doctor, e, consult, "complete_no_medication")
    assert first.status_code == 201, first.text
    assert first.json()["kind"] == "completed_no_medication"
    assert act(client, doctor, e, consult, "complete_no_medication").json() == first.json()
    assert not db_rows("SELECT graph_id FROM compile_jobs WHERE encounter_id=$1 AND stage='t3'", e)
    assert client.get("/work-items", headers=pharmacist, params={"encounter_id": e}).json() == []

    next_visit = start_visit(client, nurse, p, command_id="second", prior=e)
    assert next_visit["encounter_id"] != e
    assert start_visit(client, nurse, p)["encounter_id"] == e  # original receipt despite rollover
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
    [retry_option] = failed["available_commands"]
    assert (retry_option["kind"], retry_option["work_item_id"]) == ("retry_stage", failed_work["work_item_id"])
    retry = act(client, nurse, encounter_id, failed_work, "retry_stage")
    assert retry.status_code == 201, retry.text
    client.portal.call(runtime.drain)
    [current] = waiting(client, nurse, patient_id)
    assert current["graph_id"] not in (initial, replacement)
    assert act(client, nurse, encounter_id, failed_work, "retry_stage").json() == retry.json()
    assert decision(client, nurse, current).status_code == 201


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
