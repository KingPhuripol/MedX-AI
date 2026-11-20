"""The LiveKit transport without a server: audio and typed answers only from the named patient speaker,
nothing subscribed for anyone else, partials kept apart from finals at a timeout, and the deadline drain."""

from __future__ import annotations

import asyncio
import json

from conftest import SPEAKER, session_info, settings
from livekit import rtc

from medx_voice.session import Heard, PatientLeft
from medx_voice.speech import ChunkedSTT, TypedInput
from medx_voice.tts import make_tts
from medx_voice.worker import PATIENT_TEXT_TOPIC, LiveKitTransport

STANDARD = rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD
AGENT = rtc.ParticipantKind.PARTICIPANT_KIND_AGENT
AUDIO = rtc.TrackKind.KIND_AUDIO
MIC = rtc.TrackSource.SOURCE_MICROPHONE
SCREEN_AUDIO = rtc.TrackSource.SOURCE_SCREENSHARE_AUDIO


class Participant:
    def __init__(self, identity: str, kind=STANDARD, pubs=()) -> None:
        self.identity = identity
        self.kind = kind
        self.attributes: dict = {}
        self.track_publications = {f"t{i}": p for i, p in enumerate(pubs)}


class Publication:
    count = 0

    def __init__(self, kind=AUDIO, source=MIC) -> None:
        Publication.count += 1
        self.sid = f"TR_{Publication.count}"
        self.kind = kind
        self.source = source
        self.track = None
        self.subscribed = False

    def set_subscribed(self, value: bool) -> None:
        self.subscribed = value


class Local:
    identity = "medx-agent-job-1"

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def publish_data(self, payload: str, topic: str) -> None:
        self.sent.append(payload)


class Room:
    name = "medx-voice-vs-0123456789ab"

    def __init__(self, participants=()) -> None:
        self.handlers: dict[str, object] = {}
        self.remote_participants = {p.identity: p for p in participants}
        self.local_participant = Local()

    def on(self, event: str, fn) -> None:
        self.handlers[event] = fn


class Ctx:
    def __init__(self, room: Room) -> None:
        self.room = room
        self.deleted: list[str] = []
        self.shutdown_callbacks: list = []

    async def delete_room(self, name: str) -> None:
        self.deleted.append(name)

    def add_shutdown_callback(self, fn) -> None:
        self.shutdown_callbacks.append(fn)


class Track:
    kind = AUDIO


class FakeSource:
    """rtc.AudioSource without the native library: playout never finishes on its own."""

    def __init__(self) -> None:
        self.cleared = 0
        self.closed = 0

    async def capture_frame(self, frame) -> None:
        pass

    async def wait_for_playout(self) -> None:
        await asyncio.Event().wait()

    def clear_queue(self) -> None:
        self.cleared += 1

    async def aclose(self) -> None:
        self.closed += 1


class FakeAsr:
    name = "fake-asr"
    external = False


def transport(room: Room, stt=None, **kw) -> LiveKitTransport:
    s = settings(tts="text", **kw)
    info = session_info()
    stt = stt or ChunkedSTT(FakeAsr())  # type: ignore[arg-type]
    return LiveKitTransport(Ctx(room), info, s, stt, make_tts(s, info), SPEAKER)  # type: ignore[arg-type]


async def test_only_the_named_speakers_audio_is_subscribed():
    mine, theirs, video = Publication(), Publication(), Publication(kind=rtc.TrackKind.KIND_VIDEO)
    patient = Participant(SPEAKER, pubs=[mine, video])
    intruder = Participant("someone-else", pubs=[theirs])
    agent = Participant(SPEAKER, kind=AGENT)  # same identity string but not a standard participant
    room = Room([intruder, patient])
    t = transport(room)

    assert await t.wait_for_patient(0.1)
    assert mine.subscribed and not theirs.subscribed and not video.subscribed
    late = Publication()
    room.handlers["track_published"](late, intruder)
    assert not late.subscribed
    # The first participant to join is not the patient unless the backend named them.
    t2 = transport(Room([intruder]))
    assert not await t2.wait_for_patient(0.05)
    t2._on_join(agent)  # type: ignore[arg-type]
    assert not t2.patient_present()


