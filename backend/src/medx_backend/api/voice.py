"""Voice sessions (DESIGN.md C7, S1-R33) and their usage log (S2-R46).

Staff endpoints, in the contract (their response, `VoiceSession`, is unchanged):
- POST /voice/sessions starts a session and queues its room and agent dispatch;
- GET /voice/sessions?patient_id= and GET /voice/sessions/{id} find it again, e.g. after a reload.

Internal endpoints for the Voice Agent worker, left out of the contract and the OpenAPI document
(service scope voice_sessions:write; finalize also needs items:voice):
- GET  /internal/voice/sessions/{id}: the session without a token (policy, room, speaker identity,
  generation, deadlines), so the worker can refuse a stale dispatch;
- POST /internal/voice/sessions/{id}/claim {worker_id} -> {generation}: the worker's lease;
- POST /internal/voice/sessions/{id}/status {status, generation, error|code?, usage?}: active ->
  extracting, or active/extracting -> failed;
- POST /internal/voice/sessions/{id}/fail {generation, code}: -> failed (the same as status failed);
- POST /internal/voice/sessions/{id}/finalize {generation, item, usage?}: from active or extracting,
  saves the ClinicalText and completes the session in one transaction.
- GET /internal/voice/usage: the usage log and its totals, for admins.

Rules:
- At most one active session per patient. A partial unique index enforces it.
- **Stored data policy.** Each session has a `data_policy`, `local_only` unless the patient has the
  internal `external_speech_ok` flag AND MEDX_VOICE_EXTERNAL_SPEECH is on AND the environment is dev
  or staging (config.py refuses the setting anywhere else). The flag is not in the contract; only the
  seed (its role-play patient) and `python -m medx_backend.admin allow-external-speech` set it. The
  contract's `synthetic` label is not used: POST /patients puts it on every patient, de-identified
  ones included. The worker reads the policy from the internal GET, never from the dispatch. The
  ClinicalText saved by finalize may be stricter than the session, never less strict.
- **Tokens.** A token is minted on every read of a joinable active session, valid until the session
  expires; each mint is a usage row; tokens are never stored. The session's creator gets the fixed
  identity `speaker-<session_id>`, which may publish its microphone and data (the patient talks, or
  types, on that device). Every other staff reader gets a subscribe-only observer token with its own
  identity.
- **local_only egress.** The patient's audio goes through LiveKit. A local_only session is created,
  dispatched and given tokens only if both LiveKit URLs (the browser's `server_url` and the server
  API URL) are on MEDX_VOICE_LOCAL_ONLY_ALLOWLIST, the setting the worker checks too; otherwise 409
  `livekit_not_allowlisted`. Without LiveKit (fake dev tokens) nothing leaves the backend.
- **Encounter.** A session keeps the patient's encounter at creation (`encounter_id`). The worker
  reads it, and finalize stamps it on the ClinicalText (an item naming another encounter is 422
  `wrong_encounter`), so the intake compiles into the same graph as that visit's vitals.
- **Dispatch.** Creation writes a `dispatch` row to `voice_outbox` in the same transaction as the
  session. The runtime's voice loop (runtime/voice.py) sends it to LiveKit's server API at
  MEDX_LIVEKIT_INTERNAL_URL (or MEDX_LIVEKIT_URL when unset) with metadata `{"session_id": ...}`
  only. The browser's `server_url` is always MEDX_LIVEKIT_URL. Every final status (completed, failed, expired) writes a `delete_room`
  row in its transaction, so the call ends even when no worker closes the room.
- **Claim and generation.** The worker claims an active, unexpired session with its `worker_id`
  and gets a `generation`; the session also keeps the claiming service account
  (`worker_service_id`). The claim lasts for the rest of the session: the same worker_id from the
  same service account gets the same generation again, anyone else gets 409 `already_claimed`.
  Every later worker write (status, fail, finalize) must come from that service account and carry
  the generation; otherwise 409 `stale_generation`.
- **Finalize is the only way to complete**, from active or extracting. The ClinicalText is checked (this session's patient,
  `source.kind` voice_agent with `source.record_id` = the session id, policy at least the session's),
  saved under the patient's lock with its compile job and `item_added` event, and the session is
  completed with its audit entry, usage row and event, all in one transaction. The generic item
  endpoint refuses voice_agent items, and the status endpoint refuses `completed`, so a saved item
  can't be left on a failed session. A replay with the same item id and the same content, ignoring
  `available_at` and `event_time`, returns the committed result again (200).
- **Deadlines.** An active session past `expires_at` becomes expired; entering `extracting` sets
  `extracting_deadline` (MEDX_VOICE_EXTRACTING_SECONDS), after which the session becomes failed
  with `extracting_timeout`. Both happen in the runtime's periodic sweep, and also when a request
  reads or touches the session first, in that request's transaction. The worker's writes (claim,
  status, fail, finalize) read the clock after they hold the session's lock (and finalize the
  patient's), so a request that waited on a lock past a deadline is refused.
- Every real status change writes an audit entry, a usage row and a `voice_session_updated` event
  in the same transaction. Creation writes the audit entry and the event. The first joinable read writes a `minted` usage row.
"""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Depends, Query, Request
from medx_contracts import DataPolicy, NewDataItem, SourceKind, TypeName
from medx_contracts.api import VoiceMode, VoiceSession, VoiceSessionRequest, VoiceSessionStatus
from medx_contracts.common import stable_hash
from medx_contracts.workflow import EncounterVoiceRequest
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator
from sqlalchemy import distinct, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import events, models, permissions, store
from .. import voice_lifecycle as lifecycle
from ..compile_trigger import fire
from ..config import EXTERNAL_SPEECH_ENVIRONMENTS
from ..db import get_session
from ..deps import require, require_service
from ..errors import ApiError, not_found, responses
from ..permissions import Action
from ..runtime import jobs
from ..voice_tokens import LiveKitMinter, TokenMinter
from ..workflow_state import reconcile_encounter

