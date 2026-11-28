"""Login tokens, service accounts, the admin CLI and the permission table (S1-R61). Needs Postgres."""

import io
import re
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from fastapi import Depends
from medx_contracts.examples import PATIENT

from medx_backend import admin
from medx_backend.deps import require_scope
from medx_backend.permissions import RULES, Action, Scope
from medx_backend.security import JWT_AUDIENCE, JWT_ISSUER

from .conftest import PASSWORD, login
from .test_api import CP, vitals
from .test_routes_need_auth import ROUTES

ITEMS = f"/patients/{PATIENT}/items"


def voice_text(item_id: str = "it-voice-2", **extra) -> dict:
    return {
        "data_type": "ClinicalText",
        "item_id": item_id,
        "patient_id": PATIENT,
        "available_at": "2020-01-01T00:00:00+07:00",  # live entry: the server replaces this
        "source": {"kind": "voice_agent"},
        "kind": "intake_conversation",
        "text": "Synthetic intake: cough for three days.",
        **extra,
    }


def cli(capsys, settings, *argv: str, stdin: str | None = None, monkeypatch=None) -> tuple[int, str, str]:
    if stdin is not None:
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    code = admin.main(list(argv), settings=settings)
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.fixture
def voice(client, settings, capsys) -> dict[str, str]:
    """A Voice Agent service account made with the CLI. Returns its auth header."""
    code, out, err = cli(capsys, settings, "create-service", "--name", "voice-test", "--kind", "voice_agent")
    assert code == 0, err
    token = out.strip()
    assert re.fullmatch(r"mxs_[A-Za-z0-9_-]{40,}", token) and out.count("\n") == 1
    assert token not in err
    return {"Authorization": f"Bearer {token}"}


def staff_token(settings, **claims) -> dict[str, str]:
    now = datetime.now(UTC)
    base = {"iss": JWT_ISSUER, "aud": JWT_AUDIENCE, "sub": "nurse-demo", "role": "nurse", "iat": now,
            "exp": now + timedelta(minutes=5)}
    # A timedelta claim is an offset from now, so parametrized times are fixed when the test runs, not at collection.
    body = {k: now + v if isinstance(v, timedelta) else v for k, v in (base | claims).items() if v is not None}
    return {"Authorization": f"Bearer {jwt.encode(body, settings.jwt_secret, algorithm='HS256')}"}


# ---------------------------------------------------------------- JWT claims


def test_login_token_carries_issuer_and_audience(client, settings):
    token = login(client, "nurse-demo")["Authorization"].removeprefix("Bearer ")
    claims = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"], audience=JWT_AUDIENCE)
    assert claims["iss"] == JWT_ISSUER and claims["sub"] == "nurse-demo" and claims["role"] == "nurse"
    assert {"iat", "exp"} <= set(claims)


@pytest.mark.parametrize(
    ("claims", "ok"),
    [
        ({}, True),
        ({"iss": "someone-else"}, False),
        ({"aud": "medx-voice"}, False),
        ({"iss": None}, False),
        ({"aud": None}, False),
        ({"role": None}, False),
        ({"exp": timedelta(seconds=-10)}, True),  # within the 30 s leeway
        ({"exp": timedelta(seconds=-90)}, False),
    ],
)
def test_token_claims_are_checked(client, settings, claims, ok):
    r = client.get("/me", headers=staff_token(settings, **claims))
    assert r.status_code == (200 if ok else 401), r.text


def test_token_signed_with_another_secret_is_refused(client, settings):
    now = datetime.now(UTC)
    claims = {"iss": JWT_ISSUER, "aud": JWT_AUDIENCE, "sub": "admin-demo", "role": "admin", "iat": now,
              "exp": now + timedelta(minutes=5)}
    forged = jwt.encode(claims, "x" * 40, algorithm="HS256")
    assert client.get("/me", headers={"Authorization": f"Bearer {forged}"}).status_code == 401


# ---------------------------------------------------------------- service accounts


def test_voice_items_only_come_through_a_session(client, voice, db_rows):
    """A voice_agent ClinicalText is saved only by its session's finalize (tests/test_voice.py)."""
    r = client.post(ITEMS, json=voice_text(), headers=voice)
    assert r.status_code == 422 and r.json()["code"] == "use_voice_finalize"
    assert db_rows("SELECT 1 FROM data_items WHERE item_id = 'it-voice-2'") == []


