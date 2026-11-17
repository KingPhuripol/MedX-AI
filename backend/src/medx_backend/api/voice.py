"""Voice sessions (DESIGN.md C7, S1-R33) and their usage log (S2-R46).

Staff endpoints, in the contract:
- POST /voice/sessions starts a session and returns its join token;
- GET /voice/sessions?patient_id= and GET /voice/sessions/{id} find it again, e.g. after a reload.

Internal endpoints, left out of the contract and the OpenAPI document:
- POST /internal/voice/sessions/{id}/status: the Voice Agent worker (scope voice_sessions:write) moves
  a session from active to extracting to completed, or to failed, and may report usage numbers;
- GET /internal/voice/usage: the usage log and its totals, for admins.

Rules:
- At most one active session per patient. A partial unique index enforces it.
- A token is minted on every read of an active session and is valid until the session expires.
  Each mint is a usage row. Tokens are never stored.
- An active session past `expires_at` is marked expired the next time a request reads or touches
  it, in that request's transaction. There is no background job.
- Every real status change writes an audit entry, a usage row and a `voice_session_updated` event
  in the same transaction. Creation writes the audit entry and the event, and its usage row is the
  `minted` one for the first token.
- Expiry here is only the database status and the token's `exp`. LiveKit checks `exp` when a
  participant joins, not during the call, so the Voice Agent worker must close the room itself at
  `expires_at` (S1-R33). Otherwise a call can go on after the backend has allowed a new session.
"""

from datetime import datetime, timedelta
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, Query, Request
from medx_contracts import TypeName
from medx_contracts.api import VoiceSession, VoiceSessionRequest, VoiceSessionStatus
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import distinct, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import events, models, store
from ..db import get_session
from ..deps import require, require_scope
from ..errors import ApiError, not_found, responses
from ..permissions import Action, Principal, Scope
from ..voice_tokens import TokenMinter

router = APIRouter()

Status = VoiceSessionStatus
FINAL = {Status.COMPLETED, Status.FAILED, Status.EXPIRED}
ALLOWED_FROM = {
    Status.EXTRACTING: {Status.ACTIVE},
    Status.COMPLETED: {Status.EXTRACTING},
    Status.FAILED: {Status.ACTIVE, Status.EXTRACTING},
}
"""The changes the worker may make: target status -> the statuses it may come from."""

MAX_LANGUAGE = 32

_voice = require(Action.USE_VOICE_SESSION)
_worker = require_scope(Scope.VOICE_SESSIONS)


def clock() -> datetime:
    """The current time. A dependency, so tests can move it with app.dependency_overrides."""
    return store.now()


def room_name(session_id: str) -> str:
    return f"medx-voice-{session_id}"


# ---------------------------------------------------------------- request and response bodies

Seconds = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Count = Annotated[int, Field(ge=0, le=10**12)]
ModelName = Annotated[str, Field(min_length=1, max_length=128)]


class UsageReport(BaseModel):
    """Numbers the worker may report with a status change. All optional."""

    model_config = ConfigDict(extra="forbid")

    audio_seconds: Seconds | None = None
    asr_seconds: Seconds | None = None
    llm_tokens_in: Count | None = None
    llm_tokens_out: Count | None = None
    tts_characters: Count | None = None
    asr_model: ModelName | None = None
    llm_model: ModelName | None = None
    tts_model: ModelName | None = None


class StatusChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Status
    result_item_id: str | None = Field(default=None, max_length=128)
    error: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)] | None = None
    usage: UsageReport | None = None

    @model_validator(mode="after")
    def _fields(self) -> "StatusChange":
        if self.status not in ALLOWED_FROM:
            raise ValueError(f"the worker can set status to {', '.join(ALLOWED_FROM)}, not {self.status}")
        if (self.status is Status.COMPLETED) != (self.result_item_id is not None):
            raise ValueError("result_item_id is required for completed, and only for completed")
        if (self.status is Status.FAILED) != (self.error is not None):
            raise ValueError("error is required for failed, and only for failed")
        return self