router = APIRouter()

Status = VoiceSessionStatus
FINAL = lifecycle.FINAL
ALLOWED_FROM = {
    Status.EXTRACTING: {Status.ACTIVE},
    Status.FAILED: {Status.ACTIVE, Status.EXTRACTING},
}
"""The changes the status endpoint allows: target status -> the statuses it may come from.
`completed` is only reached through finalize."""
FINALIZE_FROM = {Status.ACTIVE, Status.EXTRACTING}
"""Finalize may skip `extracting` (a worker that extracts while still in the room)."""
USAGE_EVENTS = ("minted", "extracting", "completed", "failed", "expired")

MAX_LANGUAGE = 32
STRICTNESS = {DataPolicy.EXTERNAL_ALLOWED: 0, DataPolicy.LOCAL_ONLY: 1}

_voice = require(Action.USE_VOICE_SESSION)
room_name = lifecycle.room_name


Clock = Callable[[], datetime]


def clock() -> Clock:
    """The clock the voice endpoints read. A dependency, so tests can replace it with
    app.dependency_overrides. Worker writes read it after taking their locks, not at request start."""
    return store.now


def session_policy(patient: models.Patient, settings) -> DataPolicy:
    """The stored policy of a new session: external_allowed only when all three conditions hold.

    `external_speech_ok` is the internal per-patient flag (seed role-play patients and the admin CLI);
    the contract's `synthetic` label is on every patient, so it is not used here."""
    if (patient.external_speech_ok and settings.voice_external_speech
            and settings.environment in EXTERNAL_SPEECH_ENVIRONMENTS):
        return DataPolicy.EXTERNAL_ALLOWED
    return DataPolicy.LOCAL_ONLY


# ---------------------------------------------------------------- request and response bodies

Seconds = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Count = Annotated[int, Field(ge=0, le=10**12)]
ModelName = Annotated[str, Field(min_length=1, max_length=128)]
Generation = Annotated[int, Field(ge=1, le=2**31 - 1, description="From the claim.")]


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
    generation: Generation
    error: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)] | None = None
    code: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,63}$", description="Same as `error`, for failed.")
    usage: UsageReport | None = None

    @model_validator(mode="after")
    def _fields(self) -> "StatusChange":
        if self.code is not None:
            if self.error is not None:
                raise ValueError("send error or code, not both")
            self.error, self.code = self.code, None
        if self.status is Status.COMPLETED:
            raise ValueError("complete a session with POST /internal/voice/sessions/{id}/finalize")
        if self.status not in ALLOWED_FROM:
            raise ValueError(f"the worker can set status to {', '.join(ALLOWED_FROM)}, not {self.status}")
        if (self.status is Status.FAILED) != (self.error is not None):
            raise ValueError("error is required for failed, and only for failed")
        return self


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:@/-]+$")


