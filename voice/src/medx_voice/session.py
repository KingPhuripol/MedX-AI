"""One voice session, start to finish, independent of LiveKit (the worker plugs in a `JobHandle`).

`run_job` is the order of a job (DESIGN.md C7, docs/api/README.md). **Nothing session-wide happens before the
claim**: no track subscription, no ASR, no status change, no room deletion.

1. **Read and authorize.** The session record comes from the backend (`read_session`); dispatch metadata only
   names the session. The record must be this room's, `active`, not expired, and name the patient speaker
   (`policy.authorize`). A local_only session also needs its LiveKit and backend URLs on
   MEDX_VOICE_LOCAL_ONLY_ALLOWLIST (`policy.check_local_only_egress`). Otherwise the job disconnects without
   touching anything.
2. **Claim.** `claim` returns the lease generation that every later write carries. A losing duplicate
   (`AlreadyClaimed`) disconnects itself and touches nothing: not the room, not the session.
3. **Join.** Only now does the job connect, subscribe to the named speaker's audio (or typed answers) and start
   the ASR. If the STT can't serve the session, it reports `failed` (`stt_unavailable`) and closes the room.
4. **Expiry.** The backend refuses changes to an `active` session after `expires_at`, and LiveKit does not end
   a call at the token's `exp`. So the conversation stops `expiry_margin_s` before `expires_at`, leaving time
   to report `extracting` (which never expires). If `expires_at` passes anyway, the room is closed and the job
   ends without a result; the backend marks the session `expired`.
5. **Conversation.** Rules-first dialogue (intake.py), bounded by `max_turns` and the time budget. When the
   budget cancels a turn, finished speech the transport still holds is drained into the transcript; a cut-off
   partial is kept marked `[partial]`, never as ordinary speech. A patient who leaves gets `rejoin_grace_s`.
6. **Extracting.** `extracting` is reported, the closing line is said and the worker stops listening (the STT
   task is cancelled and awaited). The agent stays in the room: deleting it would end the LiveKit job (LiveKit
   Agents 1.8.11 gives the entrypoint about 15 s after the room disconnects), long before extraction is done.
7. **Finalize.** Extraction through the Gateway, bounded by the backend's `extracting_deadline` (read from the
   session record) minus `extraction_save_reserve_s` for the save. If that runs out, or the Gateway fails, the
   transcript is saved with every field empty and flagged (`extraction_failed`, plus `extraction_timeout` for a
   timeout). Then one atomic `finalize` (save the ClinicalText in the session's encounter, enqueue the graph,
   complete the session). Safe to repeat: the item is built once and resent unchanged, and `finalize` is
   idempotent on the backend.
8. **Close the room.** Only after finalize (or on any other end), so the call ends and the patient's token
   can't bring the room back (livekit-server runs with room auto-create off).

A session with no patient speech at all ends `failed`, with a code. Logs hold codes and types, never text.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol

from medx_contracts.common import Source, SourceKind
from medx_contracts.data import ClinicalText, Speaker, TextKind

from .backend_client import (
    AlreadyClaimed,
    BackendError,
    SessionBackend,
    SessionConflict,
    Usage,
    item_id_for,
    safe_code,
)
from .config import VoiceSettings
from .correction import Corrected, correct, to_contract
from .intake import (
    CLOSING,
    GREETING,
    TIME_UP,
    Dialogue,
    IntakeResult,
    Said,
    StructuredGateway,
    extract,
    failed_fields,
    suggest_next,
)
from .policy import DispatchError, SessionRecord, authorize, check_local_only_egress
from .terms import normalize_keeping_original
from .tts import Line

log = logging.getLogger("medx_voice.session")


def _with_corrections(result: IntakeResult, corrected: Corrected) -> IntakeResult:
    """The result with the ASR corrections in its IntakeFields (kept even if extraction failed), the correction
    call's ids, and its tokens added to the usage."""
    def plus(a: int | None, b: int | None) -> int | None:
        return None if a is None and b is None else (a or 0) + (b or 0)
    fields = result.fields
    if corrected.corrections:
        fields = fields.model_copy(update={"asr_corrections": to_contract(corrected.corrections)})
    return replace(result, fields=fields, call_ids=[*corrected.call_ids, *result.call_ids],
                   tokens_in=plus(corrected.tokens_in, result.tokens_in),
                   tokens_out=plus(corrected.tokens_out, result.tokens_out), model=result.model or corrected.model)

