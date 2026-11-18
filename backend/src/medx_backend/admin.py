"""Admin commands for staff users and service accounts (S1-R61). There are no HTTP endpoints for these.

    uv run python -m medx_backend.admin create-service --name voice-1 --kind voice_agent [--scope items:voice ...]
    uv run python -m medx_backend.admin deactivate-service --name voice-1
    uv run python -m medx_backend.admin create-user --username nurse-a --name "Nurse A" --role nurse
    uv run python -m medx_backend.admin set-password --username nurse-a
    uv run python -m medx_backend.admin deactivate-user --username nurse-a
    uv run python -m medx_backend.admin list
    uv run python -m medx_backend.admin allow-external-speech p-0123456789ab
    uv run python -m medx_backend.admin deny-external-speech p-0123456789ab

create-service prints the new token on stdout and nothing else, so `TOKEN=$(...)` works. The token
is shown only this once; the database keeps its sha256. No other command prints a secret.
Passwords are typed at a prompt, or read from the first line of stdin with --password-stdin,
never passed as an argument (arguments end up in shell history).
Every change is written to the audit log with actor_id empty and `via: admin_cli`.

allow-external-speech sets a patient's internal `external_speech_ok` flag, the only thing besides
MEDX_VOICE_EXTERNAL_SPEECH (dev or staging) that lets its voice sessions use external speech
services. Use it only for synthetic role-play patients, never for de-identified or real ones (the
contract's `synthetic` label is on every patient, so it can't tell them apart). It asks you to type
the patient id again to confirm (a line on stdin). deny-external-speech clears the flag; it doesn't
change sessions that already exist.
"""

import argparse
import asyncio
import getpass
import re
import sys
from uuid import uuid4

from medx_contracts import StaffRole
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from . import db, models, store
from .config import Settings, get_settings
from .permissions import KIND_SCOPES, Scope, ServiceKind
from .security import hash_password, new_service_token, service_token_hash

MIN_PASSWORD = 8


class CliError(Exception):
    pass


def _audit(session: AsyncSession, action: str, target_id: str, **detail) -> None:
    store.audit(session, actor_id=None, action=action, target_id=target_id, via="admin_cli", **detail)


def _read_password(args: argparse.Namespace) -> str:
    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        if not sys.stdin.isatty():
            raise CliError("no terminal for a password prompt; use --password-stdin")
        password = getpass.getpass("Password: ")
        if getpass.getpass("Again: ") != password:
            raise CliError("passwords don't match")
    if len(password) < MIN_PASSWORD:
        raise CliError(f"password must be at least {MIN_PASSWORD} characters")
    return password


# Names become ids in audit entries and confirmations (C5), so they must be exact: no spaces to strip,
# nothing the contract would normalise, and short enough for the 64-character columns.
_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def _check_name(what: str, value: str) -> str:
    if not _NAME.fullmatch(value):
        raise CliError(f"{what} must be 1-64 characters: lowercase letters, digits, '.', '_' or '-'")
    return value


async def _user(session: AsyncSession, username: str) -> models.User:
    user = await session.scalar(select(models.User).where(models.User.username == username))
    if user is None:
        raise CliError(f"no user {username!r}")
    return user


async def create_service(session: AsyncSession, args: argparse.Namespace) -> str:
    _check_name("service name", args.name)
    kind = ServiceKind(args.kind)
    scopes = sorted(set(args.scope or KIND_SCOPES[kind]))
    extra = set(scopes) - KIND_SCOPES[kind]
    if extra:
        raise CliError(f"a {kind} service can't have scope {', '.join(sorted(extra))}")
    if await session.scalar(select(models.ServiceAccount).where(models.ServiceAccount.name == args.name)):
        raise CliError(f"a service named {args.name!r} already exists")
    token = new_service_token()
    service = models.ServiceAccount(
        service_id=f"svc-{uuid4().hex[:12]}", name=args.name, kind=str(kind), scopes=scopes,
        key_hash=service_token_hash(token), active=True, created_at=store.now(),
    )
    session.add(service)
    _audit(session, "service_created", service.service_id, name=args.name, kind=str(kind), scopes=scopes)
    await session.commit()
    print(f"created service {service.service_id} ({args.name}, {kind}, scopes: {', '.join(scopes)})", file=sys.stderr)
    print("the token below is shown only once; store it as the service's secret", file=sys.stderr)
    return token


async def deactivate_service(session: AsyncSession, args: argparse.Namespace) -> str:
    service = await session.scalar(select(models.ServiceAccount).where(models.ServiceAccount.name == args.name))
    if service is None:
        raise CliError(f"no service {args.name!r}")
    service.active = False
    _audit(session, "service_deactivated", service.service_id)
    await session.commit()
    return f"deactivated service {service.service_id} ({service.name})"


async def create_user(session: AsyncSession, args: argparse.Namespace) -> str:
    _check_name("username", args.username)
    if not args.name.strip() or len(args.name) > 200:
        raise CliError("display name must be 1-200 characters")
    if await session.get(models.User, args.username) or await session.scalar(
        select(models.User).where(models.User.username == args.username)
    ):
        raise CliError(f"user {args.username!r} already exists")
    password = _read_password(args)
    user = models.User(
        user_id=args.username, username=args.username, display_name=args.name, role=str(StaffRole(args.role)),
        password_hash=hash_password(password), active=True, created_at=store.now(),
    )
    session.add(user)
    _audit(session, "user_created", user.user_id, role=user.role)
    await session.commit()
    return f"created user {user.user_id} ({user.role})"