class Claimed(BaseModel):
    generation: int


class Fail(BaseModel):
    model_config = ConfigDict(extra="forbid")

    generation: Generation
    code: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$", description="Why, as a short code; stored as `error`.")
    usage: UsageReport | None = None


class Finalize(BaseModel):
    model_config = ConfigDict(extra="forbid")

    generation: Generation
    item: NewDataItem = Field(description="The intake ClinicalText: source voice_agent, record_id = the session id.")
    usage: UsageReport | None = None


class Finalized(BaseModel):
    session_id: str
    status: Status
    item_id: str
    result_item_id: str = Field(description="The same as item_id.")
    graph_id: str | None = Field(description="The graph the item's compile job will make, as in ItemCreated.")


class WorkerSession(BaseModel):
    """What the worker may know about a session. Never a token."""

    session_id: str
    patient_id: str
    status: Status
    data_policy: DataPolicy
    expires_at: datetime
    room: str
    speaker_identity: str
    generation: int = Field(description="0 until claimed.")
    extracting_deadline: datetime | None
    language: str
    mode: VoiceMode
    encounter_id: str | None = Field(description="The patient's encounter at creation; the intake is saved in it.")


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


def _check_egress(policy: DataPolicy | str, minter: TokenMinter) -> None:
    """A local_only session may only use a LiveKit whose URLs are on MEDX_VOICE_LOCAL_ONLY_ALLOWLIST."""
    if DataPolicy(policy) is DataPolicy.LOCAL_ONLY and not getattr(minter, "local_only_allowed", False):
        raise ApiError(
            409, "this session is local_only and the LiveKit server is not on MEDX_VOICE_LOCAL_ONLY_ALLOWLIST "
            "(both MEDX_LIVEKIT_URL and the server API URL must be listed)", "livekit_not_allowlisted",
        )


def _wake_voice_loop(request: Request) -> None:
    loop = getattr(request.app.state, "voice_loop", None)
    if loop is not None:
        loop.wake()


def _out(row: models.VoiceSessionRow, minter: TokenMinter, token: str | None = None, *, joinable: bool = False) -> VoiceSession:
    return VoiceSession(
        session_id=row.session_id,
        patient_id=row.patient_id,
        mode=row.mode,
        status=row.status,
        server_url=minter.server_url,
        token=token,
        joinable=joinable or token is not None,
        expires_at=row.expires_at,
        result_item_id=row.result_item_id,
        error=row.error,
    )


async def _read(
    session: AsyncSession, request: Request, row: models.VoiceSessionRow, user: models.User, now: datetime,
    *, include_token: bool = True,
) -> VoiceSession:
    """The session as staff see it. A joinable session gets a fresh token for this user: the speaker grant
    for its creator, an observer grant for anyone else. The caller commits."""
    await lifecycle.close_if_due(session, row, now)
    minter = _minter(request)
    if row.status != Status.ACTIVE:
        return _out(row, minter)
    _check_egress(row.data_policy, minter)  # no token, speaker or observer, for a LiveKit off the allowlist
    if isinstance(minter, LiveKitMinter):
        dispatch = await lifecycle.get_dispatch(session, row.session_id)
        if not row.worker_id or dispatch is None or dispatch.status != "sent":
            return _out(row, minter)
    if not include_token:
        return _out(row, minter, joinable=True)
    speaker = row.created_by == user.user_id
    identity = row.speaker_identity if speaker else lifecycle.observer_identity(user.user_id)
    token = minter.mint(room=room_name(row.session_id), identity=identity, now=now, expires_at=row.expires_at,
                        publish=speaker)
    lifecycle.usage(session, row, "minted", now, user.user_id)
    return _out(row, minter, token)


async def _active(session: AsyncSession, patient_id: str) -> models.VoiceSessionRow | None:
    q = select(models.VoiceSessionRow).where(
        models.VoiceSessionRow.patient_id == patient_id, models.VoiceSessionRow.status == Status.ACTIVE
    )
    return await session.scalar(q)