CLOSE_LINE_TIMEOUT_S = 8.0
SUGGEST_TIMEOUT_S = 3.0
EXTRACTING_CHECK_TIMEOUT_S = 30.0
DEADLINE_READ_TIMEOUT_S = 10.0
EXTRACTION_TIMEOUT = "extraction_timeout"
"""Added to `missing_fields` (next to `extraction_failed`) when extraction ran out of time."""


@dataclass(frozen=True)
class Heard:
    """What the patient said in one turn, as the ASR gave it (not normalised yet).

    `final`: finished speech (final transcripts). `partial`: an unfinished tail the ASR had not finalised when
    the turn was cut (timeout, deadline, disconnect). A partial is never treated as ordinary speech."""

    final: str = ""
    partial: str = ""

    def __bool__(self) -> bool:
        return bool(self.final.strip() or self.partial.strip())


class PatientLeft(Exception):
    """The patient left the room. `heard` is what the STT had of the unfinished turn."""

    def __init__(self, heard: Heard | None = None) -> None:
        super().__init__("patient left the room")
        self.heard = heard or Heard()


class StartError(RuntimeError):
    """The job could not start after the claim (e.g. the STT may not serve this session). `code` is reported."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Transport(Protocol):
    """What a session needs from the room. `worker.LiveKitTransport` is the real one; tests use fakes."""

    audio_seconds: float
    asr_seconds: float
    asr_model: str | None
    tts_characters: int
    tts_model: str | None

    async def wait_for_patient(self, timeout: float) -> bool: ...

    async def speak(self, line: Line) -> None:
        """Say the line (audio if any engine can, and always as a transcript data message)."""
        ...

    async def listen(self, timeout: float) -> Heard | None:
        """The patient's next turn; None if nothing at all was said within `timeout`. At the timeout, finished
        speech is `final` and the unfinished tail is `partial`. Raises PatientLeft if the patient leaves."""
        ...

    def drain(self) -> Heard | None:
        """Everything heard but not yet returned by `listen` (queued turns, finals, the partial). Clears it."""
        ...

    async def wait_rejoin(self, timeout: float) -> bool: ...

    def patient_present(self) -> bool: ...

    async def stop_listening(self) -> None:
        """Stop taking the patient's audio and typed answers: the STT task is cancelled and awaited. Idempotent."""
        ...

    async def close_room(self) -> None:
        """Stop listening and delete the room (the call ends for everyone). Idempotent."""
        ...


class JobHandle(Protocol):
    """The LiveKit job as `run_job` sees it. `worker.LiveKitJob` is the real one; tests use fakes."""

    livekit_urls: tuple[str, ...]
    """Every LiveKit URL this job would send session data to (the room connection and the server API).
    Empty when unknown, which a local_only session refuses."""

    async def connect(self, record: SessionRecord) -> Transport:
        """Join the room and listen to `record.speaker_identity` only. Raises StartError(code)."""
        ...

    async def delete_room(self) -> None: ...

    def shutdown(self, reason: str) -> None:
        """Disconnect this job."""
        ...