async def test_typed_answers_come_from_the_speaker_only_and_nothing_is_subscribed():
    pub = Publication()
    patient = Participant(SPEAKER, pubs=[pub])
    room = Room([patient])
    t = transport(room, stt=TypedInput())
    assert await t.wait_for_patient(0.1)
    assert not pub.subscribed  # typed input: no audio at all

    def packet(who, text, topic=PATIENT_TEXT_TOPIC):
        return rtc.DataPacket(data=json.dumps({"text": text}).encode(), kind=0, participant=who, topic=topic)

    room.handlers["data_received"](packet(Participant("someone-else"), "แพ้ยาทุกตัว"))
    room.handlers["data_received"](packet(patient, "ignored topic", topic="other"))
    room.handlers["data_received"](packet(patient, "ปวดหัวค่ะ"))
    assert await t.listen(0.1) == Heard(final="ปวดหัวค่ะ")
    assert await t.listen(0.05) is None


async def test_a_timeout_returns_finals_as_speech_and_the_open_partial_as_partial():
    t = transport(Room([Participant(SPEAKER)]), turn_silence_s=5.0)
    await t.wait_for_patient(0.1)
    t.on_speech("final", "ปวดหัว")
    t.on_speech("partial", "มาสอง")
    heard = await t.listen(0.05)
    assert heard == Heard(final="ปวดหัว", partial="มาสอง")
    t.on_speech("partial", "เอ่อ")
    assert await t.listen(0.05) == Heard(partial="เอ่อ")  # a partial alone is never a final
    assert await t.listen(0.05) is None


async def test_drain_returns_queued_turns_finals_and_the_partial():
    t = transport(Room([Participant(SPEAKER)]), turn_silence_s=0.01)
    await t.wait_for_patient(0.1)
    t.on_speech("final", "ปวดท้อง")
    await asyncio.sleep(0.05)          # the turn ended: queued
    t.on_speech("final", "มาสองวัน")
    t.on_speech("partial", "แล้วก็")
    assert t.drain() == Heard(final="ปวดท้อง มาสองวัน", partial="แล้วก็")
    assert t.drain() is None


async def test_leaving_carries_the_unfinished_turn():
    patient = Participant(SPEAKER)
    t = transport(Room([patient]), turn_silence_s=5.0)
    await t.wait_for_patient(0.1)
    t.on_speech("final", "เริ่ม")
    t.on_speech("partial", "เมื่อ")
    t._on_leave(patient)  # type: ignore[arg-type]
    try:
        await t.listen(1.0)
    except PatientLeft as left:
        assert left.heard == Heard(final="เริ่ม", partial="เมื่อ")
    else:
        raise AssertionError("expected PatientLeft")


async def test_a_final_dequeued_as_listen_is_cancelled_is_kept():
    """The deadline cancels listen() just after its getter took a final off the queue: drain() still has it."""
    t = transport(Room([Participant(SPEAKER)]), turn_silence_s=5.0)
    await t.wait_for_patient(0.1)
    listening = asyncio.create_task(t.listen(5.0))
    await asyncio.sleep(0)                      # listen() is waiting on the queue
    t._turns.put_nowait("แพ้ penicillin ค่ะ")
    for _ in range(10):                         # let the getter dequeue it, then cancel before listen() resumes
        if t._turns.empty():
            break
        await asyncio.sleep(0)
    assert t._turns.empty() and not listening.done()
    listening.cancel()
    try:
        await listening
    except asyncio.CancelledError:
        pass
    else:  # listen() won the race and returned it: nothing to recover, the test proves nothing then
        raise AssertionError("listen() was expected to be cancelled before it resumed")
    assert t.drain() == Heard(final="แพ้ penicillin ค่ะ")
    assert t.drain() is None