def _already_active(patient_id: str, session_id: str, status: str = Status.ACTIVE) -> ApiError:
    return ApiError(
        409, f"patient {patient_id!r} already has an {status} voice session {session_id!r}",
        "active_session_exists",
    )


async def _managed_open_session(session: AsyncSession, patient_id: str) -> models.VoiceSessionRow | None:
    row = models.VoiceSessionRow
    return await session.scalar(
        select(row)
        .where(row.patient_id == patient_id, row.status.in_(lifecycle.OPEN))
        .order_by(row.created_at, row.session_id)
        .limit(1)
        .with_for_update()
        .execution_options(populate_existing=True)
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
    clock: Clock = Depends(clock),
):
    """Start a voice session. With LiveKit, read it again after dispatch and worker claim for its join token.

    If the patient already has an active session this is 409 `active_session_exists`, and the detail
    names that session, so a reloaded dashboard can pick it up. A local_only session with a LiveKit off
    MEDX_VOICE_LOCAL_ONLY_ALLOWLIST is 409 `livekit_not_allowlisted`."""
    if len(body.language) > MAX_LANGUAGE:
        raise ApiError(422, f"language: at most {MAX_LANGUAGE} characters", "validation_error")
    return await _create(session, request, user, clock, body.patient_id, body)


@router.post(
    "/encounters/{encounter_id}/voice/sessions", response_model=VoiceSession, status_code=201, tags=["voice"],
    responses=responses(401, 403, 404, 409, 422),
)
async def create_encounter_voice_session(
    encounter_id: str,
    body: EncounterVoiceRequest,
    request: Request,
    user: models.User = Depends(_voice),
    session: AsyncSession = Depends(get_session),
    clock: Clock = Depends(clock),
):
    """Start Thai cascade intake for the specified managed encounter."""
    patient_id = await session.scalar(
        select(models.Encounter.patient_id).where(models.Encounter.encounter_id == encounter_id)
    )
    if patient_id is None:
        raise not_found("encounter", encounter_id)
    return await _create(session, request, user, clock, patient_id, body, encounter_id=encounter_id)


async def _create(
    session: AsyncSession,
    request: Request,
    user: models.User,
    clock: Clock,
    patient_id: str,
    body: VoiceSessionRequest | EncounterVoiceRequest,
    *,
    encounter_id: str | None = None,
) -> VoiceSession:
    while True:
        # Expiring an old session appends an event, so commit that outcome before creating a replacement.
        # A new transaction must take the patient lock and validate the encounter again.
        await store.lock_patient(session, patient_id)
        patient = await session.get(models.Patient, patient_id, populate_existing=True)
        if patient is None:
            raise not_found("patient", patient_id)
        encounter = models.Encounter
        visits = select(encounter).where(encounter.patient_id == patient_id)
        if encounter_id is not None:
            active_encounter = await session.scalar(
                visits.where(encounter.encounter_id == encounter_id, encounter.retired_at.is_(None))
            )
            if active_encounter is None or patient.encounter_id != encounter_id:
                raise ApiError(409, "the encounter is no longer current for intake", "stale_encounter")
            current = await _managed_open_session(session, patient_id)
        else:
            if await session.scalar(visits.with_only_columns(encounter.encounter_id).limit(1)) is not None:
                raise ApiError(409, "start voice intake through the encounter voice endpoint", "encounter_route_required")
            current = await _active(session, patient_id)
        now = clock()
        if current is None:
            break
        if await lifecycle.close_if_due(session, current, now):
            await session.commit()
            _wake_voice_loop(request)
            continue
        if current.status == Status.ACTIVE or (encounter_id is not None and current.status == Status.EXTRACTING):
            raise _already_active(patient_id, current.session_id, current.status)
        break

    settings = request.app.state.settings
    policy = session_policy(patient, settings)
    _check_egress(policy, _minter(request))  # before anything is written: no session, no dispatch
    session_id = f"vs-{uuid4().hex[:12]}"
    row = models.VoiceSessionRow(
        session_id=session_id, patient_id=patient_id, mode=str(body.mode),
        language=body.language, status=str(Status.ACTIVE), created_by=user.user_id, created_at=now,
        expires_at=now + timedelta(minutes=settings.voice_session_ttl_minutes),
        data_policy=str(policy), speaker_identity=lifecycle.speaker_identity(session_id),
        generation=0, encounter_id=patient.encounter_id,
    )
    try:
        session.add(row)
        await session.flush()  # a second active session for the patient fails here
    except IntegrityError as e:
        await session.rollback()
        current = await _active(session, patient_id)
        if current is None:
            raise
        raise _already_active(patient_id, current.session_id) from e
    await lifecycle.queue(session, row, lifecycle.DISPATCH, now)  # same transaction: the dispatch can't be lost
    store.audit(
        session, actor_id=user.user_id, action="voice_session_created", patient_id=row.patient_id,
        target_id=row.session_id, mode=row.mode, language=row.language, data_policy=row.data_policy,
    )
    out = await _read(session, request, row, user, now)
    await events.voice_session_updated(session, patient_id=row.patient_id, session_id=row.session_id)
    await session.commit()
    _wake_voice_loop(request)
    return out