async def set_password(session: AsyncSession, args: argparse.Namespace) -> str:
    user = await _user(session, args.username)
    user.password_hash = hash_password(_read_password(args))
    _audit(session, "password_set", user.user_id)
    await session.commit()
    return f"set the password of {user.user_id}"


async def deactivate_user(session: AsyncSession, args: argparse.Namespace) -> str:
    user = await _user(session, args.username)
    user.active = False
    _audit(session, "user_deactivated", user.user_id)
    await session.commit()
    return f"deactivated user {user.user_id}"


async def list_accounts(session: AsyncSession, args: argparse.Namespace) -> str:
    """Users and services, without password hashes or token hashes."""
    lines = ["users:"]
    for u in await session.scalars(select(models.User).order_by(models.User.user_id)):
        lines.append(f"  {u.user_id}  {u.role}  {'active' if u.active else 'inactive'}  {u.display_name}")
    lines.append("services:")
    for s in await session.scalars(select(models.ServiceAccount).order_by(models.ServiceAccount.name)):
        state = "active" if s.active else "inactive"
        lines.append(f"  {s.service_id}  {s.name}  {s.kind}  {state}  scopes: {', '.join(s.scopes or [])}")
    return "\n".join(lines)


async def _patient(session: AsyncSession, patient_id: str) -> models.Patient:
    patient = await session.get(models.Patient, patient_id, with_for_update=True)
    if patient is None:
        raise CliError(f"no patient {patient_id!r}")
    return patient


async def allow_external_speech(session: AsyncSession, args: argparse.Namespace) -> str:
    patient = await _patient(session, args.patient_id)
    if patient.external_speech_ok:
        return f"patient {patient.patient_id} already allows external speech services"
    print(f"Patient {patient.patient_id} ({patient.display_name}): its new voice sessions may send audio and text to "
          "external speech services when MEDX_VOICE_EXTERNAL_SPEECH is on. Only for synthetic role-play patients.",
          file=sys.stderr)
    print("Type the patient id to confirm: ", end="", file=sys.stderr, flush=True)
    if sys.stdin.readline().strip() != patient.patient_id:
        raise CliError("not confirmed; nothing was changed")
    patient.external_speech_ok = True
    _audit(session, "patient_external_speech_allowed", patient.patient_id, patient_id=patient.patient_id)
    await session.commit()
    return f"patient {patient.patient_id} now allows external speech services"


async def deny_external_speech(session: AsyncSession, args: argparse.Namespace) -> str:
    patient = await _patient(session, args.patient_id)
    if not patient.external_speech_ok:
        return f"patient {patient.patient_id} already keeps voice sessions local_only"
    patient.external_speech_ok = False
    _audit(session, "patient_external_speech_denied", patient.patient_id, patient_id=patient.patient_id)
    await session.commit()
    return f"patient {patient.patient_id} keeps new voice sessions local_only (existing sessions are unchanged)"


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m medx_backend.admin", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("create-service", help="create a service account and print its token once")
    s.add_argument("--name", required=True)
    s.add_argument("--kind", required=True, choices=[k.value for k in ServiceKind])
    s.add_argument(
        "--scope", action="append", choices=[sc.value for sc in Scope],
        help="repeat for several; defaults to every scope the kind may have",
    )
    s.set_defaults(run=create_service)

    s = sub.add_parser("deactivate-service", help="lock a service account out")
    s.add_argument("--name", required=True)
    s.set_defaults(run=deactivate_service)

    for name, run, help_ in (
        ("create-user", create_user, "create a staff user"),
        ("set-password", set_password, "change a staff user's password"),
    ):
        s = sub.add_parser(name, help=help_)
        s.add_argument("--username", required=True)
        if name == "create-user":
            s.add_argument("--name", required=True, help="display name")
            s.add_argument("--role", required=True, choices=[r.value for r in StaffRole])
        s.add_argument("--password-stdin", action="store_true", help="read the password from the first line of stdin")
        s.set_defaults(run=run)

    s = sub.add_parser("deactivate-user", help="lock a staff user out")
    s.add_argument("--username", required=True)
    s.set_defaults(run=deactivate_user)

    s = sub.add_parser("allow-external-speech", help="let a synthetic role-play patient's voice sessions use "
                       "external speech services (asks to confirm)")
    s.add_argument("patient_id")
    s.set_defaults(run=allow_external_speech)

    s = sub.add_parser("deny-external-speech", help="keep a patient's new voice sessions local_only")
    s.add_argument("patient_id")
    s.set_defaults(run=deny_external_speech)

    s = sub.add_parser("list", help="list users and services (no secrets)")
    s.set_defaults(run=list_accounts)
    return p


async def _run(args: argparse.Namespace, settings: Settings) -> str:
    engine = db.make_engine(settings)
    try:
        async with db.make_sessionmaker(engine)() as session:
            return await args.run(session, args)
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None, settings: Settings | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        out = asyncio.run(_run(args, settings or get_settings()))
    except CliError as e:
        print(f"admin: {e}", file=sys.stderr)
        return 1
    except SQLAlchemyError as e:
        # Never print the statement or its parameters: they can hold a password hash.
        print(f"admin: database error ({type(e).__name__}); nothing was changed", file=sys.stderr)
        return 1
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