async def test_a_kept_final_is_returned_by_the_next_listen():
    t = transport(Room([Participant(SPEAKER)]), turn_silence_s=5.0)
    await t.wait_for_patient(0.1)
    listening = asyncio.create_task(t.listen(5.0))
    await asyncio.sleep(0)
    t._turns.put_nowait("ปวดหัวค่ะ")
    while not t._turns.empty():
        await asyncio.sleep(0)
    listening.cancel()
    await asyncio.gather(listening, return_exceptions=True)
    assert await t.listen(0.05) == Heard(final="ปวดหัวค่ะ")


def test_livekit_job_reports_the_room_and_api_urls_and_fails_closed(monkeypatch):
    from medx_voice.worker import LiveKitJob

    ctx = type("Ctx", (), {})()
    assert LiveKitJob(ctx, settings()).livekit_urls == ()  # the room's URL unknown: a local_only session refuses
    ctx._info = type("Info", (), {"url": "ws://livekit.test:7880"})()
    monkeypatch.setenv("LIVEKIT_URL", "wss://medx.livekit.cloud")
    assert LiveKitJob(ctx, settings()).livekit_urls == ("ws://livekit.test:7880", "wss://medx.livekit.cloud")


async def test_exactly_one_microphone_track_from_the_speaker_is_subscribed():
    first, second, screen = Publication(), Publication(), Publication(source=SCREEN_AUDIO)
    patient = Participant(SPEAKER, pubs=[screen, first, second])
    room = Room([patient])
    t = transport(room)
    assert await t.wait_for_patient(0.1)
    assert first.subscribed and not second.subscribed and not screen.subscribed
    # Only the chosen microphone's track starts the STT.
    t._on_track(Track(), second, patient)  # type: ignore[arg-type]
    assert t._stt_task is None
    # Once that microphone is unpublished, the next one they publish is taken.
    room.handlers["track_unpublished"](first, patient)
    later = Publication()
    room.handlers["track_published"](later, patient)
    assert later.subscribed


async def test_stop_listening_awaits_the_stt_task_and_takes_nothing_more():
    patient = Participant(SPEAKER, pubs=[Publication()])
    room = Room([patient])
    t = transport(room)
    await t.wait_for_patient(0.1)
    cancelled = asyncio.Event()

    async def stt_forever() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.01)  # cleanup that must finish before stop_listening returns
            cancelled.set()

    t._stt_task = asyncio.create_task(stt_forever())
    await asyncio.sleep(0)
    await t.stop_listening()
    assert cancelled.is_set() and t._stt_task is None
    late = Publication()
    room.handlers["track_published"](late, patient)
    assert not late.subscribed  # extraction is running: no new audio
    await t.stop_listening()   # idempotent


async def test_a_cut_off_line_clears_queued_audio_and_aclose_is_idempotent():
    room = Room([Participant(SPEAKER)])
    t = transport(room)
    source = FakeSource()
    t._source, t._published = source, True  # type: ignore[assignment]
    from medx_voice.intake import GREETING

    speaking = asyncio.create_task(t.speak(GREETING))
    await asyncio.sleep(0.01)
    speaking.cancel()
    await asyncio.gather(speaking, return_exceptions=True)
    assert source.cleared == 1

    await t.aclose()
    await t.aclose()
    assert source.closed == 1 and t._source is None
    await t.close_room()
    assert room.handlers and t.ctx.deleted == [room.name]  # type: ignore[attr-defined]


async def test_livekit_job_registers_transport_cleanup_as_a_shutdown_callback():
    from medx_voice.worker import LiveKitJob

    room = Room([Participant(SPEAKER)])
    ctx = Ctx(room)

    async def connect(**kwargs) -> None:
        ctx.connected = kwargs  # type: ignore[attr-defined]

    ctx.connect = connect  # type: ignore[attr-defined]
    ctx.proc = type("Proc", (), {"userdata": {}})()  # type: ignore[attr-defined]
    job = LiveKitJob(ctx, settings(stt="text"))  # type: ignore[arg-type]
    t = await job.connect(session_info())
    assert ctx.shutdown_callbacks == [t.aclose]
