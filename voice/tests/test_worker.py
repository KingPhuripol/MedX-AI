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


class Participant:
    def __init__(self, identity: str, kind=STANDARD, pubs=()) -> None:
        self.identity = identity
        self.kind = kind
        self.attributes: dict = {}
        self.track_publications = {f"t{i}": p for i, p in enumerate(pubs)}


class Publication:
    def __init__(self, kind=AUDIO) -> None:
        self.kind = kind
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