@router.get(
    "/voice/sessions", response_model=list[VoiceSession], tags=["voice"], responses=responses(401, 403, 404, 422)
)
async def list_voice_sessions(
    request: Request,
    patient_id: str = Query(),
    user: models.User = Depends(_voice),
    session: AsyncSession = Depends(get_session),
    clock: Clock = Depends(clock),
    include_token: bool = Query(default=True),
):
    """A patient's voice sessions, newest first. An active LiveKit session carries a token after dispatch and worker claim."""
    now = clock()
    await store.get_patient(session, patient_id)
    q = (
        select(models.VoiceSessionRow)
        .where(models.VoiceSessionRow.patient_id == patient_id)
        .order_by(models.VoiceSessionRow.created_at.desc(), models.VoiceSessionRow.session_id.desc())
    )
    out = []
    for row in (await session.scalars(q)).all():
        may_expire = lifecycle.due(row, now)
        out.append(await _read(session, request, row, user, now, include_token=include_token))
        if may_expire:
            # Expiration emits SSE under the global event lock. Release it before locking the next session.
            await session.commit()
    await session.commit()
    _wake_voice_loop(request)
    return out


@router.get("/voice/sessions/{session_id}", response_model=VoiceSession, tags=["voice"], responses=responses(401, 403, 404))
async def get_voice_session(
    session_id: str,
    request: Request,
    user: models.User = Depends(_voice),
    session: AsyncSession = Depends(get_session),
    clock: Clock = Depends(clock),
    include_token: bool = Query(default=True),
):
    row = await session.get(models.VoiceSessionRow, session_id)
    if row is None:
        raise not_found("voice session", session_id)
    out = await _read(session, request, row, user, clock(), include_token=include_token)
    await session.commit()
    return out


# ---------------------------------------------------------------- internal: the Voice Agent worker


def _worker_view(row: models.VoiceSessionRow) -> WorkerSession:
    return WorkerSession(
        session_id=row.session_id, patient_id=row.patient_id, status=row.status, data_policy=row.data_policy,
        expires_at=row.expires_at, room=room_name(row.session_id), speaker_identity=row.speaker_identity,
        generation=row.generation, extracting_deadline=row.extracting_deadline, language=row.language,
        mode=row.mode, encounter_id=row.encounter_id,
    )


async def _locked(
    session: AsyncSession, session_id: str, clock: Clock, *, patient_id: str | None = None,
) -> tuple[models.VoiceSessionRow, datetime]:
    """The session row, locked, and the time read once the lock is held (a request that waited on this
    lock, or on the patient's, sees the time it got it). The session is closed first if its time is up;
    that change is committed at once, and the row locked again, so it is kept even when the request
    is then refused."""
    row = await lifecycle.lock(session, session_id)
    if row is None:
        raise not_found("voice session", session_id)
    now = clock()
    if await lifecycle.close_if_due(session, row, now):
        await session.commit()
        if patient_id is not None:
            await store.lock_patient(session, patient_id)
        row = await lifecycle.lock(session, session_id)
    return row, now


