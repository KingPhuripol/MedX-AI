"""API tests against the seeded test database (see conftest.py). Skipped without Postgres."""

import hashlib
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from medx_contracts.examples import PATIENT, T0

from .conftest import login

NOW_SLACK = timedelta(minutes=2)


def vitals(item_id: str = "it-v2", **extra) -> dict:
    return {
        "data_type": "Vitals",
        "item_id": item_id,
        "patient_id": PATIENT,
        "available_at": "2020-01-01T00:00:00+07:00",  # live entry: the server replaces this
        "source": {"kind": "staff_entry"},
        "data_policy": "external_allowed",
        "heart_rate": 90,
        **extra,
    }


def recent(ts: str) -> bool:
    return abs(datetime.fromisoformat(ts) - datetime.now(UTC)) < NOW_SLACK


# ---------------------------------------------------------------- auth


def test_login_and_me(client):
    nurse = login(client, "nurse-demo")
    r = client.get("/me", headers=nurse)
    assert r.json() == {"user_id": "nurse-demo", "display_name": "Demo Nurse", "role": "nurse"}


@pytest.mark.parametrize(
    ("headers", "code"),
    [({}, "unauthorized"), ({"Authorization": "Bearer not-a-token"}, "unauthorized")],
)
def test_me_needs_a_valid_token(client, headers, code):
    r = client.get("/me", headers=headers)
    assert r.status_code == 401
    assert r.json()["code"] == code
    assert r.headers["www-authenticate"] == "Bearer"


def test_wrong_password_is_a_problem(client):
    r = client.post("/auth/login", json={"username": "nurse-demo", "password": "nope"})
    assert r.status_code == 401
    assert r.json() == {"detail": "wrong username or password", "code": "bad_credentials"}
    r = client.post("/auth/login", json={"username": "nobody", "password": "nope"})
    assert r.status_code == 401


def test_validation_errors_use_the_problem_shape(client):
    r = client.post("/auth/login", json={"username": "nurse-demo"})
    assert r.status_code == 422
    body = r.json()
    assert body["code"] == "validation_error"
    assert isinstance(body["detail"], str) and "password" in body["detail"]


def test_deactivated_user_is_locked_out(client, raw_db):
    nurse = login(client, "nurse-demo")
    raw_db("UPDATE users SET active = false WHERE user_id = 'nurse-demo'")
    assert client.get("/me", headers=nurse).status_code == 401


# ---------------------------------------------------------------- patients and items


def test_create_and_get_patient(client):
    nurse = login(client, "nurse-demo")
    r = client.post("/patients", json={"display_name": "Synthetic A", "age_years": 40}, headers=nurse)
    assert r.status_code == 201
    p = r.json()
    assert p["patient_id"].startswith("p-") and p["synthetic"] is True
    assert client.get(f"/patients/{p['patient_id']}", headers=nurse).json() == p

    pharmacist = login(client, "pharmacist-demo")
    assert client.post("/patients", json={"display_name": "X"}, headers=pharmacist).status_code == 403
    assert client.get("/patients/p-missing", headers=nurse).status_code == 404


def test_bad_names_and_texts_are_422_not_500(client):
    nurse = login(client, "nurse-demo")
    for name in ("", "   ", "n" * 201):
        assert client.post("/patients", json={"display_name": name}, headers=nurse).status_code == 422
    assert client.post("/patients", json={"display_name": "n" * 200}, headers=nurse).status_code == 201
    item = {"data_type": "ClinicalText", "item_id": "it-bad-text", "patient_id": PATIENT, "kind": "clinical_note",
            "source": {"kind": "staff_entry"}, "data_policy": "local_only", "available_at": T0.isoformat()}
    for text in ("", " \n ", "a\u0000b", "x" * 20001):
        assert client.post(f"/patients/{PATIENT}/items", json=item | {"text": text}, headers=nurse).status_code == 422


