"""What one voice session is, and where its audio and text may go (DESIGN.md C7, C9; AGENTS.md hard rule 1).

**Where the session comes from.** The dispatch metadata carries only the session id (`DispatchInfo`). Everything
else the worker acts on (patient, data policy, expiry, room, the patient speaker's identity) comes from the
backend's token-free session record (`SessionRecord`, `backend_client.SessionBackend.read_session`). Any other
field in the dispatch metadata is ignored, so a forged or stale dispatch can't widen a session's policy.

**Authorization** (`authorize`) runs before the claim and before any side effect: the record must be this
session's, the job's room must be the record's room, the session must still be `active` and not expired,
and the record must name the patient speaker. No speaker identity means the worker refuses to start rather
than taking whoever joins first.

**The data-policy rule.** Paxa (or any network service not on the local-only allowlist) is used only when the
session's policy is `external_allowed` (synthetic role-play). A record without a policy counts as `local_only`.
"""

from __future__ import annotations

import json
from datetime import datetime

from medx_contracts.common import DataPolicy
from medx_gateway.registry import base_url_allowed
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, field_validator

SESSION_ID_PATTERN = r"^vs-[A-Za-z0-9_-]{1,64}$"


class DispatchError(ValueError):
    """The dispatch or the session record does not allow this job to run. `code` is safe to log."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ExternalNotAllowed(PermissionError):
    """An external service was about to receive data from a local_only session."""


class DispatchInfo(BaseModel):
    """The dispatch metadata: the session id only. Other keys are ignored on purpose."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    session_id: str = Field(pattern=SESSION_ID_PATTERN)


class SessionRecord(BaseModel):
    """The backend's token-free session record (`read_session`). The only source of patient, policy and expiry."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    session_id: str = Field(pattern=SESSION_ID_PATTERN)
    patient_id: str = Field(min_length=1, max_length=128)
    expires_at: AwareDatetime
    room: str = Field(min_length=1, max_length=256)
    speaker_identity: str | None = Field(default=None, max_length=256)
    """The LiveKit identity of the patient speaker. Audio and typed answers are taken from this identity only."""
    language: str = Field(default="th", max_length=32)
    data_policy: DataPolicy = DataPolicy.LOCAL_ONLY
    """Missing or null means local_only: no external service gets anything from this session."""
    status: str = "active"
    generation: int | None = None
    """The current lease generation (None before any claim, or if the backend leaves it out)."""
    extracting_deadline: AwareDatetime | None = None
    """Set by the backend on `extracting`; the session fails `extracting_timeout` after it."""
    encounter_id: str | None = Field(default=None, max_length=64)
    """The patient's encounter when the session was created. The intake is saved in it."""

    @field_validator("data_policy", mode="before")
    @classmethod
    def _default_local_only(cls, v: object) -> object:
        return DataPolicy.LOCAL_ONLY if v is None else v

    @field_validator("speaker_identity", mode="before")
    @classmethod
    def _blank_is_none(cls, v: object) -> object:
        return None if isinstance(v, str) and not v.strip() else v

    def room_for(self, prefix: str) -> str:
        return f"{prefix}{self.session_id}"

    @property
    def external_allowed(self) -> bool:
        return self.data_policy is DataPolicy.EXTERNAL_ALLOWED


def parse_dispatch(metadata: str | None, room_name: str, prefix: str) -> DispatchInfo:
    """The session id named in the dispatch. Raises DispatchError unless the job's room is that session's room."""
    if not metadata:
        raise DispatchError("dispatch_no_metadata")
    try:
        info = DispatchInfo.model_validate(json.loads(metadata))
    except (json.JSONDecodeError, ValidationError, TypeError):
        raise DispatchError("dispatch_bad_metadata") from None
    if room_name != f"{prefix}{info.session_id}":
        raise DispatchError("dispatch_wrong_room")
    return info


def authorize(record: SessionRecord, session_id: str, room_name: str, prefix: str, now: datetime) -> None:
    """Refuse (DispatchError) unless this job may run this session. Called before the claim; no side effects."""
    if record.session_id != session_id:
        raise DispatchError("record_wrong_session")
    if room_name != record.room or room_name != record.room_for(prefix):
        raise DispatchError("record_wrong_room")
    if record.status != "active":
        raise DispatchError("session_not_active")
    if record.expires_at <= now:
        raise DispatchError("session_expired")
    if record.speaker_identity is None:
        raise DispatchError("no_speaker_identity")


def require_external(policy: DataPolicy, service: str) -> None:
    """Raise ExternalNotAllowed unless the session's data may go to an external service."""
    if policy is not DataPolicy.EXTERNAL_ALLOWED:
        raise ExternalNotAllowed(f"refused: {service} is external and this session is {policy}")


def check_local_only_egress(record: SessionRecord, *, livekit_urls: tuple[str, ...] | list[str], backend_url: str | None,
                            allowlist: list[str] | tuple[str, ...]) -> None:
    """Refuse (DispatchError) a local_only session unless every LiveKit URL the job uses and the backend base URL
    are on MEDX_VOICE_LOCAL_ONLY_ALLOWLIST. The room carries the patient's audio and the backend gets the
    transcript, so a hosted LiveKit (e.g. LiveKit Cloud) or an unknown backend must never see them. No URL known,
    or an empty allowlist, refuses (fail closed). Called before the claim; no side effects."""
    if record.data_policy is DataPolicy.EXTERNAL_ALLOWED:
        return
    allowed = list(allowlist)
    if not livekit_urls or not all(base_url_allowed(u, allowed) for u in livekit_urls):
        raise DispatchError("livekit_url_not_allowlisted")
    if not backend_url or not base_url_allowed(backend_url, allowed):
        raise DispatchError("backend_url_not_allowlisted")