def _check_claim(row: models.VoiceSessionRow, generation: int, service: models.ServiceAccount) -> None:
    """A worker write must come from the service account that claimed the session, with its generation."""
    if row.generation == 0:
        raise ApiError(409, f"session {row.session_id!r} is not claimed; claim it first", "stale_generation")
    if row.worker_service_id != service.service_id:
        raise ApiError(409, f"session {row.session_id!r} is claimed by another service account", "stale_generation")
    if generation != row.generation:
        raise ApiError(
            409, f"generation {generation} is not the session's current claim ({row.generation})", "stale_generation"
        )


@router.get("/internal/voice/sessions/{session_id}", response_model=WorkerSession, include_in_schema=False)
async def worker_get_session(
    session_id: str,
    service: models.ServiceAccount = Depends(require_service(Action.READ_VOICE_WORK)),
    session: AsyncSession = Depends(get_session),
    clock: Clock = Depends(clock),
):
    """The session as the worker sees it: no token. Closes it first if its time is up."""
    row = await session.get(models.VoiceSessionRow, session_id)
    if row is None:
        raise not_found("voice session", session_id)
    await lifecycle.close_if_due(session, row, clock())
    await session.commit()
    return _worker_view(row)


@router.post("/internal/voice/sessions/{session_id}/claim", response_model=Claimed, include_in_schema=False)
async def claim_session(
    session_id: str,
    body: Claim,
    service: models.ServiceAccount = Depends(require_service(Action.CLAIM_VOICE_SESSION)),
    session: AsyncSession = Depends(get_session),
    clock: Clock = Depends(clock),
):
    """Take the lease on an active, unexpired session. The same worker_id from the same service account
    gets the same generation again; anyone else gets 409 `already_claimed` while the session is active."""
    row, now = await _locked(session, session_id, clock)
    if row.status != Status.ACTIVE:
        raise ApiError(409, f"session {session_id!r} is {row.status}; only an active session can be claimed",
                       "session_not_active")
    if row.worker_id is not None:
        if row.worker_id != body.worker_id or row.worker_service_id != service.service_id:
            raise ApiError(409, f"session {session_id!r} is claimed by another worker", "already_claimed")
        return Claimed(generation=row.generation)
    dispatch = await lifecycle.get_dispatch(session, session_id)
    dispatched = dispatch is not None and dispatch.status == "sent"
    if dispatched and dispatch.finished_at and dispatch.finished_at + lifecycle.CLAIM_TIMEOUT <= now:
        row.error = lifecycle.WORKER_UNAVAILABLE
        await lifecycle.change(session, row, Status.FAILED, now, actor=None)
        await session.commit()
        raise ApiError(409, "the voice worker claim deadline has passed", "session_not_active")
    row.generation, row.worker_id, row.claimed_at = row.generation + 1, body.worker_id, now
    row.worker_service_id = service.service_id
    store.audit(session, actor_id=service.service_id, action="voice_session_claimed", patient_id=row.patient_id,
                target_id=row.session_id, worker_id=body.worker_id, generation=row.generation,
                **store.actor_detail(service))
    if dispatched:
        await events.voice_session_updated(session, patient_id=row.patient_id, session_id=row.session_id)
    await session.commit()
    return Claimed(generation=row.generation)


async def _worker_change(
    session: AsyncSession, request: Request, row: models.VoiceSessionRow, status: Status, error: str | None,
    report: UsageReport | None, service: models.ServiceAccount, now: datetime,
) -> VoiceSession:
    """extracting or failed, from the worker. A repeat of the current state is 200 with nothing new recorded."""
    minter = _minter(request)
    if row.status == status:
        if row.error == error:
            return _out(row, minter)
        raise ApiError(409, f"session {row.session_id!r} is already {row.status}, with other details", "bad_transition")
    if row.status not in ALLOWED_FROM[status]:
        raise ApiError(409, f"session {row.session_id!r} is {row.status}; it can't become {status}", "bad_transition")
    if status is Status.EXTRACTING:
        seconds = request.app.state.settings.voice_extracting_seconds
        row.extracting_deadline = now + timedelta(seconds=seconds)
    if error is not None:
        row.error = error
    await lifecycle.change(session, row, status, now, service, report)
    await session.commit()
    if status in FINAL:
        _wake_voice_loop(request)
    return _out(row, minter)


