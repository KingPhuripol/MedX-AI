"""GET /internal/audit (S2-R45, audit part)."""

from datetime import UTC, datetime, timedelta

from medx_contracts.examples import PATIENT

from .conftest import login


def entries(client, headers, **params) -> dict:
    r = client.get("/internal/audit", params=params, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_only_admins_read_the_audit_log(client):
    assert client.get("/internal/audit").status_code == 401
    for user in ("nurse-demo", "doctor-demo", "pharmacist-demo"):
        r = client.get("/internal/audit", headers=login(client, user))
        assert r.status_code == 403 and r.json()["code"] == "forbidden"
    assert "/internal/audit" not in client.get("/openapi.json").json()["paths"]


def test_filters_and_newest_first(client):
    nurse = login(client, "nurse-demo")
    client.post("/auth/login", json={"username": "nurse-demo", "password": "wrong-password"})
    created = client.post("/patients", json={"display_name": "Synthetic B", "sex": "female"}, headers=nurse).json()
    admin = login(client, "admin-demo")

    everything = entries(client, admin)["entries"]
    ids = [e["id"] for e in everything]
    assert ids == sorted(ids, reverse=True)
    assert everything[0]["action"] == "login" and everything[0]["actor_id"] == "admin-demo"

    [made] = entries(client, admin, patient_id=created["patient_id"])["entries"]
    assert (made["action"], made["actor_id"]) == ("patient_created", "nurse-demo")
    assert {e["action"] for e in entries(client, admin, actor="nurse-demo")["entries"]} == {"login", "patient_created"}
    [failed] = entries(client, admin, action="login_failed")["entries"]
    assert failed["detail"] == {"username": "nurse-demo"} and failed["actor_id"] is None
    assert entries(client, admin, patient_id=PATIENT, action="patient_created")["entries"] == []

    at = datetime.fromisoformat(made["at"])
    assert made in entries(client, admin, since=at.isoformat(), until=(at + timedelta(seconds=1)).isoformat())["entries"]
    assert made not in entries(client, admin, until=at.isoformat())["entries"]
    assert entries(client, admin, since=(datetime.now(UTC) + timedelta(hours=1)).isoformat())["entries"] == []


def test_keyset_pages(client):
    for _ in range(3):
        login(client, "nurse-demo")
    admin = login(client, "admin-demo")
    everything = [e["id"] for e in entries(client, admin)["entries"]]
    assert len(everything) >= 4

    seen, before = [], None
    while True:
        page = entries(client, admin, limit=2, **({"before": before} if before else {}))
        seen += [e["id"] for e in page["entries"]]
        before = page["next_before"]
        if before is None:
            break
        assert len(page["entries"]) == 2
    assert seen == everything


def test_bad_parameters(client):
    admin = login(client, "admin-demo")
    for params in ({"limit": 0}, {"limit": 501}, {"before": 0}, {"since": "2026-01-01T00:00:00"}):
        r = client.get("/internal/audit", params=params, headers=admin)
        assert r.status_code == 422 and r.json()["code"] == "validation_error", params
    assert entries(client, admin, limit=500)["next_before"] is None
