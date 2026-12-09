"""Pharmacist dispense and handover (S1-R49): the work after a signed pharmacy review."""

from medx_contracts.workflow import DISPENSE_CHECKLIST

from medx_backend import workflow_state

from .conftest import login
from .test_managed_workflow import (
    act,
    handoff,
    new_visit,
    prescribe,
    start_visit,
    visit_workflow,
    work,
)
from .test_runtime import FakeModel, base, confirm_all, default_registry, make_runtime, post, waiting

CHECKLIST = [check.value for check in DISPENSE_CHECKLIST]


def signed_visit(client):
    """A visit whose only prescription was signed by the pharmacist, ready to dispense."""
    nurse, doctor, pharmacist = (login(client, name) for name in ("nurse-demo", "doctor-demo", "pharmacist-demo"))
    patient_id, encounter_id = new_visit(client, nurse)
    runtime = make_runtime(client, runner=default_registry(FakeModel()))
    handoff(client, runtime, nurse, patient_id, encounter_id)
    assert prescribe(client, doctor, patient_id, encounter_id, "dispense-order").status_code == 201
    client.portal.call(runtime.drain)
    [checkpoint] = waiting(client, pharmacist, patient_id)
    review = work(client, pharmacist, encounter_id, "pharmacy_review")
    # Nothing to dispense until the review is signed.
    assert not [i for i in visit_workflow(client, pharmacist, encounter_id)["work_items"] if i["kind"] == "dispense"]
    signed = act(client, pharmacist, encounter_id, review, "record_pharmacy_review", decision=confirm_all(checkpoint))
    assert signed.status_code == 201, signed.text
    return {"nurse": nurse, "doctor": doctor, "pharmacist": pharmacist, "patient": patient_id,
            "encounter": encounter_id, "signed": signed.json(), "runtime": runtime}


def hand_over(client, v, dispense, **fields):
    body = {"checklist": CHECKLIST, "received_by": "patient"} | fields
    return act(client, v["pharmacist"], v["encounter"], dispense, "hand_over", **body)


def test_call_then_hand_over_ties_the_record_to_the_signed_review(client, db_rows):
    v = signed_visit(client)
    pharmacist, encounter = v["pharmacist"], v["encounter"]
    dispense = work(client, pharmacist, encounter, "dispense")
    assert (dispense["owner_role"], dispense["status"]) == ("pharmacist", "open")
    assert dispense["graph_id"] == v["signed"]["graph_id"]

    def kinds():
        return {o["kind"] for o in visit_workflow(client, pharmacist, encounter)["available_commands"]}

    assert kinds() == {"call_patient"}  # handover waits for a call

    early = hand_over(client, v, dispense)
    assert (early.status_code, early.json()["code"]) == (409, "patient_not_called")
    first = act(client, pharmacist, encounter, dispense, "call_patient", command_id="call-1", note="No answer")
    assert first.status_code == 201, first.text
    second = act(client, pharmacist, encounter, dispense, "call_patient", command_id="call-2")
    assert second.status_code == 201 and second.json()["action_id"] != first.json()["action_id"]
    assert act(client, pharmacist, encounter, dispense, "call_patient", command_id="call-1",
               note="No answer").json() == first.json()  # a retry returns the saved call
    assert kinds() == {"call_patient", "hand_over"}

    done = hand_over(client, v, dispense, received_by="relative", receiver_name="  Synthetic Relative ", note="Wait")
    assert done.status_code == 201, done.text
    record = done.json()
    assert record["kind"] == "dispensed"
    assert record["reviewed_order_ids"] == v["signed"]["reviewed_order_ids"] == ["dispense-order"]
    assert record["snapshot_hash"] == v["signed"]["snapshot_hash"]
    assert record["related_action_id"] == v["signed"]["action_id"]
    assert (record["received_by"], record["receiver_name"], record["reason"]) == ("relative", "Synthetic Relative", "Wait")
    assert record["checklist"] == CHECKLIST
    assert first.json()["snapshot_hash"] == v["signed"]["snapshot_hash"] and first.json()["reason"] == "No answer"

    after = visit_workflow(client, pharmacist, encounter)
    assert [i["status"] for i in after["work_items"] if i["kind"] == "dispense"] == ["completed"]
    assert not [o for o in after["available_commands"] if o["kind"] in ("call_patient", "hand_over")]
    assert [a["kind"] for a in after["actions"]][-4:] == ["pharmacy_review_recorded", "patient_called",
                                                           "patient_called", "dispensed"]
    assert not [i for i in client.get("/work-items", headers=pharmacist).json() if i["encounter_id"] == encounter]
    assert len(db_rows("SELECT 1 FROM audit_log WHERE action='dispensed' AND target_id=$1", record["action_id"])) == 1

    # The completed dispense at its current revision says why: it was already handed over.
    current = next(i for i in client.get("/work-items", headers=pharmacist, params={
        "encounter_id": encounter, "status": "completed"}).json() if i["kind"] == "dispense")
    for late in (act(client, pharmacist, encounter, current, "call_patient", command_id="late"),
                 hand_over(client, v, current, command_id="late-2")):
        assert (late.status_code, late.json()["code"]) == (409, "already_dispensed")


