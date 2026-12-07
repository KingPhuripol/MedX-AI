"""The LiveKit Agents worker (S1-R33).

Explicit dispatch: the worker registers under `MEDX_VOICE_AGENT_NAME` (default `medx-intake`), so LiveKit only
gives it jobs that were dispatched to that name (`CreateAgentDispatch`), never every new room. The dispatch
metadata carries only the session id (`{"session_id": "vs-..."}`); everything else comes from the backend.

- `request`: accepts a job only if its metadata names a session and the room is that session's room
  (`medx-voice-<session_id>`). Anything else is rejected. No backend call, no side effect.
- `entrypoint`: runs `session.run_job`: read the session record, authorize, claim the lease, and only then
  connect, subscribe to the named patient speaker's audio (`speaker_identity`) and start the ASR.
- `main`: checks the configured STT can work at all (and the LiveKit settings) before registering, so a
  missing backend fails at startup, not on the first call.
- `options`: one warm job process by default (`MEDX_VOICE_NUM_IDLE_PROCESSES`; each one loads Typhoon in
  `prewarm`) and at most `MEDX_VOICE_MAX_JOBS` sessions at once (the load LiveKit sees is jobs / max_jobs).

Run: `uv run medx-voice dev` (local) or `uv run medx-voice start` (production mode). See voice/README.md.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import os
import sys
from collections import deque
from collections.abc import AsyncIterator

from livekit import rtc
from livekit.agents import AutoSubscribe, JobContext, JobProcess, JobRequest, WorkerOptions, cli
from medx_gateway import Gateway

from .backend_client import BackendClient
from .config import NEMO_STT, LiveKitSettings, VoiceSettings, nemo_model
from .paxa import PaxaClient, PaxaUrlRefused
from .policy import DispatchError, SessionRecord, parse_dispatch
from .session import Heard, PatientLeft, StartError, Transport, run_job
from .speech import (
    SAMPLE_RATE,
    ChunkedSTT,
    SpeechToText,
    SttUnavailable,
    TypedInput,
    TyphoonTranscriber,
    check_stt_ready,
    make_stt,
)
from .tts import OUT_RATE, Line, Speaker, make_tts

log = logging.getLogger("medx_voice.worker")

TOPIC = "medx.transcript"
"""Data messages for the dashboard: the agent's lines, the patient's partials and finals."""
PATIENT_TEXT_TOPIC = "medx.patient_text"
"""Typed answers from the patient speaker (`MEDX_VOICE_STT=text`)."""
ATTR_SESSION = "medx.session_id"
MAX_TYPED_CHARS = 2000

_KIND_STANDARD = rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD


# ---------------------------------------------------------------- dispatch


def check_dispatch(metadata: str | None, room_name: str, settings: VoiceSettings) -> str:
    """The session id this job is for. Raises DispatchError for a wrong room or bad metadata."""
    return parse_dispatch(metadata, room_name, settings.room_prefix).session_id


async def request(req: JobRequest) -> None:
    settings = VoiceSettings()
    try:
        session_id = check_dispatch(req.job.metadata, req.room.name, settings)
    except DispatchError as e:
        log.warning("rejecting job %s: %s", req.id, e.code)
        await req.reject()
        return
    await req.accept(name="MedX intake", identity=worker_identity(req.id), attributes={ATTR_SESSION: session_id})


def worker_identity(job_id: str) -> str:
    return f"medx-agent-{job_id}"


# ---------------------------------------------------------------- transport


class LiveKitTransport:
    """The room as the session sees it: the one named patient speaker, audio in and out, data messages.

    Audio (or typed answers) is taken from `speaker_identity` only. Nothing is subscribed automatically: the
    job connects with `SUBSCRIBE_NONE`, and exactly one publication is subscribed after the claim: the speaker's
    microphone (an audio track with source `microphone`; screen-share audio or a second track is ignored). If
    that publication goes away (unpublished, or the patient left), the next microphone they publish is taken.
    Any other participant is ignored.

    `stop_listening` cancels the STT task and awaits it; `aclose` (also a job shutdown callback) stops
    listening, clears queued agent audio and closes the AudioSource. Both are idempotent."""

    def __init__(self, ctx: JobContext, info: SessionRecord, settings: VoiceSettings, stt: SpeechToText,
                 speaker: Speaker, speaker_identity: str) -> None:
        self.ctx = ctx
        self.room = ctx.room
        self.info = info
        self.settings = settings
        self.stt = stt
        self.speaker = speaker
        self.speaker_identity = speaker_identity
        self.audio_seconds = 0.0
        self.asr_model: str | None = stt.name
        self.tts_model: str | None = None
        self._joined = asyncio.Event()
        self._left = asyncio.Event()
        self._turns: asyncio.Queue[str] = asyncio.Queue()
        self._held: deque[str] = deque()
        """Finished turns already taken off `_turns` but not returned (listen() was cancelled meanwhile)."""
        self._parts: list[str] = []
        self._partial = ""
        self._turn_timer: asyncio.TimerHandle | None = None
        self._stt_task: asyncio.Task | None = None
        self._source: rtc.AudioSource | None = None
        self._published = False
        self._mic_sid: str | None = None
        """The one publication taken from the speaker: their microphone."""
        self._stopped = False
        self._closed = False
        self.room.on("participant_connected", self._on_join)
        self.room.on("participant_disconnected", self._on_leave)
        self.room.on("track_published", self._on_published)
        self.room.on("track_unpublished", self._on_unpublished)
        self.room.on("track_subscribed", self._on_track)
        self.room.on("data_received", self._on_data)

    @property
    def asr_seconds(self) -> float:
        return self.stt.asr_seconds if isinstance(self.stt, ChunkedSTT) else 0.0

    @property
    def tts_characters(self) -> int:
        return self.speaker.characters

    @property
    def typed(self) -> bool:
        return isinstance(self.stt, TypedInput)

    # ---- participants

    def _is_patient(self, p: rtc.RemoteParticipant | None) -> bool:
        return p is not None and p.identity == self.speaker_identity and p.kind == _KIND_STANDARD

    def _on_join(self, p: rtc.RemoteParticipant) -> None:
        if self._is_patient(p):
            self._left.clear()
            self._joined.set()

    def _on_leave(self, p: rtc.RemoteParticipant) -> None:
        if self._is_patient(p):
            self._joined.clear()
            self._left.set()
            self._mic_sid = None  # a rejoin publishes a new microphone track

    def _is_mic(self, pub: rtc.RemoteTrackPublication) -> bool:
        return pub.kind == rtc.TrackKind.KIND_AUDIO and pub.source == rtc.TrackSource.SOURCE_MICROPHONE

    def _on_published(self, pub: rtc.RemoteTrackPublication, p: rtc.RemoteParticipant) -> None:
        """Subscribe to the speaker's one microphone (and nothing at all for typed input, or once stopped)."""
        if self.typed or self._stopped or not self._is_patient(p) or not self._is_mic(pub):
            return
        if self._mic_sid not in (None, pub.sid):
            return  # already listening to their microphone: a second audio track is ignored
        self._mic_sid = pub.sid
        pub.set_subscribed(True)

    def _on_unpublished(self, pub: rtc.RemoteTrackPublication, p: rtc.RemoteParticipant) -> None:
        if self._is_patient(p) and pub.sid == self._mic_sid:
            self._mic_sid = None

    def _on_track(self, track: rtc.Track, pub: rtc.RemoteTrackPublication, p: rtc.RemoteParticipant) -> None:
        if self.typed or self._stopped or not self._is_patient(p) or track.kind != rtc.TrackKind.KIND_AUDIO:
            return
        if pub.sid != self._mic_sid:
            return
        old, self._stt_task = self._stt_task, None
        self._stt_task = asyncio.create_task(self._replace_stt(old, track))

    async def _replace_stt(self, old: asyncio.Task | None, track: rtc.Track) -> None:
        """The old STT task is cancelled and awaited before the new track is read, so two never run at once."""
        await _cancel_and_wait(old)
        await self._listen_track(track)

    def _on_data(self, packet: rtc.DataPacket) -> None:
        """Typed answers (`MEDX_VOICE_STT=text`) from the speaker only; each message is one finished turn."""
        if not self.typed or packet.topic != PATIENT_TEXT_TOPIC or not self._is_patient(packet.participant):
            return
        try:
            raw = packet.data.decode("utf-8")
            body = json.loads(raw) if raw.lstrip().startswith("{") else {"text": raw}
            text = body.get("text") if isinstance(body, dict) else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if isinstance(text, str) and text.strip():
            self._turns.put_nowait(text.strip()[:MAX_TYPED_CHARS])

    def patient_present(self) -> bool:
        return self._joined.is_set()

    async def wait_for_patient(self, timeout: float) -> bool:
        for p in self.room.remote_participants.values():
            self._on_join(p)
            for pub in p.track_publications.values():
                self._on_published(pub, p)  # type: ignore[arg-type]
                if pub.track is not None:
                    self._on_track(pub.track, pub, p)  # type: ignore[arg-type]
        try:
            async with asyncio.timeout(timeout):
                await self._joined.wait()
            return True
        except TimeoutError:
            return False

    async def wait_rejoin(self, timeout: float) -> bool:
        return await self.wait_for_patient(timeout) if timeout > 0 else False

    # ---- audio in

    async def _frames(self, track: rtc.Track) -> AsyncIterator[bytes]:
        stream = rtc.AudioStream(track, sample_rate=SAMPLE_RATE, num_channels=1)
        try:
            async for ev in stream:
                data = bytes(ev.frame.data)
                self.audio_seconds += len(data) / (SAMPLE_RATE * 2)
                yield data
        finally:
            await stream.aclose()

    async def _listen_track(self, track: rtc.Track) -> None:
        try:
            async for event in self.stt.stream(self._frames(track), language=self.info.language):
                self.on_speech(event.kind, event.text)
                await self._publish({"type": f"patient_{event.kind}", "text": event.text})
        except Exception as e:  # noqa: BLE001 - an STT failure ends listening, the session still finalizes
            log.error("STT stopped for %s: %s", self.info.session_id, type(e).__name__)

    def on_speech(self, kind: str, text: str) -> None:
        if kind == "partial":
            self._partial = text
        else:
            self._partial = ""
            self._parts.append(text)
        self._arm_turn_timer()

    def _arm_turn_timer(self) -> None:
        if self._turn_timer is not None:
            self._turn_timer.cancel()
        if self._parts:
            loop = asyncio.get_running_loop()
            self._turn_timer = loop.call_later(self.settings.turn_silence_s, self._end_turn)

    def _end_turn(self) -> None:
        if self._partial:  # still talking: wait for the final
            self._arm_turn_timer()
            return
        text = " ".join(self._parts).strip()
        self._parts = []
        if text:
            self._turns.put_nowait(text)

    def _take_unfinished(self) -> Heard:
        """Finals not yet ended as a turn are finished speech; the open partial is only a partial."""
        heard = Heard(final=" ".join(self._parts).strip(), partial=self._partial.strip())
        self._parts, self._partial = [], ""
        if self._turn_timer is not None:
            self._turn_timer.cancel()
            self._turn_timer = None
        return heard

    async def listen(self, timeout: float) -> Heard | None:
        if self._held:
            return Heard(final=self._held.popleft())
        get = asyncio.ensure_future(self._turns.get())
        left = asyncio.ensure_future(self._left.wait())
        returned = False
        try:
            done, _ = await asyncio.wait({get, left}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if get in done:
                returned = True
                return Heard(final=get.result())
        finally:
            for t in (get, left):
                if not t.done():
                    t.cancel()
            # Cancelled (e.g. by the deadline) after the getter had already dequeued a final: keep it for
            # drain() or the next listen(), never drop it. No await between here and the buffer.
            if not returned and get.done() and not get.cancelled() and get.exception() is None:
                self._held.appendleft(get.result())
        heard = self._take_unfinished()
        if left in done:
            raise PatientLeft(heard)
        return heard or None

    def drain(self) -> Heard | None:
        queued: list[str] = list(self._held)
        self._held.clear()
        while not self._turns.empty():
            queued.append(self._turns.get_nowait())
        rest = self._take_unfinished()
        heard = Heard(final=" ".join([*queued, rest.final]).strip(), partial=rest.partial)
        return heard or None

    # ---- audio and text out

    async def _publish(self, payload: dict) -> None:
        try:
            await self.room.local_participant.publish_data(json.dumps(payload, ensure_ascii=False), topic=TOPIC)
        except Exception as e:  # noqa: BLE001 - the transcript message is a convenience
            log.debug("publish_data failed: %s", type(e).__name__)

    async def speak(self, line: Line) -> None:
        await self._publish({"type": "agent", "key": line.key, "text": line.text})
        if self._closed:
            return
        if self._source is None:
            self._source = rtc.AudioSource(OUT_RATE, 1)
        if not self._published:
            track = rtc.LocalAudioTrack.create_audio_track("medx-agent-voice", self._source)
            opts = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
            await self.room.local_participant.publish_track(track, opts)
            self._published = True
        try:
            async for pcm in self.speaker.say(line):
                await self._source.capture_frame(rtc.AudioFrame(pcm.data, pcm.sample_rate, 1, pcm.samples))
            await self._source.wait_for_playout()
        except asyncio.CancelledError:
            self._clear_audio()  # a cut-off line (time budget, deadline) must not keep playing
            raise
        self.tts_model = ",".join(sorted(self.speaker.used))[:128] or None

    def _clear_audio(self) -> None:
        if self._source is not None:
            with contextlib.suppress(Exception):
                self._source.clear_queue()

    async def stop_listening(self) -> None:
        """No more audio or typed answers: the STT task is cancelled and awaited, the turn timer stopped."""
        self._stopped = True
        task, self._stt_task = self._stt_task, None
        await _cancel_and_wait(task)
        if self._turn_timer is not None:
            self._turn_timer.cancel()
            self._turn_timer = None

    async def aclose(self) -> None:
        """Stop listening, drop queued agent audio and close the AudioSource. Idempotent; a job shutdown callback."""
        await self.stop_listening()
        if self._closed:
            return
        self._closed = True
        source, self._source = self._source, None
        if source is not None:
            with contextlib.suppress(Exception):
                source.clear_queue()
            with contextlib.suppress(Exception):
                await source.aclose()

    async def close_room(self) -> None:
        await self.aclose()
        await self.ctx.delete_room(self.room.name)


async def _cancel_and_wait(task: asyncio.Task | None) -> None:
    if task is None or task.done():
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


# ---------------------------------------------------------------- job


def prewarm(proc: JobProcess) -> None:
    """Load the local ASR model once per job process (Pathumma or Typhoon). Fails loudly: no silent fallback."""
    settings = VoiceSettings()
    if settings.stt not in NEMO_STT:
        return
    typhoon = TyphoonTranscriber(nemo_model(settings), settings.typhoon_device, settings.cuda_uuid)
    typhoon.load()
    proc.userdata["typhoon"] = typhoon


def make_paxa(settings: VoiceSettings, info: SessionRecord) -> PaxaClient | None:
    """A Paxa client only for an external_allowed session with a key. Never for local_only."""
    if settings.paxa_api_key is None or not info.external_allowed:
        return None
    return PaxaClient(settings.paxa_api_key, info.data_policy, base_url=settings.paxa_base_url,
                      allowed_hosts=settings.paxa_allowed_hosts)


def make_gateway() -> Gateway | None:
    try:
        return Gateway.from_settings()
    except Exception as e:  # noqa: BLE001 - without a Gateway the transcript is still saved, fields flagged
        log.error("Gateway not available, intake fields will be left empty: %s", type(e).__name__)
        return None


class LiveKitJob:
    """`session.JobHandle` over a LiveKit JobContext. `connect` runs only after the claim."""

    def __init__(self, ctx: JobContext, settings: VoiceSettings) -> None:
        self.ctx = ctx
        self.settings = settings
        self.paxa: PaxaClient | None = None

    @property
    def livekit_urls(self) -> tuple[str, ...]:
        """The URL the room connection uses (the job's, which the server may set) and the server API URL
        (`LIVEKIT_URL`, exported from the worker's `ws_url`; room deletion goes there). Unknown ones are left
        out; none known means a local_only session is refused."""
        info = getattr(self.ctx, "_info", None)  # RunningJobInfo.url: what JobContext.connect() dials
        room_url = getattr(info, "url", None)
        if not isinstance(room_url, str) or not room_url:
            return ()  # the room's URL is unknown: fail closed
        api_url = os.environ.get("LIVEKIT_URL") or LiveKitSettings().url
        return tuple(dict.fromkeys(u for u in (room_url, api_url) if u))

    async def connect(self, record: SessionRecord) -> Transport:
        assert record.speaker_identity is not None  # authorize() refuses a record without one
        try:
            self.paxa = make_paxa(self.settings, record)
            stt = make_stt(self.settings, record, paxa=self.paxa, typhoon=self.ctx.proc.userdata.get("typhoon"))
        except SttUnavailable as e:
            raise StartError("stt_unavailable") from e
        except PaxaUrlRefused as e:
            raise StartError("paxa_url_refused") from e
        await self.ctx.connect(auto_subscribe=AutoSubscribe.SUBSCRIBE_NONE)
        transport = LiveKitTransport(self.ctx, record, self.settings, stt,
                                     make_tts(self.settings, record, paxa=self.paxa), record.speaker_identity)
        self.ctx.add_shutdown_callback(transport.aclose)  # however the job ends: STT stopped, AudioSource closed
        return transport

    async def delete_room(self) -> None:
        await self.ctx.delete_room(self.ctx.room.name)

    def shutdown(self, reason: str) -> None:
        self.ctx.shutdown(reason=str(reason))

    async def aclose(self) -> None:
        if self.paxa is not None:
            await self.paxa.aclose()


async def entrypoint(ctx: JobContext) -> None:
    settings = VoiceSettings()
    try:
        session_id = check_dispatch(ctx.job.metadata, ctx.room.name, settings)
    except DispatchError as e:
        log.warning("job %s: %s", ctx.job.id, e.code)
        ctx.shutdown(reason="bad dispatch")
        return
    if settings.service_token is None:
        log.error("MEDX_VOICE_SERVICE_TOKEN is not set; can't run session %s", session_id)
        ctx.shutdown(reason="no service token")
        return
    backend = BackendClient(settings.backend_url, settings.service_token, timeout_s=settings.http_timeout_s,
                            max_attempts=settings.http_max_attempts, backoff_s=settings.http_backoff_s)
    job = LiveKitJob(ctx, settings)
    gateway = make_gateway()
    try:
        await run_job(session_id, ctx.room.name, worker_identity(ctx.job.id), settings, backend, job, gateway,
                      backend_url=settings.backend_url)
    finally:
        await backend.aclose()
        await job.aclose()
        if gateway is not None:
            await gateway.aclose()


def job_load(server, *, max_jobs: int) -> float:
    """The load LiveKit sees: running sessions / MEDX_VOICE_MAX_JOBS. At 1.0 the worker takes no more jobs.
    Module level (and bound with functools.partial) so the worker options stay picklable."""
    return min(len(server.active_jobs) / max(max_jobs, 1), 1.0)


def options(settings: VoiceSettings | None = None, livekit: LiveKitSettings | None = None) -> WorkerOptions:
    settings = settings or VoiceSettings()
    lk = livekit or LiveKitSettings()
    return WorkerOptions(
        entrypoint_fnc=entrypoint,
        request_fnc=request,
        prewarm_fnc=prewarm,
        agent_name=settings.agent_name,  # explicit dispatch only
        ws_url=lk.url,
        api_key=lk.api_key.get_secret_value() if lk.api_key else None,
        api_secret=lk.api_secret.get_secret_value() if lk.api_secret else None,
        initialize_process_timeout=180.0,  # Typhoon loads in prewarm
        # Each warm process runs prewarm (Typhoon). The default would be up to 4 in production (0 in dev).
        num_idle_processes=settings.num_idle_processes,
        load_fnc=functools.partial(job_load, max_jobs=settings.max_jobs),
        load_threshold=1.0,  # full at max_jobs sessions, in dev and production alike
    )


def check_startup(settings: VoiceSettings, livekit: LiveKitSettings) -> None:
    """Refuse to start with a configuration that can't work. Messages name settings, never values."""
    if livekit.api_key is None or livekit.api_secret is None \
            or not livekit.api_key.get_secret_value() or not livekit.api_secret.get_secret_value():
        raise SystemExit("MEDX_LIVEKIT_API_KEY and MEDX_LIVEKIT_API_SECRET must be set (see voice/README.md)")
    if settings.service_token is None or not settings.service_token.get_secret_value():
        raise SystemExit("MEDX_VOICE_SERVICE_TOKEN must be set (a voice_agent service account, see voice/README.md)")
    try:
        check_stt_ready(settings)
    except (SttUnavailable, PaxaUrlRefused, RuntimeError) as e:
        raise SystemExit(f"speech-to-text not ready ({settings.stt}): {e}") from None


def main() -> None:
    settings, lk = VoiceSettings(), LiveKitSettings()
    if len(sys.argv) > 1 and sys.argv[1] in ("dev", "start", "connect", "console"):
        check_startup(settings, lk)
    cli.run_app(options(settings, lk))