class UsageRow(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    at: datetime
    session_id: str
    patient_id: str
    event: str
    actor: str | None
    audio_seconds: float | None
    asr_seconds: float | None
    llm_tokens_in: int | None
    llm_tokens_out: int | None
    tts_characters: int | None
    asr_model: str | None
    llm_model: str | None
    tts_model: str | None


class UsageTotals(BaseModel):
    rows: int
    sessions: int
    events: dict[str, int]
    audio_seconds: float
    asr_seconds: float
    llm_tokens_in: int
    llm_tokens_out: int
    tts_characters: int


class UsageLog(BaseModel):
    rows: list[UsageRow] = Field(description="Newest first, at most `limit`.")
    totals: UsageTotals = Field(description="Over every matching row, not only the ones returned.")


# ---------------------------------------------------------------- helpers


def _minter(request: Request) -> TokenMinter:
    return request.app.state.token_minter


def _out(row: models.VoiceSessionRow, minter: TokenMinter, token: str | None = None) -> VoiceSession:
    return VoiceSession(
        session_id=row.session_id,
        patient_id=row.patient_id,
        mode=row.mode,
        status=row.status,
        server_url=minter.server_url,
        token=token,
        expires_at=row.expires_at,
        result_item_id=row.result_item_id,
        error=row.error,
    )


def _usage(
    session: AsyncSession, row: models.VoiceSessionRow, event: str, at: datetime, actor: str | None,
    report: UsageReport | None = None,
) -> None:
    numbers = report.model_dump() if report else {}
    session.add(
        models.VoiceUsage(at=at, session_id=row.session_id, patient_id=row.patient_id, event=event, actor=actor,
                          **numbers)
    )


async def _change(
    session: AsyncSession, row: models.VoiceSessionRow, status: Status, at: datetime,
    actor: Principal | None, report: UsageReport | None = None,
) -> None:
    """One real status change, with its usage row, audit entry and event. The caller commits."""
    row.status = str(status)
    if status in FINAL:
        row.ended_at = at
    name = None if actor is None else actor.name if isinstance(actor, models.ServiceAccount) else actor.user_id
    _usage(session, row, str(status), at, name, report)
    store.audit(
        session, actor_id=None if actor is None else store.actor_id(actor), action=f"voice_session_{status}",
        patient_id=row.patient_id, target_id=row.session_id, **({} if actor is None else store.actor_detail(actor)),
    )
    await events.voice_session_updated(session, patient_id=row.patient_id, session_id=row.session_id)


async def _lock(session: AsyncSession, session_id: str) -> models.VoiceSessionRow | None:
    """The session row, locked until the transaction ends, so two requests can't change it at once."""
    q = select(models.VoiceSessionRow).where(models.VoiceSessionRow.session_id == session_id).with_for_update()
    return await session.scalar(q.execution_options(populate_existing=True))


async def _expire_if_due(session: AsyncSession, row: models.VoiceSessionRow, now: datetime) -> bool:
    """Mark an active session past expires_at as expired. True if this call changed it."""
    if row.status != Status.ACTIVE or row.expires_at > now:
        return False
    row = await _lock(session, row.session_id)
    if row.status != Status.ACTIVE:  # another request got there first
        return False
    await _change(session, row, Status.EXPIRED, now, actor=None)
    return True


async def _read(
    session: AsyncSession, request: Request, row: models.VoiceSessionRow, user: models.User, now: datetime
) -> VoiceSession:
    """The session as staff see it. An active one gets a fresh token for this user. The caller commits."""
    await _expire_if_due(session, row, now)
    minter = _minter(request)
    if row.status != Status.ACTIVE:
        return _out(row, minter)
    token = minter.mint(room=room_name(row.session_id), identity=user.user_id, now=now, expires_at=row.expires_at)
    _usage(session, row, "minted", now, user.user_id)
    return _out(row, minter, token)


async def _active(session: AsyncSession, patient_id: str) -> models.VoiceSessionRow | None:
    q = select(models.VoiceSessionRow).where(
        models.VoiceSessionRow.patient_id == patient_id, models.VoiceSessionRow.status == Status.ACTIVE
    )
    return await session.scalar(q)


def _already_active(patient_id: str, session_id: str) -> ApiError:
    return ApiError(
        409, f"patient {patient_id!r} already has an active voice session {session_id!r}", "active_session_exists"
    )


# ---------------------------------------------------------------- staff endpoints


@router.post(
    "/voice/sessions", response_model=VoiceSession, status_code=201, tags=["voice"],
    responses=responses(401, 403, 404, 409, 422),
)
async def create_voice_session(
    body: VoiceSessionRequest,
    request: Request,
    user: models.User = Depends(_voice),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(clock),
):
    """Start a voice session and return its join token.

    If the patient already has an active session this is 409 `active_session_exists`, and the detail
    names that session, so a reloaded dashboard can pick it up."""
    if len(body.language) > MAX_LANGUAGE:
        raise ApiError(422, f"language: at most {MAX_LANGUAGE} characters", "validation_error")
    await store.get_patient(session, body.patient_id)
    current = await _active(session, body.patient_id)
    if current is not None:
        await _expire_if_due(session, current, now)  # refreshes `current`, even if another request expired it
        if current.status == Status.ACTIVE:
            raise _already_active(body.patient_id, current.session_id)

    ttl = timedelta(minutes=request.app.state.settings.voice_session_ttl_minutes)
    row = models.VoiceSessionRow(
        session_id=f"vs-{uuid4().hex[:12]}", patient_id=body.patient_id, mode=str(body.mode),
        language=body.language, status=str(Status.ACTIVE), created_by=user.user_id, created_at=now,
        expires_at=now + ttl,
    )
    try:
        session.add(row)
        await session.flush()  # a second active session for the patient fails here
    except IntegrityError as e:
        await session.rollback()
        current = await _active(session, body.patient_id)
        if current is None:
            raise
        raise _already_active(body.patient_id, current.session_id) from e
    store.audit(
        session, actor_id=user.user_id, action="voice_session_created", patient_id=row.patient_id,
        target_id=row.session_id, mode=row.mode, language=row.language,
    )
    out = await _read(session, request, row, user, now)
    await events.voice_session_updated(session, patient_id=row.patient_id, session_id=row.session_id)
    await session.commit()
    return out


@router.get(
    "/voice/sessions", response_model=list[VoiceSession], tags=["voice"], responses=responses(401, 403, 404, 422)
)
async def list_voice_sessions(
    request: Request,
    patient_id: str = Query(),
    user: models.User = Depends(_voice),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(clock),
):
    """A patient's voice sessions, newest first. Only an active one carries a token."""
    await store.get_patient(session, patient_id)
    q = (
        select(models.VoiceSessionRow)
        .where(models.VoiceSessionRow.patient_id == patient_id)
        .order_by(models.VoiceSessionRow.created_at.desc(), models.VoiceSessionRow.session_id.desc())
    )
    out = [await _read(session, request, row, user, now) for row in (await session.scalars(q)).all()]
    await session.commit()
    return out


@router.get("/voice/sessions/{session_id}", response_model=VoiceSession, tags=["voice"], responses=responses(401, 403, 404))
async def get_voice_session(
    session_id: str,
    request: Request,
    user: models.User = Depends(_voice),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(clock),
):
    row = await session.get(models.VoiceSessionRow, session_id)
    if row is None:
        raise not_found("voice session", session_id)
    out = await _read(session, request, row, user, now)
    await session.commit()
    return out


# ---------------------------------------------------------------- internal: the Voice Agent worker


async def _check_result(session: AsyncSession, row: models.VoiceSessionRow, item_id: str) -> None:
    """A completed session must point to a saved ClinicalText of the same patient (C7)."""
    item = await session.get(models.DataItem, item_id)
    if item is None:
        problem = f"result item {item_id!r} not found; post the ClinicalText first"
    elif item.patient_id != row.patient_id:
        problem = f"result item {item_id!r} belongs to another patient"
    elif item.data_type != TypeName.CLINICAL_TEXT:
        problem = f"result item {item_id!r} is a {item.data_type}, not a ClinicalText"
    else:
        return
    raise ApiError(422, problem, "bad_result_item")


@router.post("/internal/voice/sessions/{session_id}/status", response_model=VoiceSession, include_in_schema=False)
async def change_status(
    session_id: str,
    body: StatusChange,
    request: Request,
    service: models.ServiceAccount = Depends(_worker),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(clock),
):
    """The worker moves a session along: active -> extracting -> completed, or active/extracting -> failed.

    Sending the same change again returns 200 and records nothing new. Any other change is 409
    `bad_transition`. Usage numbers sent with a change go into that change's usage row."""
    row = await _lock(session, session_id)
    if row is None:
        raise not_found("voice session", session_id)
    if await _expire_if_due(session, row, now):
        await session.commit()  # keep the expiry, even though the change below is refused
    minter = _minter(request)
    if row.status == body.status:
        if (row.result_item_id, row.error) == (body.result_item_id, body.error):
            return _out(row, minter)
        raise ApiError(409, f"session {session_id!r} is already {row.status}, with other details", "bad_transition")
    if row.status not in ALLOWED_FROM[body.status]:
        raise ApiError(409, f"session {session_id!r} is {row.status}; it can't become {body.status}", "bad_transition")
    if body.result_item_id is not None:
        await _check_result(session, row, body.result_item_id)
        row.result_item_id = body.result_item_id
    if body.error is not None:
        row.error = body.error
    await _change(session, row, body.status, now, service, body.usage)
    await session.commit()
    return _out(row, minter)


# ---------------------------------------------------------------- internal: usage log


@router.get("/internal/voice/usage", response_model=UsageLog, include_in_schema=False)
async def usage_log(
    since: AwareDatetime | None = Query(None, description="Inclusive."),
    until: AwareDatetime | None = Query(None, description="Exclusive."),
    patient_id: str | None = Query(None),
    limit: int = Query(1000, ge=1, le=10000),
    _: models.User = Depends(require(Action.READ_VOICE_USAGE)),
    session: AsyncSession = Depends(get_session),
):
    """Usage rows, newest first, with totals over every matching row."""
    u = models.VoiceUsage
    where = []
    if since is not None:
        where.append(u.at >= since)
    if until is not None:
        where.append(u.at < until)
    if patient_id is not None:
        where.append(u.patient_id == patient_id)

    rows = (await session.scalars(select(u).where(*where).order_by(u.id.desc()).limit(limit))).all()
    # All totals in one statement, so they agree with each other even while rows are being added.
    kinds = [str(k) for k in ("minted", *ALLOWED_FROM, Status.EXPIRED)]
    n, sessions, audio, asr, tin, tout, tts, *per_event = (
        await session.execute(
            select(
                func.count(), func.count(distinct(u.session_id)),
                *(func.coalesce(func.sum(c), 0) for c in (u.audio_seconds, u.asr_seconds, u.llm_tokens_in,
                                                          u.llm_tokens_out, u.tts_characters)),
                *(func.count().filter(u.event == k) for k in kinds),
            ).where(*where)
        )
    ).one()
    return UsageLog(
        rows=[UsageRow.model_validate(r) for r in rows],
        totals=UsageTotals(
            rows=n, sessions=sessions, events=dict(zip(kinds, per_event, strict=True)),
            audio_seconds=audio, asr_seconds=asr, llm_tokens_in=tin, llm_tokens_out=tout, tts_characters=tts,
        ),
    )