def test_hand_over_needs_every_check_and_a_named_relative(client):
    v = signed_visit(client)
    pharmacist, encounter = v["pharmacist"], v["encounter"]
    dispense = work(client, pharmacist, encounter, "dispense")
    assert act(client, pharmacist, encounter, dispense, "call_patient").status_code == 201
    short = hand_over(client, v, dispense, checklist=CHECKLIST[:-1])
    assert (short.status_code, short.json()["code"]) == (422, "checklist_incomplete")
    nameless = hand_over(client, v, dispense, received_by="relative", receiver_name="  ")
    assert (nameless.status_code, nameless.json()["code"]) == (422, "receiver_name_required")
    unknown = hand_over(client, v, dispense, checklist=[*CHECKLIST, "made_up"])
    assert unknown.status_code == 422
    repeated = hand_over(client, v, dispense, checklist=[*CHECKLIST, CHECKLIST[0]])
    assert (repeated.status_code, repeated.json()["code"]) == (422, "checklist_incomplete")
    alone = hand_over(client, v, dispense, receiver_name="Ignored")
    assert alone.status_code == 201 and alone.json()["receiver_name"] is None


def test_only_a_pharmacist_dispenses(client):
    v = signed_visit(client)
    dispense = work(client, v["pharmacist"], v["encounter"], "dispense")
    for name in ("nurse", "doctor"):
        for kind, fields in (("call_patient", {}), ("hand_over", {"checklist": CHECKLIST, "received_by": "patient"})):
            denied = act(client, v[name], v["encounter"], dispense, kind, **fields)
            assert (denied.status_code, denied.json()["code"]) == (403, "forbidden")
    assert [o["kind"] for o in visit_workflow(client, v["doctor"], v["encounter"])["available_commands"]
            if o["kind"] in ("call_patient", "hand_over")] == []
    assert not [i for i in client.get("/work-items", headers=v["doctor"]).json() if i["kind"] == "dispense"]


def test_dispense_is_refused_before_the_review_is_signed(client):
    nurse, doctor, pharmacist = (login(client, name) for name in ("nurse-demo", "doctor-demo", "pharmacist-demo"))
    patient_id, encounter_id = new_visit(client, nurse)
    runtime = make_runtime(client, runner=default_registry(FakeModel()))
    handoff(client, runtime, nurse, patient_id, encounter_id)
    assert prescribe(client, doctor, patient_id, encounter_id, "unsigned-order").status_code == 201
    client.portal.call(runtime.drain)
    review = work(client, pharmacist, encounter_id, "pharmacy_review")
    for kind, fields in (("call_patient", {}), ("hand_over", {"checklist": CHECKLIST, "received_by": "patient"})):
        refused = act(client, pharmacist, encounter_id, review, kind, **fields)
        assert (refused.status_code, refused.json()["code"]) == (409, "invalid_transition")
    assert not [o for o in visit_workflow(client, pharmacist, encounter_id)["available_commands"]
                if o["kind"] in ("call_patient", "hand_over")]