def test_timeline_respects_until(client):
    nurse = login(client, "nurse-demo")
    until = (T0 + timedelta(minutes=5)).isoformat()
    r = client.get(f"/patients/{PATIENT}/timeline", params={"until": until}, headers=nurse)
    assert [i["item_id"] for i in r.json()] == ["it-home-meds", "it-vitals"]
    everything = client.get(f"/patients/{PATIENT}/timeline", headers=nurse).json()
    assert len(everything) == 6
    times = [i["available_at"] for i in everything]
    assert times == sorted(times, key=datetime.fromisoformat)
    naive = client.get(f"/patients/{PATIENT}/timeline", params={"until": "2026-11-12T09:00:00"}, headers=nurse)
    assert naive.status_code == 422


def test_live_item_gets_server_time_and_reposts_are_idempotent(client):
    nurse = login(client, "nurse-demo")
    r = client.post(f"/patients/{PATIENT}/items", json=vitals(), headers=nurse)
    assert r.status_code == 201
    assert r.json()["item_id"] == "it-v2" and r.json()["graph_id"].startswith("g-")  # vitals start T1
    saved = next(i for i in client.get(f"/patients/{PATIENT}/timeline", headers=nurse).json() if i["item_id"] == "it-v2")
    assert recent(saved["available_at"])

    again = client.post(f"/patients/{PATIENT}/items", json=vitals(), headers=nurse)
    assert again.status_code == 201 and again.json() == r.json()
    changed = client.post(f"/patients/{PATIENT}/items", json=vitals(heart_rate=120), headers=nurse)
    assert changed.status_code == 409 and changed.json()["code"] == "id_conflict"


def test_item_rules(client):
    nurse, doctor, admin = (login(client, u) for u in ("nurse-demo", "doctor-demo", "admin-demo"))
    url = f"/patients/{PATIENT}/items"

    assert client.post(url, json=vitals(patient_id="p-other"), headers=nurse).json()["code"] == "wrong_patient"
    assert client.post("/patients/p-missing/items", json=vitals(patient_id="p-missing"), headers=nurse).status_code == 404

    synthetic = vitals("it-syn", source={"kind": "synthetic"}, available_at="2026-11-12T09:30:00+07:00")
    del synthetic["data_policy"]
    assert client.post(url, json=synthetic, headers=nurse).status_code == 403
    # Admin imports keep their own timestamps.
    assert client.post(url, json=synthetic, headers=admin).status_code == 201
    saved = next(i for i in client.get(f"/patients/{PATIENT}/timeline", headers=admin).json() if i["item_id"] == "it-syn")
    assert datetime.fromisoformat(saved["available_at"]) == datetime.fromisoformat("2026-11-12T09:30:00+07:00")

    checkpoint_source = vitals("it-hc", source={"kind": "human_checkpoint"})
    assert client.post(url, json=checkpoint_source, headers=admin).json()["code"] == "bad_source"

    confirmed = {"data_type": "ConfirmedResult", "item_id": "cr-x", "patient_id": PATIENT}
    assert client.post(url, json=confirmed, headers=admin).status_code == 422

    orders = {
        "data_type": "MedicationList", "item_id": "it-orders-2", "patient_id": PATIENT,
        "available_at": "2026-11-12T09:00:00+07:00", "source": {"kind": "staff_entry"},
        "data_policy": "external_allowed", "list_kind": "new_order", "ordered_by": "someone-else",
        "entries": [{"name": "Paracetamol"}],
    }
    assert client.post(url, json=orders, headers=nurse).status_code == 403
    assert client.post(url, json=orders, headers=doctor).status_code == 201
    saved = next(i for i in client.get(f"/patients/{PATIENT}/timeline", headers=doctor).json() if i["item_id"] == "it-orders-2")
    assert saved["ordered_by"] == "doctor-demo"  # the server records who ordered, not the client


# ---------------------------------------------------------------- files