def test_voice_service_is_limited_to_voice_clinical_text(client, voice):
    staff_entry = client.post(ITEMS, json=vitals(), headers=voice)
    assert staff_entry.status_code == 403
    voice_vitals = vitals("it-vv", source={"kind": "voice_agent"})
    assert client.post(ITEMS, json=voice_vitals, headers=voice).status_code == 403
    imported = voice_text("it-imp", source={"kind": "synthetic"})
    assert client.post(ITEMS, json=imported, headers=voice).status_code == 403


def test_service_token_never_passes_as_staff(client, voice):
    assert client.get("/me", headers=voice).json()["code"] == "staff_only"
    r = client.post(f"/checkpoints/{CP}/decision", json={"reviews": [{"output_id": "o", "decision": "confirm"}]},
                    headers=voice)
    assert r.status_code == 403 and r.json()["code"] == "staff_only"


# Every route but posting items, which is open to services and checked by the item tests above, and
# the Voice Agent's own route (tests/test_voice.py).
SERVICE_ROUTES = {("POST", "/patients/{patient_id}/items"), ("GET", "/internal/voice/sessions/{session_id}")} | {
    ("POST", f"/internal/voice/sessions/{{session_id}}/{step}") for step in ("claim", "status", "fail", "finalize")
}
STAFF_ROUTES = [r for r in ROUTES if r not in SERVICE_ROUTES]


@pytest.mark.parametrize(("method", "path"), STAFF_ROUTES, ids=[f"{m} {p}" for m, p in STAFF_ROUTES])
def test_service_token_is_refused_on_staff_routes(client, voice, method, path):
    url = re.sub(r"\{[^}]+\}", "x", path)
    r = client.request(method, url, headers=voice)
    assert r.status_code == 403 and r.json()["code"] == "staff_only", r.text


def test_staff_cannot_post_voice_items(client):
    for user in ("nurse-demo", "admin-demo"):
        r = client.post(ITEMS, json=voice_text(), headers=login(client, user))
        assert r.status_code == 403 and r.json()["code"] == "forbidden"


def test_require_scope(client, voice, settings, capsys):
    async def probe(service=Depends(require_scope(Scope.ITEMS_VOICE))):
        return {"service_id": service.service_id}

    client.app.add_api_route("/_probe", probe)
    assert client.get("/_probe", headers=voice).status_code == 200
    assert client.get("/_probe").status_code == 401
    r = client.get("/_probe", headers=login(client, "admin-demo"))
    assert r.status_code == 403 and r.json()["code"] == "service_only"

    code, out, _ = cli(capsys, settings, "create-service", "--name", "graph-test", "--kind", "case_graph")
    assert code == 0
    r = client.get("/_probe", headers={"Authorization": f"Bearer {out.strip()}"})
    assert r.status_code == 403 and r.json()["code"] == "forbidden"


def test_deactivated_or_unknown_service_is_locked_out(client, voice, settings, capsys):
    url = "/internal/voice/sessions/vs-nope"
    assert client.get(url, headers=voice).status_code == 404
    assert cli(capsys, settings, "deactivate-service", "--name", "voice-test")[0] == 0
    r = client.get(url, headers=voice)
    assert r.status_code == 401 and r.json()["code"] == "unauthorized"
    fake = {"Authorization": "Bearer mxs_" + "a" * 43}
    assert client.get(url, headers=fake).status_code == 401


# ---------------------------------------------------------------- the admin CLI


def test_cli_service_rules(client, settings, capsys):
    code, _, err = cli(capsys, settings, "create-service", "--name", "v", "--kind", "voice_agent",
                       "--scope", "graphs:write")
    assert code == 1 and "can't have scope graphs:write" in err
    assert cli(capsys, settings, "create-service", "--name", "v", "--kind", "voice_agent")[0] == 0
    code, out, err = cli(capsys, settings, "create-service", "--name", "v", "--kind", "voice_agent")
    assert code == 1 and "already exists" in err and out == ""