@router.post("/internal/voice/sessions/{session_id}/status", response_model=VoiceSession, include_in_schema=False)
async def change_status(
    session_id: str,
    body: StatusChange,
    request: Request,
    service: models.ServiceAccount = Depends(require_service(Action.RUN_VOICE_SESSION)),
    session: AsyncSession = Depends(get_session),
    clock: Clock = Depends(clock),
):
    """The worker moves a session along: active -> extracting, or active/extracting -> failed.

    Sending the same change again returns 200 and records nothing new. Any other change is 409
    `bad_transition`; a wrong generation, or another service account than the claimant, is 409
    `stale_generation`. Usage numbers sent with a change go into that change's usage row."""
    row, now = await _locked(session, session_id, clock)
    _check_claim(row, body.generation, service)
    return await _worker_change(session, request, row, body.status, body.error, body.usage, service, now)


@router.post("/internal/voice/sessions/{session_id}/fail", response_model=VoiceSession, include_in_schema=False)
async def fail_session(
    session_id: str,
    body: Fail,
    request: Request,
    service: models.ServiceAccount = Depends(require_service(Action.RUN_VOICE_SESSION)),
    session: AsyncSession = Depends(get_session),
    clock: Clock = Depends(clock),
):
    """active or extracting -> failed, with `code` as the session's error. A repeat is 200."""
    row, now = await _locked(session, session_id, clock)
    _check_claim(row, body.generation, service)
    return await _worker_change(session, request, row, Status.FAILED, body.code, body.usage, service, now)


def content_hash(item: Any) -> str:
    """What makes two finalize bodies the same item: everything but `available_at` (the server sets it)
    and `event_time`, so a worker that rebuilds the body with a new client time stamp still matches."""
    payload = store.ITEM.dump_python(item, mode="json")
    payload.pop("available_at", None)
    payload.pop("event_time", None)
    return stable_hash(payload)


def _check_result_item(row: models.VoiceSessionRow, item: Any) -> None:
    """The ClinicalText must be this session's: same patient, voice_agent source naming the session,
    the session's encounter (or none, and finalize stamps it), and a policy at least as strict as the
    session's."""
    if item.patient_id != row.patient_id:
        raise ApiError(422, f"item is for patient {item.patient_id!r}, but the session is for {row.patient_id!r}",
                       "wrong_patient")
    if item.encounter_id is not None and item.encounter_id != row.encounter_id:
        raise ApiError(422, f"item is for encounter {item.encounter_id!r}, but the session is for "
                       f"{row.encounter_id!r}", "wrong_encounter")
    if item.data_type != TypeName.CLINICAL_TEXT:
        raise ApiError(422, f"the session result must be a ClinicalText, not a {item.data_type}", "bad_result_item")
    if item.source.kind is not SourceKind.VOICE_AGENT or item.source.record_id != row.session_id:
        raise ApiError(422, f"item source must be voice_agent with record_id {row.session_id!r}", "wrong_session")
    session_policy_ = DataPolicy(row.data_policy)
    if STRICTNESS[DataPolicy(item.data_policy)] < STRICTNESS[session_policy_]:
        raise ApiError(422, f"item data_policy {item.data_policy} is less strict than the session's "
                       f"{session_policy_}", "policy_too_open")


async def _finalized(session: AsyncSession, row: models.VoiceSessionRow) -> Finalized:
    job = await jobs.job_for_item(session, row.result_item_id)
    return Finalized(session_id=row.session_id, status=row.status, item_id=row.result_item_id,
                     result_item_id=row.result_item_id, graph_id=job.graph_id if job else None)