def cxr(file_ref: dict, item_id: str = "it-cxr-2") -> dict:
    return {
        "data_type": "CXRImage", "item_id": item_id, "patient_id": PATIENT,
        "available_at": "2026-11-12T09:00:00+07:00", "source": {"kind": "staff_entry"},
        "data_policy": "external_allowed", "file": file_ref, "format": "png",
    }


def test_upload_then_reference_the_file(client, s3):
    nurse = login(client, "nurse-demo")
    data = b"\x89PNG fake image bytes"
    r = client.post(f"/patients/{PATIENT}/files", files={"file": ("x.png", data, "image/png")}, headers=nurse)
    assert r.status_code == 201
    ref = r.json()
    assert ref["sha256"] == hashlib.sha256(data).hexdigest()
    assert ref["size_bytes"] == len(data) and ref["content_type"] == "image/png"
    assert ref["uri"] == f"s3://medx-test-files/patients/{PATIENT}/{ref['sha256']}"
    key = ref["uri"].removeprefix("s3://medx-test-files/")
    assert s3.get_object(Bucket="medx-test-files", Key=key)["Body"].read() == data

    again = client.post(f"/patients/{PATIENT}/files", files={"file": ("y.png", data, "image/png")}, headers=nurse)
    assert again.json() == ref

    fake = dict(ref, sha256="1" * 64)
    assert client.post(f"/patients/{PATIENT}/items", json=cxr(fake), headers=nurse).json()["code"] == "unknown_file"
    assert client.post(f"/patients/{PATIENT}/items", json=cxr(ref), headers=nurse).status_code == 201


def test_a_local_only_file_cant_be_reposted_as_external_allowed(client, s3):
    nurse = login(client, "nurse-demo")
    ref = client.post(f"/patients/{PATIENT}/files", files={"file": ("p.png", b"\x89PNG local", "image/png")},
                      headers=nurse).json()
    local = dict(cxr(ref, "it-cxr-local"), data_policy="local_only")
    assert client.post(f"/patients/{PATIENT}/items", json=local, headers=nurse).status_code == 201
    r = client.post(f"/patients/{PATIENT}/items", json=cxr(ref, "it-cxr-out"), headers=nurse)
    assert r.status_code == 422 and r.json()["code"] == "file_policy_downgrade"
    again = dict(local, item_id="it-cxr-local-2")
    assert client.post(f"/patients/{PATIENT}/items", json=again, headers=nurse).status_code == 201


def test_upload_size_limit(client, s3):
    nurse = login(client, "nurse-demo")
    big = b"0" * (1024 * 1024 + 1)  # the test settings allow 1 MB
    r = client.post(f"/patients/{PATIENT}/files", files={"file": ("big.bin", big)}, headers=nurse)
    assert r.status_code == 413 and r.json()["code"] == "too_large"


# ---------------------------------------------------------------- checkpoints

CP = "g-demo-t1:nurse_check"


def shown(client, headers) -> dict[str, dict]:
    [cp] = client.get("/checkpoints", headers=headers).json()
    assert cp["checkpoint_id"] == CP
    return {o["output_id"]: o for o in cp["outputs"]}


def nurse_reviews(outputs: dict[str, dict]) -> list[dict]:
    edited = dict(outputs["o-t1-dept"], output_id="o-t1-dept-edit", department="emergency")
    return [
        {"output_id": "o-t1-alerts", "decision": "confirm"},
        {"output_id": "o-t1-summary", "decision": "confirm"},
        {"output_id": "o-t1-dept", "decision": "edit", "edited_output": edited},
    ]


def test_waiting_checkpoint_shows_results_and_alerts(client):
    nurse = login(client, "nurse-demo")
    [cp] = client.get("/checkpoints", headers=nurse).json()
    assert cp["reviewer_role"] == "nurse" and cp["status"] == "waiting" and cp["patient_id"] == PATIENT
    assert sorted(o["output_id"] for o in cp["outputs"]) == ["o-t1-alerts", "o-t1-dept", "o-t1-summary"]
    assert [a["rule_id"] for a in cp["alerts"]] == ["vitals.spo2_lt_92"]
    assert client.get("/checkpoints", params={"status": "decided"}, headers=nurse).json() == []
    assert client.get("/checkpoints", params={"patient_id": "p-other"}, headers=nurse).json() == []