class Outcome(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    EXPIRED = "expired"
    REFUSED = "refused"
    """The record did not authorize this job (wrong room, not active, expired, no speaker). Nothing touched."""
    DUPLICATE = "duplicate"
    """Another job holds the session's lease; this one exited without touching it."""
    CONFLICT = "conflict"
    """The backend says the session moved on without us (lease lost, expired or failed meanwhile)."""


def utc_now() -> datetime:
    return datetime.now(UTC)


async def run_job(session_id: str, room_name: str, worker_id: str, settings: VoiceSettings,
                  backend: SessionBackend, job: JobHandle, gateway: StructuredGateway | None, *,
                  backend_url: str | None = None, clock: Callable[[], datetime] = utc_now) -> Outcome:
    """Read, authorize, claim, then (and only then) join and run the session. See the module docstring.

    `backend_url` is the backend base URL the `backend` client writes to (default `settings.backend_url`). For a
    `local_only` session it and every URL in `job.livekit_urls` must be on `MEDX_VOICE_LOCAL_ONLY_ALLOWLIST`;
    otherwise the job exits before the claim, without joining or touching the session."""
    try:
        record = await backend.read_session(session_id)
        authorize(record, session_id, room_name, settings.room_prefix, clock())
        # local_only audio and text may only go to LiveKit and backend URLs we control (fail closed).
        check_local_only_egress(record, livekit_urls=job.livekit_urls,
                                backend_url=backend_url if backend_url is not None else settings.backend_url,
                                allowlist=settings.local_only_allowlist)
    except DispatchError as e:
        log.warning("job for %s refused: %s", session_id, safe_code(e.code))
        job.shutdown(Outcome.REFUSED)
        return Outcome.REFUSED
    except BackendError as e:
        log.warning("job for %s refused: read_session %s %s", session_id, e.status, safe_code(e.code) or "")
        job.shutdown(Outcome.REFUSED)
        return Outcome.REFUSED
    try:
        generation = await backend.claim(session_id, worker_id)
    except AlreadyClaimed:
        log.info("session %s is claimed by another worker; this job exits", session_id)
        job.shutdown(Outcome.DUPLICATE)
        return Outcome.DUPLICATE
    except BackendError as e:
        log.warning("claim for %s failed: %s %s", session_id, e.status, safe_code(e.code) or "")
        job.shutdown(Outcome.REFUSED)
        return Outcome.REFUSED

    try:
        transport = await job.connect(record)
    except Exception as e:  # noqa: BLE001 - we hold the lease: report, close the room, end the job
        code = e.code if isinstance(e, StartError) else "worker_start_error"
        log.error("session %s could not start: %s (%s)", session_id, code, type(e).__name__)
        try:
            await backend.fail(session_id, generation, code)
        except BackendError as be:
            log.error("could not report failure for %s: %s %s", session_id, be.status, safe_code(be.code) or "")
        try:
            await job.delete_room()
        except Exception as de:  # noqa: BLE001 - best effort
            log.warning("closing the room for %s failed: %s", session_id, type(de).__name__)
        job.shutdown(Outcome.FAILED)
        return Outcome.FAILED
    outcome = await IntakeSession(record, settings, transport, backend, gateway, generation, clock=clock).run()
    job.shutdown(outcome)
    return outcome


@dataclass
class _Final:
    item: ClinicalText
    result: IntakeResult


@dataclass
class IntakeSession:
    """One claimed session. Built only after the claim, so it owns the room and writes with `generation`."""

    info: SessionRecord
    settings: VoiceSettings
    transport: Transport
    backend: SessionBackend
    gateway: StructuredGateway | None
    generation: int
    clock: Callable[[], datetime] = utc_now

    said: list[Said] = field(default_factory=list)
    dialogue: Dialogue = field(init=False)
    outcome: Outcome | None = None
    extracting_reported: bool = False
    _extracting_sent: bool = False
    _t0: float = 0.0
    _room_closed: bool = False
    _extracting_at: datetime | None = None
    _deadline: datetime | None = None
    """The backend's extracting_deadline, once read."""
    _final: _Final | None = None
    _final_outcome: Outcome | None = None
    _final_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def __post_init__(self) -> None:
        self.dialogue = Dialogue(max_turns=self.settings.max_turns)

    # ------------------------------------------------------------ helpers

    @property
    def utterances(self) -> list:
        return [s.utterance() for s in self.said]

    def _seconds_left(self) -> float:
        return (self.info.expires_at - self.clock()).total_seconds()

    def _elapsed(self) -> float:
        return max(asyncio.get_running_loop().time() - self._t0, 0.0)

    def _add_agent(self, line: Line, start: float) -> None:
        self.said.append(Said(Speaker.AGENT, line.text, start_s=start, end_s=self._elapsed()))

    def _add_patient(self, raw: str, start: float | None, *, partial: bool = False) -> None:
        text, original = normalize_keeping_original(raw)
        if text:
            self.said.append(Said(Speaker.PATIENT, text, asr_text=original, slot=self.dialogue.current,
                                  partial=partial, start_s=start, end_s=self._elapsed()))

    def _record(self, heard: Heard | None, start: float | None) -> None:
        """Add what was heard to the transcript (a partial marked as such) and feed the dialogue."""
        heard = heard or Heard()
        final, partial = heard.final.strip(), heard.partial.strip()
        if final:
            self._add_patient(final, start)
        if partial:
            self._add_patient(partial, start, partial=True)
        if final:
            self.dialogue.record(normalize_keeping_original(final)[0])
        elif partial:
            self.dialogue.record(normalize_keeping_original(partial)[0], partial=True)
        else:
            self.dialogue.record(None)

    def _patient_spoke(self) -> bool:
        return any(s.speaker is Speaker.PATIENT for s in self.said)

    async def _say(self, line: Line) -> None:
        start = self._elapsed()
        await self.transport.speak(line)
        self._add_agent(line, start)

    async def _close_room(self) -> None:
        if self._room_closed:
            return
        self._room_closed = True
        try:
            await self.transport.close_room()
        except Exception as e:  # noqa: BLE001 - closing is best effort; the job ends either way
            log.warning("closing the room for %s failed: %s", self.info.session_id, type(e).__name__)

    def _usage(self) -> Usage:
        t = self.transport
        return Usage(audio_seconds=t.audio_seconds, asr_seconds=t.asr_seconds, asr_model=t.asr_model,
                     tts_characters=t.tts_characters or None, tts_model=t.tts_model)

    async def _extracting_confirmed(self) -> bool:
        """After an `extracting` call whose outcome is unknown (response lost, cut off at expires_at): re-read the
        session. True only if the backend says `extracting` and the lease generation is still ours."""
        try:
            async with asyncio.timeout(EXTRACTING_CHECK_TIMEOUT_S):
                record = await self.backend.read_session(self.info.session_id)
        except (TimeoutError, BackendError) as e:
            log.warning("session %s: could not re-read after extracting: %s %s", self.info.session_id,
                        type(e).__name__, safe_code(getattr(e, "code", None)) or "")
            return False
        ours = record.status == "extracting" and record.generation == self.generation
        log.info("session %s: extracting %s on re-read", self.info.session_id, "confirmed" if ours else "not ours")
        if ours:
            self._deadline = record.extracting_deadline
        return ours

    async def _read_deadline(self) -> datetime | None:
        """The backend's extracting_deadline, from the session record. None if it can't be read."""
        try:
            async with asyncio.timeout(DEADLINE_READ_TIMEOUT_S):
                record = await self.backend.read_session(self.info.session_id)
        except (TimeoutError, BackendError) as e:
            log.warning("session %s: could not read the extracting deadline: %s %s", self.info.session_id,
                        type(e).__name__, safe_code(getattr(e, "code", None)) or "")
            return None
        return record.extracting_deadline

    async def _extraction_budget(self) -> float:
        """Seconds extraction may take: the backend's deadline minus the reserve for the save. Without a readable
        deadline, `extraction_fallback_s` from when `extracting` was reported (or from now)."""
        if self._deadline is None and self.extracting_reported:
            self._deadline = await self._read_deadline()
        deadline = self._deadline
        if deadline is None:
            deadline = (self._extracting_at or self.clock()) + timedelta(seconds=self.settings.extraction_fallback_s)
        return (deadline - self.clock()).total_seconds() - self.settings.extraction_save_reserve_s

    async def _fail(self, code: str) -> Outcome:
        if self._seconds_left() <= 0 and not self.extracting_reported:
            return Outcome.EXPIRED
        try:
            await self.backend.fail(self.info.session_id, self.generation, code, usage=self._usage())
        except SessionConflict:
            return Outcome.CONFLICT
        except BackendError as e:
            log.error("could not report failure for %s: %s %s", self.info.session_id, e.status,
                      safe_code(e.code) or "")
        except Exception as e:  # noqa: BLE001 - reporting is best effort; the type only
            log.error("could not report failure for %s: %s", self.info.session_id, type(e).__name__)
        return Outcome.FAILED

    # ------------------------------------------------------------ the run

    async def run(self) -> Outcome:
        self._t0 = asyncio.get_running_loop().time()
        try:
            self.outcome = await self._run()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - the type only: a traceback could carry transcript text
            log.error("session %s crashed: %s", self.info.session_id, type(e).__name__)
            self.outcome = await self._fail("worker_error")
        finally:
            await self._close_room()
        log.info("session %s ended: %s", self.info.session_id, self.outcome)
        return self.outcome

    async def _run(self) -> Outcome:
        if self._seconds_left() <= 0:
            return Outcome.EXPIRED
        # Everything up to `extracting` must finish before expires_at.
        try:
            async with asyncio.timeout(self._seconds_left()):
                reason = await self._conversation()
                if reason == "no_patient":
                    return await self._fail("patient_not_joined")
                if not self._patient_spoke():
                    return await self._fail("patient_left_silent" if reason == "left" else "no_patient_speech")
                if self._seconds_left() <= 0:
                    return Outcome.EXPIRED
                self._extracting_sent = True
                try:
                    await self.backend.extracting(self.info.session_id, self.generation, usage=self._usage())
                except SessionConflict:
                    if not await self._extracting_confirmed():
                        return Outcome.CONFLICT
                except BackendError:
                    if not await self._extracting_confirmed():
                        raise
                self.extracting_reported = True
                self._extracting_at = self.clock()
        except TimeoutError:
            # The `extracting` call may have committed with its response lost when expires_at cut it off. Ask the
            # backend before discarding the transcript.
            if not self.extracting_reported and self._extracting_sent and await self._extracting_confirmed():
                self.extracting_reported = True
                self._extracting_at = self.clock()
            if not self.extracting_reported:
                log.info("session %s reached expires_at; closing the room", self.info.session_id)
                return Outcome.EXPIRED

        # extracting doesn't expire (only its deadline): say goodbye and stop listening, but stay in the room while
        # extraction and the save run. Deleting the room now would end the LiveKit job about 15 s later. `run`
        # closes the room once finalize is done.
        if self.transport.patient_present() and reason != "time":
            try:
                async with asyncio.timeout(CLOSE_LINE_TIMEOUT_S):
                    await self._say(CLOSING)
            except (TimeoutError, PatientLeft):
                pass
        await self._stop_listening()
        return await self.finalize()

    async def _stop_listening(self) -> None:
        try:
            await self.transport.stop_listening()
        except Exception as e:  # noqa: BLE001 - the transcript is already complete; carry on to finalize
            log.warning("stopping the STT for %s failed: %s", self.info.session_id, type(e).__name__)

    async def _conversation(self) -> str:
        """Run the dialogue. Returns why it ended: done, max_turns, time, left or no_patient."""
        budget = min(self.settings.time_budget_s, self._seconds_left() - self.settings.expiry_margin_s)
        if budget <= 0:
            return "time"
        loop = asyncio.get_running_loop()
        deadline = loop.time() + budget
        if not await self.transport.wait_for_patient(min(self.settings.join_timeout_s, budget)):
            return "no_patient"
        try:
            async with asyncio.timeout_at(deadline):
                await self._say(GREETING)
                return await self._turns()
        except TimeoutError:
            # The deadline cancelled a turn: keep what the transport already heard (finals, and a marked partial).
            heard = self.transport.drain()
            if heard:
                self._record(heard, None)
            if self.transport.patient_present():
                try:
                    async with asyncio.timeout(CLOSE_LINE_TIMEOUT_S):
                        await self._say(TIME_UP)
                except (TimeoutError, PatientLeft):
                    pass
            return "time"
        except PatientLeft:
            return "left"

    async def _turns(self) -> str:
        while True:
            suggestion = None
            if self.settings.question_help and self.gateway is not None and self.dialogue.current is None:
                try:
                    async with asyncio.timeout(SUGGEST_TIMEOUT_S):
                        suggestion = await suggest_next(self.gateway, self.settings.extraction_provider,
                                                        self.said, self.dialogue.remaining(),
                                                        policy=self.info.data_policy,
                                                        session_id=self.info.session_id)
                except TimeoutError:
                    suggestion = None
            line = self.dialogue.next_question(suggestion)
            if line is None:
                return "done" if not self.dialogue.remaining() else "max_turns"
            try:
                await self._say(line)
                start = self._elapsed()
                heard = await self.transport.listen(self.settings.turn_timeout_s)
            except PatientLeft as left:
                self._record(left.heard, self._elapsed())
                if not await self.transport.wait_rejoin(self.settings.rejoin_grace_s):
                    raise
                continue  # back again: the unanswered question is asked again (or re-asked)
            self._record(heard, start)

    # ------------------------------------------------------------ finalize (safe to repeat)

    def _build(self, result: IntakeResult) -> _Final:
        item = ClinicalText(
            item_id=item_id_for(self.info.session_id),
            patient_id=self.info.patient_id,
            available_at=self.clock(),  # the backend replaces it with the receipt time (live entry)
            encounter_id=self.info.encounter_id,  # the backend stamps the session's encounter too
            source=Source(kind=SourceKind.VOICE_AGENT, record_id=self.info.session_id),
            data_policy=self.info.data_policy,  # explicit: a local_only session must not default to external_allowed
            kind=TextKind.INTAKE_CONVERSATION,
            language=self.info.language,
            text="\n".join(s.line() for s in self.said),
            utterances=self.utterances,
            extracted=result.fields,
        )
        return _Final(item=item, result=result)

    async def _extract(self) -> IntakeResult:
        """Extraction within the backend's deadline. Out of time: every field empty and flagged, transcript kept."""
        if self.gateway is None:
            return IntakeResult(failed_fields("no_gateway"), False, {})
        budget = await self._extraction_budget()
        failed = failed_fields()
        timed_out = failed.model_copy(update={"missing_fields": [*failed.missing_fields, EXTRACTION_TIMEOUT]})
        if budget <= 0:
            log.warning("session %s: %s before it started; saving the transcript", self.info.session_id,
                        EXTRACTION_TIMEOUT)
            return IntakeResult(timed_out, False, {})
        deadline = asyncio.get_running_loop().time() + budget
        corrected = await self._correct(budget)
        extracted: list[IntakeResult] = []  # the fail-closed result once extraction is in (intake.extract)
        task = asyncio.create_task(extract(
            self.gateway, self.settings.extraction_provider, corrected.said, policy=self.info.data_policy,
            session_id=self.info.session_id, unanswered=self.dialogue.unanswered_slots(), language=self.info.language,
            check_provider=self.settings.meaning_check_provider, deadline=deadline, fallback=extracted))
        loop = asyncio.get_running_loop()
        done, _ = await asyncio.wait({task}, timeout=max(0.0, deadline - loop.time()))
        if task in done:
            return _with_corrections(task.result(), corrected)
        # Out of time. Cancel without waiting: the Gateway's shielded cleanup (call log) may take longer, and the
        # save must not wait for it. The task finishes on its own; its outcome is consumed so nothing is logged
        # as unretrieved.
        task.cancel()
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        if extracted:
            log.warning("session %s: the meaning check ran out of time; nothing affirmed", self.info.session_id)
            return _with_corrections(extracted[0], corrected)
        log.warning("session %s: %s after %.0f s; saving the transcript", self.info.session_id,
                    EXTRACTION_TIMEOUT, budget)
        return _with_corrections(IntakeResult(timed_out, False, {}), corrected)

    async def _correct(self, budget: float) -> Corrected:
        """ASR correction (correction.py) before extraction, only when an ASR was used, within
        min(`asr_correction_max_s`, `asr_correction_share` of the extraction budget). It returns a corrected copy
        for extraction only: `self.said`, and so the saved transcript and utterances Red-flag reads, stay as heard.
        Out of time or failed, extraction reads the transcript as heard."""
        as_heard = Corrected(self.said, [], [])
        if not self.settings.asr_correction or self.settings.stt == "text" or self.gateway is None:
            return as_heard
        limit = min(self.settings.asr_correction_max_s, budget * self.settings.asr_correction_share)
        try:
            async with asyncio.timeout(limit):
                return await correct(self.gateway, self.settings.extraction_provider, self.said,
                                     policy=self.info.data_policy, session_id=self.info.session_id)
        except TimeoutError:
            log.warning("session %s: asr correction ran out of time; extracting from the transcript as heard",
                        self.info.session_id)
            return as_heard

    async def finalize(self) -> Outcome:
        """Extract, then one atomic finalize on the backend. Repeating it is safe and does nothing new."""
        async with self._final_lock:
            if self._final_outcome is not None:
                return self._final_outcome
            if self._final is None:
                self._final = self._build(await self._extract())
            final = self._final
            usage = Usage(llm_tokens_in=final.result.tokens_in, llm_tokens_out=final.result.tokens_out,
                          llm_model=final.result.model)
            try:
                await self.backend.finalize(self.info.session_id, self.generation, final.item, usage=usage)
            except SessionConflict as e:
                log.warning("session %s: finalize refused (%s); leaving it", self.info.session_id,
                            safe_code(e.code) or "409")
                self._final_outcome = Outcome.CONFLICT
                return self._final_outcome
            self._final_outcome = Outcome.COMPLETED
            return self._final_outcome