def test_dispense_is_refused_when_the_prescription_changed_or_new_evidence_needs_review(client, monkeypatch):
    v = signed_visit(client)
    pharmacist, encounter = v["pharmacist"], v["encounter"]
    dispense = work(client, pharmacist, encounter, "dispense")
    # New evidence after signing starts a newer screening. That review comes before dispensing.
    allergy = base(v["patient"], "late-allergy", "AllergyHistory", encounter_id=encounter,
                   status="present", allergens=["synthetic allergen"])
    post(client, v["nurse"], allergy)
    blocked = work(client, pharmacist, encounter, "dispense")
    assert (blocked["status"], blocked["blocked_reason"]) == ("blocked", "newer_review_pending")
    refused = act(client, pharmacist, encounter, blocked, "call_patient")
    assert (refused.status_code, refused.json()["code"]) == (409, "newer_review_pending")
    # Signing the newer review moves the dispense to it, and the old record stays in history.
    client.portal.call(v["runtime"].drain)
    [checkpoint] = waiting(client, pharmacist, v["patient"])
    review = work(client, pharmacist, encounter, "pharmacy_review")
    resigned = act(client, pharmacist, encounter, review, "record_pharmacy_review", command_id="resign",
                   decision=confirm_all(checkpoint))
    assert resigned.status_code == 201, resigned.text
    current = work(client, pharmacist, encounter, "dispense")
    assert current["status"] == "open" and current["graph_id"] == resigned.json()["graph_id"] != dispense["graph_id"]
    assert act(client, pharmacist, encounter, dispense, "call_patient", command_id="old").status_code == 409
    assert act(client, pharmacist, encounter, current, "call_patient").json()["snapshot_hash"] == (
        resigned.json()["snapshot_hash"])

    # A newer prescription revision is refused: the visit then has an active order the review did not cover.
    real = workflow_state.active_orders

    async def with_newer_order(session, encounter):
        return {**await real(session, encounter), "newer-order": None}

    monkeypatch.setattr(workflow_state, "active_orders", with_newer_order)
    refused = act(client, pharmacist, encounter, current, "call_patient", command_id="after-change")
    assert refused.status_code == 409
    monkeypatch.undo()
    assert [a["kind"] for a in visit_workflow(client, pharmacist, encounter)["actions"]].count("patient_called") == 1


def test_a_call_for_an_older_signed_review_does_not_allow_handover_after_a_re_sign(client):
    v = signed_visit(client)
    pharmacist, encounter = v["pharmacist"], v["encounter"]
    old = work(client, pharmacist, encounter, "dispense")
    assert act(client, pharmacist, encounter, old, "call_patient", command_id="call-old").status_code == 201
    # New evidence starts a newer review, and the pharmacist signs it again.
    post(client, v["nurse"], base(v["patient"], "resign-allergy", "AllergyHistory", encounter_id=encounter,
                                  status="present", allergens=["synthetic allergen"]))
    client.portal.call(v["runtime"].drain)
    [checkpoint] = waiting(client, pharmacist, v["patient"])
    review = work(client, pharmacist, encounter, "pharmacy_review")
    resigned = act(client, pharmacist, encounter, review, "record_pharmacy_review", command_id="re-sign",
                   decision=confirm_all(checkpoint))
    assert resigned.status_code == 201, resigned.text
    assert resigned.json()["action_id"] != v["signed"]["action_id"]
    current = work(client, pharmacist, encounter, "dispense")
    assert current["status"] == "open"
    commands = {o["kind"] for o in visit_workflow(client, pharmacist, encounter)["available_commands"]}
    assert commands == {"call_patient"}
    refused = hand_over(client, v, current)
    assert (refused.status_code, refused.json()["code"]) == (409, "patient_not_called")
    assert act(client, pharmacist, encounter, current, "call_patient", command_id="call-new").status_code == 201
    assert hand_over(client, v, current).status_code == 201


def test_new_allergy_after_a_newer_visit_blocks_the_old_visits_dispense(client):
    v = signed_visit(client)
    pharmacist, encounter = v["pharmacist"], v["encounter"]
    dispense = work(client, pharmacist, encounter, "dispense")
    assert act(client, pharmacist, encounter, dispense, "call_patient").status_code == 201
    # A new visit makes the old one no longer the patient's current encounter.
    newer = start_visit(client, v["nurse"], v["patient"], command_id="next", prior=encounter)["encounter_id"]
    assert newer != encounter
    post(client, v["nurse"], base(v["patient"], "later-allergy", "AllergyHistory", encounter_id=newer,
                                  status="present", allergens=["synthetic allergen"]))
    blocked = work(client, pharmacist, encounter, "dispense")
    assert (blocked["status"], blocked["blocked_reason"]) == ("blocked", "newer_review_pending")
    refused = hand_over(client, v, blocked)
    assert (refused.status_code, refused.json()["code"]) == (409, "newer_review_pending")