def test_decision_is_checked(client, raw_db):
    nurse, doctor = login(client, "nurse-demo"), login(client, "doctor-demo")
    outputs = shown(client, nurse)
    url = f"/checkpoints/{CP}/decision"
    good = nurse_reviews(outputs)

    assert client.post(url, json={"reviews": good}, headers=doctor).json()["code"] == "wrong_reviewer"
    r = client.post(url, json={"reviews": good[:2]}, headers=nurse)
    assert r.status_code == 422 and "o-t1-dept" in r.json()["detail"]
    extra = [*good, {"output_id": "o-t1-text", "decision": "confirm"}]
    assert client.post(url, json={"reviews": extra}, headers=nurse).json()["code"] == "reviews_mismatch"

    wrong_type = dict(outputs["o-t1-summary"], output_id="o-new", node_id="reasoning")
    bad_edit = [*good[:2], {"output_id": "o-t1-dept", "decision": "edit", "edited_output": wrong_type}]
    assert client.post(url, json={"reviews": bad_edit}, headers=nurse).json()["code"] == "bad_edit"
    free_text = dict(outputs["o-t1-dept"], output_id="o-free", department="Emergency")
    free_edit = [*good[:2], {"output_id": "o-t1-dept", "decision": "edit", "edited_output": free_text}]
    r = client.post(url, json={"reviews": free_edit}, headers=nurse)
    assert r.status_code == 422 and r.json()["code"] == "bad_edit" and "referral department" in r.json()["detail"]

    raw_db("INSERT INTO outputs (output_id, graph_id, node_id, output_type, data_policy, produced_at, origin, payload,"
           " created_at) SELECT 'edit-taken', graph_id, node_id, output_type, data_policy, produced_at, 'staff_edit',"
           " payload, created_at FROM outputs WHERE output_id = 'o-t1-dept'")
    reused = dict(outputs["o-t1-dept"], output_id="taken")  # stored as edit-taken, which exists
    reuse = [*good[:2], {"output_id": "o-t1-dept", "decision": "edit", "edited_output": reused}]
    assert client.post(url, json={"reviews": reuse}, headers=nurse).status_code == 409
    too_long = dict(outputs["o-t1-dept"], output_id="x" * 124)
    long_edit = [*good[:2], {"output_id": "o-t1-dept", "decision": "edit", "edited_output": too_long}]
    assert client.post(url, json={"reviews": long_edit}, headers=nurse).json()["code"] == "bad_edit"

    assert client.post("/checkpoints/g-demo-t1:reasoning/decision", json={"reviews": good}, headers=nurse).status_code == 404
    assert client.post("/checkpoints/nonsense/decision", json={"reviews": good}, headers=nurse).status_code == 404