def test_cli_users(client, settings, capsys, monkeypatch, db_rows):
    args = ("create-user", "--username", "nurse-b", "--name", "Nurse B", "--role", "nurse", "--password-stdin")
    code, _, err = cli(capsys, settings, *args, stdin="short\n", monkeypatch=monkeypatch)
    assert code == 1 and "at least" in err
    assert cli(capsys, settings, *args, stdin="a-long-password\n", monkeypatch=monkeypatch)[0] == 0
    ok = client.post("/auth/login", json={"username": "nurse-b", "password": "a-long-password"})
    assert ok.status_code == 200 and ok.json()["user"]["role"] == "nurse"

    code = cli(capsys, settings, "set-password", "--username", "nurse-b", "--password-stdin",
               stdin="another-password\n", monkeypatch=monkeypatch)[0]
    assert code == 0
    assert client.post("/auth/login", json={"username": "nurse-b", "password": "a-long-password"}).status_code == 401
    assert client.post("/auth/login", json={"username": "nurse-b", "password": "another-password"}).status_code == 200

    assert cli(capsys, settings, "deactivate-user", "--username", "nurse-b")[0] == 0
    assert client.post("/auth/login", json={"username": "nurse-b", "password": "another-password"}).status_code == 401
    assert cli(capsys, settings, "deactivate-user", "--username", "nobody")[0] == 1

    actions = [r["action"] for r in db_rows("SELECT action FROM audit_log WHERE detail->>'via' = 'admin_cli' ORDER BY id")]
    assert actions[-3:] == ["user_created", "password_set", "user_deactivated"]


def test_cli_list_prints_no_secrets(client, voice, settings, capsys):
    code, out, _ = cli(capsys, settings, "list")
    assert code == 0
    assert "nurse-demo" in out and "voice-test" in out and "items:voice" in out
    assert "mxs_" not in out and "scrypt" not in out and PASSWORD not in out
    assert not re.search(r"[0-9a-f]{64}", out)


# ---------------------------------------------------------------- rules that changed


def test_admin_cannot_decide_or_enter_orders(client):
    admin_h = login(client, "admin-demo")
    one_review = {"reviews": [{"output_id": "o-t1-alerts", "decision": "confirm"}]}
    r = client.post(f"/checkpoints/{CP}/decision", json=one_review, headers=admin_h)
    assert r.status_code == 403 and r.json()["code"] == "forbidden"
    orders = {
        "data_type": "MedicationList", "item_id": "it-orders-admin", "patient_id": PATIENT,
        "available_at": "2026-11-12T09:00:00+07:00", "source": {"kind": "staff_entry"},
        "data_policy": "external_allowed", "list_kind": "new_order", "entries": [{"name": "Paracetamol"}],
    }
    assert client.post(ITEMS, json=orders, headers=admin_h).status_code == 403


def test_every_action_has_a_rule():
    assert set(RULES) == set(Action)
    assert all(rule.roles or rule.scope for rule in RULES.values())


# Codex review, 17 Nov 2026: names must be exact, and database errors must not print SQL parameters.


@pytest.mark.parametrize("username", ["nurse-demo ", " x", "", "Nurse", "a" * 65, "nurse demo"])
def test_cli_refuses_names_that_could_change(client, settings, capsys, monkeypatch, username):
    args = ("create-user", "--username", username, "--name", "X", "--role", "nurse", "--password-stdin")
    code, _, err = cli(capsys, settings, *args, stdin="long-enough-password\n", monkeypatch=monkeypatch)
    assert code == 1 and "username must be" in err


def test_cli_database_error_hides_parameters(client, settings, capsys, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    async def boom(session, args):
        raise IntegrityError("INSERT INTO users ...", {"password_hash": "scrypt$secret"}, Exception("dup"))

    monkeypatch.setattr(admin, "create_user", boom)
    args = ("create-user", "--username", "nurse-c", "--name", "X", "--role", "nurse")
    parsed = admin.parser().parse_args(args)
    monkeypatch.setattr(admin, "parser", lambda: type("P", (), {"parse_args": lambda self, a: parsed})())
    parsed.run = boom
    code, out, err = cli(capsys, settings, *args)
    assert code == 1 and "database error" in err and "scrypt" not in err + out


@pytest.mark.parametrize("user", ["nurse-demo", "doctor-demo", "pharmacist-demo", "admin-demo"])
def test_staff_directory_names_every_account(client, user):
    r = client.get("/staff", headers=login(client, user))
    assert r.status_code == 200, r.text
    staff = {row["user_id"]: row for row in r.json()}
    assert staff["nurse-demo"] == {"user_id": "nurse-demo", "display_name": "Demo Nurse", "role": "nurse"}
    assert {"doctor-demo", "pharmacist-demo", "admin-demo"} <= set(staff)
    assert all(set(row) == {"user_id", "display_name", "role"} for row in staff.values())