@router.post("/internal/voice/sessions/{session_id}/finalize", response_model=Finalized, include_in_schema=False)
async def finalize_session(
    session_id: str,
    body: Finalize,
    request: Request,
    service: models.ServiceAccount = Depends(require_service(Action.RUN_VOICE_SESSION)),
    session: AsyncSession = Depends(get_session),
    clock: Clock = Depends(clock),
):
    """Save the session's ClinicalText and complete the session, in one transaction (200).

    The item gets the session's encounter_id (an item naming another encounter is 422 `wrong_encounter`).
    Under the patient's lock: the item is checked, saved with its compile job, audit entry and
    `item_added` event, and the session moves active or extracting -> completed with its audit entry, usage
    row, event and `delete_room`. A replay of the same item (same id and content, time stamps aside)
    returns the committed result; a different item is 409."""
    permissions.check_item(service, body.item)  # items:voice, and only a ClinicalText
    found = await session.get(models.VoiceSessionRow, session_id)
    if found is None:
        raise not_found("voice session", session_id)
    await store.lock_patient(session, found.patient_id)  # before the session row, as add_item_row does it
    row, now = await _locked(session, session_id, clock, patient_id=found.patient_id)
    _check_claim(row, body.generation, service)
    _check_result_item(row, body.item)
    digest = content_hash(body.item)

    if row.status == Status.COMPLETED:
        saved = await session.get(models.DataItem, row.result_item_id)
        if row.result_item_id == body.item.item_id and saved is not None and saved.request_hash == digest:
            return await _finalized(session, row)
        raise ApiError(409, f"session {session_id!r} is already completed with a different item", "bad_transition")
    if row.status not in FINALIZE_FROM:
        raise ApiError(409, f"session {session_id!r} is {row.status}; only an active or extracting session can be "
                       "finalized", "bad_transition")
    if await session.get(models.DataItem, body.item.item_id) is not None:
        raise ApiError(409, f"item_id {body.item.item_id!r} is already used by a different item", "id_conflict")

    # A live source: the server sets available_at, stamped under the patient's lock like any item (so seq,
    # available_at and commit order agree), and every contract rule is checked again. The session's encounter
    # is stamped too, so the intake lands in the same graph as the visit's other items.
    stamp = store.now()
    try:
        item = store.ITEM.validate_python(store.ITEM.dump_python(body.item, mode="json")
                                          | {"available_at": stamp, "encounter_id": row.encounter_id})
    except ValidationError as e:
        raise ApiError(422, f"item: {e.errors()[0]['msg']}", "validation_error") from None
    item_row = await store.add_item_row(session, item, request_hash=digest, author_id=None,
                                        author_service_id=service.service_id, created_at=stamp)
    store.audit(session, actor_id=service.service_id, action="item_added", patient_id=row.patient_id,
                target_id=item.item_id, data_type=str(item.data_type), session_id=row.session_id,
                **store.actor_detail(service))
    await session.flush()  # the item before the job and the session that point to it
    pending_jobs = await jobs.enqueue_for_item(session, item, seq=item_row.seq, created_at=stamp)
    job = pending_jobs[0] if pending_jobs else None
    encounter = await session.get(models.Encounter, row.encounter_id) if row.encounter_id is not None else None
    changed = (
        encounter is not None
        and encounter.patient_id == row.patient_id
        and await reconcile_encounter(session, encounter.encounter_id, emit=False)
    )
    await events.item_added(session, item)
    row.result_item_id = item.item_id
    await lifecycle.change(session, row, Status.COMPLETED, now, service, body.usage)
    if changed:
        await events.workflow_updated(session, patient_id=row.patient_id)
    await session.commit()
    if job is not None:
        await fire(request.app.state.compile_trigger, row.patient_id, item.item_id)  # only a wake-up hint
    _wake_voice_loop(request)
    return Finalized(session_id=row.session_id, status=row.status, item_id=item.item_id,
                     result_item_id=item.item_id, graph_id=job.graph_id if job else None)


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
    n, sessions, audio, asr, tin, tout, tts, *per_event = (
        await session.execute(
            select(
                func.count(), func.count(distinct(u.session_id)),
                *(func.coalesce(func.sum(c), 0) for c in (u.audio_seconds, u.asr_seconds, u.llm_tokens_in,
                                                          u.llm_tokens_out, u.tts_characters)),
                *(func.count().filter(u.event == k) for k in USAGE_EVENTS),
            ).where(*where)
        )
    ).one()
    return UsageLog(
        rows=[UsageRow.model_validate(r) for r in rows],
        totals=UsageTotals(
            rows=n, sessions=sessions, events=dict(zip(USAGE_EVENTS, per_event, strict=True)),
            audio_seconds=audio, asr_seconds=asr, llm_tokens_in=tin, llm_tokens_out=tout, tts_characters=tts,
        ),
    )