def test_nurse_decision_is_saved_as_patient_data(client):
    nurse, doctor = login(client, "nurse-demo"), login(client, "doctor-demo")
    url = f"/checkpoints/{CP}/decision"
    body = {"reviews": nurse_reviews(shown(client, nurse)), "comment": "SpO2 91%: send to ER"}

    r = client.post(url, json=body, headers=nurse)
    assert r.status_code == 201, r.text
    cr = r.json()
    assert cr["data_type"] == "ConfirmedResult" and cr["item_id"].startswith("cr-")
    assert (cr["actor_id"], cr["actor_role"]) == ("nurse-demo", "nurse")
    assert cr["source"]["kind"] == "human_checkpoint" and cr["data_policy"] == "external_allowed"
    assert recent(cr["available_at"])
    decisions = {rv["output_id"]: (rv["decision"], (rv["final_output"] or {}).get("output_id")) for rv in cr["reviews"]}
    assert decisions == {
        "o-t1-alerts": ("confirm", "o-t1-alerts"),
        "o-t1-summary": ("confirm", "o-t1-summary"),
        "o-t1-dept": ("edit", "edit-o-t1-dept-edit"),  # edits live in their own id namespace
    }
    edit = next(rv["final_output"] for rv in cr["reviews"] if rv["decision"] == "edit")
    assert edit["department"] == "emergency" and recent(edit["produced_at"])

    # The first decision wins.
    assert client.post(url, json=body, headers=nurse).json()["code"] == "already_decided"

    assert client.get(f"/patients/{PATIENT}/confirmations", headers=doctor).json() == [cr]
    assert cr["item_id"] in [i["item_id"] for i in client.get(f"/patients/{PATIENT}/timeline", headers=doctor).json()]
    [decided] = client.get("/checkpoints", params={"status": "decided"}, headers=doctor).json()
    assert decided["checkpoint_id"] == CP
    assert client.get("/checkpoints", headers=doctor).json() == []

    graph = client.get("/graphs/g-demo-t1", headers=doctor).json()
    assert graph["status"] == "completed"
    assert "edit-o-t1-dept-edit" not in [o["output_id"] for o in graph["outputs"]]
    assert {n["node_id"]: n["status"] for n in graph["node_runs"]}["nurse_check"] == "done"

    # The patient moves on to the doctor.
    assert client.get("/queue", headers=nurse).json() == []
    [entry] = client.get("/queue", headers=doctor).json()
    assert (entry["stage"], entry["waiting_for"], entry["pending_checkpoints"]) == ("t2_doctor", None, 0)


def test_queue_before_any_decision(client):
    nurse, admin, doctor = (login(client, u) for u in ("nurse-demo", "admin-demo", "doctor-demo"))
    [entry] = client.get("/queue", headers=nurse).json()
    assert (entry["stage"], entry["waiting_for"], entry["pending_checkpoints"]) == ("t1_nurse", "nurse", 1)
    assert entry["latest_graph_id"] == "g-demo-t1"
    assert client.get("/queue", headers=doctor).json() == []
    assert len(client.get("/queue", headers=admin).json()) == 1
    assert len(client.get("/queue", params={"role": "nurse"}, headers=doctor).json()) == 1


# ---------------------------------------------------------------- graphs and placeholders


def test_graph_detail_and_snapshot(client):
    nurse = login(client, "nurse-demo")
    [summary] = client.get(f"/patients/{PATIENT}/graphs", headers=nurse).json()
    assert (summary["graph_id"], summary["status"]) == ("g-demo-t1", "waiting_confirmation")
    detail = client.get("/graphs/g-demo-t1", headers=nurse).json()
    assert [n["node_id"] for n in detail["node_runs"]] == ["read_text", "read_vitals", "red_flag", "reasoning", "nurse_check"]
    assert len(detail["outputs"]) == 5
    snap = client.get("/graphs/g-demo-t1/snapshot", headers=nurse).json()
    assert sorted(i["item_id"] for i in snap["items"]) == ["it-home-meds", "it-intake", "it-vitals"]
    assert client.get("/graphs/g-missing", headers=nurse).status_code == 404


def test_regenerate_refuses_what_it_cannot_build(client):
    """The positive path is in test_runtime. The seeded demo graph follows Figure 3.2 (read_text -> red_flag),
    not the Compiler's template, so it can't be regenerated; 404 for a missing graph."""
    nurse = login(client, "nurse-demo")
    regen = {"remove_node_ids": ["read_vitals"]}
    r = client.post("/graphs/g-demo-t1/regenerate", json=regen, headers=nurse)
    assert r.status_code == 422 and r.json()["code"] == "regenerate_invalid"
    assert "supported template" in r.json()["detail"]
    assert client.post("/graphs/g-missing/regenerate", json=regen, headers=nurse).status_code == 404


# ---------------------------------------------------------------- storage rules


@pytest.mark.parametrize("sql", ["UPDATE data_items SET data_policy = 'x'", "DELETE FROM outputs"])
def test_records_are_append_only(client, raw_db, sql):
    with pytest.raises(asyncpg.RestrictViolationError, match="append-only"):
        raw_db(sql)


# ---------------------------------------------------------------- review fixes (Codex, 17 Nov 2026)


def test_two_edits_cannot_share_an_id(client):
    nurse = login(client, "nurse-demo")
    outputs = shown(client, nurse)
    reviews = [
        {"output_id": "o-t1-alerts", "decision": "confirm"},
        {"output_id": "o-t1-summary", "decision": "edit", "edited_output": dict(outputs["o-t1-summary"], output_id="o-same")},
        {"output_id": "o-t1-dept", "decision": "edit", "edited_output": dict(outputs["o-t1-dept"], output_id="o-same")},
    ]
    r = client.post(f"/checkpoints/{CP}/decision", json={"reviews": reviews}, headers=nurse)
    assert r.status_code == 422 and r.json()["code"] == "bad_edit"


def test_queue_when_t1_and_t2_both_wait(client, raw_db):
    """C4: a pending T1 review stays pending while T2 compiles. Each reviewer still sees the patient."""
    from medx_contracts.examples import demo_t2_graph

    graph, snapshot = demo_t2_graph()
    raw_db(
        "INSERT INTO graphs (graph_id, patient_id, encounter_id, version, reason, status, assessment_time,"
        " snapshot_hash, graph, snapshot, created_at)"
        " VALUES ($1, $2, $3, 1, 'new_data', 'waiting_confirmation', $4, $5, $6::jsonb, $7::jsonb, now())",
        graph.graph_id, graph.patient_id, graph.encounter_id, graph.assessment_time, graph.snapshot_hash,
        graph.model_dump_json(), snapshot.model_dump_json(),
    )
    raw_db(
        "INSERT INTO node_runs (graph_id, node_id, status, output_ids, gateway_call_ids)"
        " VALUES ($1, 'doctor_check', 'waiting_confirmation', '[]', '[]')",
        graph.graph_id,
    )
    nurse, doctor, admin = (login(client, u) for u in ("nurse-demo", "doctor-demo", "admin-demo"))
    [n] = client.get("/queue", headers=nurse).json()
    [d] = client.get("/queue", headers=doctor).json()
    [a] = client.get("/queue", headers=admin).json()
    assert (n["stage"], n["waiting_for"], n["pending_checkpoints"]) == ("t1_nurse", "nurse", 1)
    assert (d["stage"], d["waiting_for"], d["pending_checkpoints"]) == ("t2_doctor", "doctor", 1)
    assert (a["stage"], a["pending_checkpoints"]) == ("t1_nurse", 2)
    assert client.get("/queue", headers=login(client, "pharmacist-demo")).json() == []


def test_graph_definition_cannot_change(client, raw_db):
    raw_db("UPDATE graphs SET status = 'running' WHERE graph_id = 'g-demo-t1'")  # run state may change
    for sql in (
        "UPDATE graphs SET snapshot = '{}'::jsonb WHERE graph_id = 'g-demo-t1'",
        "UPDATE graphs SET assessment_time = now() WHERE graph_id = 'g-demo-t1'",
        "DELETE FROM graphs WHERE graph_id = 'g-demo-t1'",
    ):
        with pytest.raises(asyncpg.RestrictViolationError, match="append-only"):
            raw_db(sql)


def test_seeded_cxr_points_to_a_real_file(client, s3):
    nurse = login(client, "nurse-demo")
    item = next(i for i in client.get(f"/patients/{PATIENT}/timeline", headers=nurse).json() if i["item_id"] == "it-cxr")
    ref = item["file"]
    bucket, _, key = ref["uri"].removeprefix("s3://").partition("/")
    data = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    assert data.startswith(b"\x89PNG") and hashlib.sha256(data).hexdigest() == ref["sha256"]


def test_clinical_staff_records_allergy_snapshot(client):
    nurse, admin = (login(client, user) for user in ("nurse-demo", "admin-demo"))
    item = {
        "data_type": "AllergyHistory", "item_id": "it-allergy-history", "patient_id": PATIENT,
        "source": {"kind": "staff_entry"}, "data_policy": "local_only", "available_at": T0.isoformat(),
        "status": "present", "allergens": ["amoxicillin"],
    }
    url = f"/patients/{PATIENT}/items"
    assert client.post(url, json=item, headers=admin).status_code == 403
    response = client.post(url, json=item, headers=nurse)
    assert response.status_code == 201
    assert response.json()["graph_id"] is not None  # the demo encounter has new orders, so T3 refreshes
    saved = next(i for i in client.get(f"/patients/{PATIENT}/timeline", headers=nurse).json()
                 if i["item_id"] == item["item_id"])
    assert saved["allergens"] == ["amoxicillin"] and recent(saved["available_at"])


def test_allergy_reaction_and_severity_round_trip(client):
    nurse = login(client, "nurse-demo")
    item = {
        "data_type": "AllergyHistory", "item_id": "it-allergy-reaction", "patient_id": PATIENT,
        "source": {"kind": "staff_entry"}, "data_policy": "local_only", "available_at": T0.isoformat(),
        "status": "present", "allergens": ["amoxicillin", "ibuprofen"],
        "allergy_details": [{"allergen": "amoxicillin", "reaction": "anaphylaxis", "severity": "life_threatening"},
                            {"allergen": "ibuprofen", "reaction": "rash"}],
    }
    assert client.post(f"/patients/{PATIENT}/items", json=item, headers=nurse).status_code == 201
    saved = next(i for i in client.get(f"/patients/{PATIENT}/timeline", headers=nurse).json()
                 if i["item_id"] == item["item_id"])
    assert saved["allergy_details"] == [
        {"allergen": "amoxicillin", "reaction": "anaphylaxis", "severity": "life_threatening"},
        {"allergen": "ibuprofen", "reaction": "rash", "severity": None},
    ]
    stray = item | {"item_id": "it-allergy-stray", "allergy_details": [{"allergen": "aspirin", "reaction": "rash"}]}
    assert client.post(f"/patients/{PATIENT}/items", json=stray, headers=nurse).status_code == 422


def test_checkpoint_refuses_an_alerts_edit_and_a_non_referral_department_confirm():
    from datetime import UTC, datetime

    from medx_contracts import Alerts, DepartmentSuggestion
    from medx_contracts.api import ReviewRequest

    from medx_backend.checkpoints import _final_output
    from medx_backend.errors import ApiError

    base = {"graph_id": "g", "node_id": "n", "produced_at": "2026-11-28T00:00:00Z", "data_policy": "external_allowed"}
    now = datetime(2026, 11, 28, tzinfo=UTC)
    alerts = Alerts(output_id="o-a", **base, rule_set_version="synthetic-0.5")
    edit = ReviewRequest(output_id="o-a", decision="edit", edited_output={
        "output_id": "o-a2", "output_type": "Alerts", **base, "alerts": [], "rule_set_version": "synthetic-0.6"})
    with pytest.raises(ApiError) as refused:
        _final_output(alerts, edit, now, set())
    assert (refused.value.status, refused.value.code) == (422, "bad_edit")
    for decision in ("confirm", "reject"):
        _final_output(alerts, ReviewRequest(output_id="o-a", decision=decision), now, set())

    def suggestion(department):
        return DepartmentSuggestion(output_id="o-d", **base, department=department, rationale="r",
                                    cites=["it-1"])

    confirm = ReviewRequest(output_id="o-d", decision="confirm")
    with pytest.raises(ApiError) as refused:
        _final_output(suggestion("general_medicine"), confirm, now, set())
    assert (refused.value.status, refused.value.code) == (422, "bad_edit")
    assert _final_output(suggestion("cardiology"), confirm, now, set()).department == "cardiology"
