"""OpenAI calls through the pinned LiveKit Agents plugins."""

from __future__ import annotations

import asyncio
import audioop
import contextlib
import os
import time
import uuid
from pathlib import Path
from typing import Literal

from fixtures import RATE, Case, fact_scores, transcript_scores, write_wav
from livekit import api, rtc
from livekit.agents import Agent, AgentSession, APIConnectOptions, SessionConnectOptions, function_tool, stt
from livekit.agents.voice import room_io
from livekit.plugins import openai, silero
from openai import AsyncOpenAI
from openai.types.realtime.realtime_audio_input_turn_detection import ServerVad

REST = "https://api.openai.com/v1"
CONNECT = APIConnectOptions(max_retry=0, timeout=10)
SESSION_CONNECT = SessionConnectOptions(CONNECT, CONNECT, CONNECT, max_unrecoverable_errors=1)
CHUNK = RATE // 50
TTS_MODEL = "gpt-4o-mini-tts"
TEXT_MODEL = "gpt-6-luna"
REALTIME_MODEL = "gpt-realtime-2.1-mini"
LIVE_MODEL = "gpt-live-1.1"
MODELS = {
    "stt-mini": "gpt-4o-mini-transcribe",
    "stt-transcribe": "gpt-transcribe",
    "stt-live": "gpt-live-transcribe",
    "tts-marin": TTS_MODEL,
    "tts-cedar": TTS_MODEL,
    "tts-realtime": REALTIME_MODEL,
    "typed": TEXT_MODEL,
    "cascade": f"gpt-transcribe / {TEXT_MODEL} / {TTS_MODEL}",
    "realtime": REALTIME_MODEL,
    "duplex": f"{LIVE_MODEL} / {TEXT_MODEL}",
}
INSTRUCTIONS = (
    "You are in a synthetic intake benchmark. This is data capture only. "
    "Call record_intake at most once for each completed user turn, with exactly the medicine, "
    "dose in milligrams, and allergy the user reported. Convert grams to milligrams. "
    "Use the latest explicit correction. Ignore medications the user says they do not take. "
    "If both an affirmed and denied allergy are stated, record the affirmed allergy. "
    "Set unknown or missing values to null, and use the matching allergy status. "
    "Use English generic names, lowercase, and normalize acetaminophen to paracetamol. "
    "After the tool returns, acknowledge briefly in the user's language and stop. "
    "Do not start the conversation or offer medical advice."
)


def frame(pcm: bytes) -> rtc.AudioFrame:
    return rtc.AudioFrame(pcm, RATE, 1, len(pcm) // 2)


def chunks(pcm: bytes):
    for offset in range(0, len(pcm), CHUNK * 2):
        yield pcm[offset:offset + CHUNK * 2].ljust(CHUNK * 2, b"\0")


async def paced_chunks(pcm: bytes):
    started = time.perf_counter()
    for index, chunk in enumerate(chunks(pcm)):
        await asyncio.sleep(max(0, started + index * CHUNK / RATE - time.perf_counter()))
        yield frame(chunk)


def make_stt(model: str, client: AsyncOpenAI, case: Case) -> openai.STT:
    multilingual = model in {"gpt-transcribe", "gpt-live-transcribe"} and case.language == "mix"
    return openai.STT(
        model=model,
        client=client,
        api_key=os.environ["OPENAI_API_KEY"],
        base_url=REST,
        use_realtime=model == "gpt-live-transcribe",
        language=["th", "en"] if multilingual else ("en" if case.language == "mix" else case.language),
        detect_language=case.language == "mix" and not multilingual,
        vad=silero.VAD.load(min_silence_duration=0.45) if model == "gpt-live-transcribe" else None,
    )


def make_tts(client: AsyncOpenAI, voice: str = "marin") -> openai.TTS:
    return openai.TTS(
        client=client, model=TTS_MODEL, voice=voice,
        instructions="Speak clearly in the language of the text. Keep drug names, numbers and negation exact.",
    )


async def speech_to_text(case: Case, mode: str, client: AsyncOpenAI, pcm: bytes) -> dict:
    started = time.perf_counter()
    first_partial = None
    async with make_stt(MODELS[mode], client, case) as recognizer:
        if mode == "stt-live":
            async with recognizer.stream(conn_options=CONNECT) as stream:
                ended = None

                async def send() -> None:
                    nonlocal ended
                    async for audio in paced_chunks(pcm):
                        stream.push_frame(audio)
                    ended = time.perf_counter()
                    async for audio in paced_chunks(bytes(RATE * 2)):
                        stream.push_frame(audio)
                    stream.end_input()

                finals = []
                last_final = None

                async def receive() -> None:
                    nonlocal first_partial, last_final
                    async for event in stream:
                        if not event.alternatives:
                            continue
                        if event.type == stt.SpeechEventType.INTERIM_TRANSCRIPT and first_partial is None:
                            first_partial = time.perf_counter() - started
                        if event.type == stt.SpeechEventType.FINAL_TRANSCRIPT:
                            finals.append(event.alternatives[0].text)
                            last_final = time.perf_counter()

                sender = asyncio.create_task(send())
                receiver = asyncio.create_task(receive())
                try:
                    await sender
                    async with asyncio.timeout(7):
                        while not receiver.done():
                            if last_final is not None and time.perf_counter() - last_final >= 1.2:
                                break
                            await asyncio.sleep(0.05)
                    if receiver.done():
                        await receiver
                finally:
                    sender.cancel()
                    receiver.cancel()
                    await asyncio.gather(sender, receiver, return_exceptions=True)
                transcript = " ".join(finals)
                final_after_input_s = last_final - ended if last_final is not None and ended is not None else None
        else:
            event = await recognizer.recognize(frame(pcm), conn_options=CONNECT)
            transcript = event.alternatives[0].text
            final_after_input_s = time.perf_counter() - started
    return {
        "status": "ok" if transcript.strip() else "empty_transcript", "transcript": transcript,
        "final_after_input_s": final_after_input_s, "first_partial_s": first_partial,
        **transcript_scores(case, transcript),
    }


async def text_to_speech(case: Case, mode: str, client: AsyncOpenAI, output: Path) -> dict:
    started = time.perf_counter()
    parts = []
    first = None
    async with (
        make_tts(client, mode.removeprefix("tts-")) as speaker,
        speaker.synthesize(case.text, conn_options=CONNECT) as stream,
    ):
        async for chunk in stream:
            if first is None:
                first = time.perf_counter() - started
            parts.append(bytes(chunk.frame.data))
    pcm = b"".join(parts)
    write_wav(output, pcm)
    return {
        "status": "ok" if pcm else "empty_audio", "first_audio_s": first,
        "output_audio_s": len(pcm) / (2 * RATE), "audio": output.name,
    }


def make_realtime(*, with_vad: bool) -> openai.realtime.RealtimeModel:
    model = openai.realtime.RealtimeModel(
        model=REALTIME_MODEL, voice="marin", conn_options=CONNECT,
        api_key=os.environ["OPENAI_API_KEY"], base_url=REST, tracing=None,
        turn_detection=ServerVad(
            type="server_vad", silence_duration_ms=550, prefix_padding_ms=300,
            create_response=True, interrupt_response=True,
        ) if with_vad else None,
    )
    model.update_options(max_response_output_tokens=400)
    return model


async def realtime_readback(case: Case, output: Path) -> dict:
    started = time.perf_counter()
    parts = []
    words = []
    usage = []
    first = None
    async with make_realtime(with_vad=False) as model:
        session = model.session()

        @session.on("metrics_collected")
        def metrics(event) -> None:
            usage.append(event.model_dump(mode="json"))

        generation = await session.generate_reply(
            instructions="Read the following script aloud verbatim. Preserve numbers and negation. "
                         f"Do not translate, explain or say anything else.\n{case.text}",
            tool_choice="none",
        )
        async for message in generation.message_stream:
            async for audio in message.audio_stream:
                if first is None:
                    first = time.perf_counter() - started
                parts.append(bytes(audio.data))
            words.extend([text async for text in message.text_stream])
    pcm = b"".join(parts)
    transcript = "".join(words)
    write_wav(output, pcm)
    return {
        "status": "ok" if pcm else "empty_audio", "first_audio_s": first,
        "output_audio_s": len(pcm) / (2 * RATE), "audio": output.name,
        "spoken_transcript": transcript, "realtime_usage": usage,
        **(transcript_scores(case, transcript) if transcript else {}),
    }


def make_agent(calls: list[dict], call_times: list[float]) -> Agent:
    @function_tool()
    async def record_intake(
        medication: str | None,
        dose_mg: float | None,
        allergy: str | None,
        allergy_status: Literal["stated", "denied", "uncertain", "missing"],
    ) -> str:
        """Record a synthetic intake result locally. Use null for missing or unknown values."""
        calls.append({
            "medication": medication, "dose_mg": dose_mg, "allergy": allergy, "allergy_status": allergy_status,
        })
        call_times.append(time.perf_counter())
        return "Synthetic result recorded. Give a brief acknowledgment."

    return Agent(instructions=INSTRUCTIONS, tools=[record_intake])


def make_llm(client: AsyncOpenAI) -> openai.responses.LLM:
    return openai.responses.LLM(
        client=client, model=TEXT_MODEL, use_websocket=False, max_output_tokens=220,
        store=False, parallel_tool_calls=False, service_tier="default",
    )


def observe(session: AgentSession) -> dict:
    observed: dict = {"usage": [], "messages": [], "errors": [], "final_transcripts": []}

    @session.on("session_usage_updated")
    def usage(event) -> None:
        observed["usage"] = [model.model_dump(mode="json") for model in event.usage.model_usage]

    @session.on("conversation_item_added")
    def message(event) -> None:
        item = event.item
        if getattr(item, "role", None) in {"user", "assistant"}:
            observed["messages"].append({"role": item.role, "text": item.text_content})

    @session.on("user_input_transcribed")
    def transcript(event) -> None:
        if event.is_final:
            observed["final_transcripts"].append(event.transcript)

    @session.on("error")
    def error(event) -> None:
        observed["errors"].append({"type": type(event.error).__name__, "message": str(event.error)[:300]})

    return observed


async def typed_agent(case: Case, client: AsyncOpenAI, text: str | None = None) -> dict:
    calls: list[dict] = []
    async with AgentSession(llm=make_llm(client), conn_options=SESSION_CONNECT, max_tool_steps=1) as session:
        observed = observe(session)
        await session.start(make_agent(calls, []), record=False, session_host=False)
        await session.run(user_input=case.text if text is None else text)
    return {**observed, "status": "ok" if calls else "missing_tool", "calls": calls, **fact_scores(case, calls)}


def voice_session(mode: str, client: AsyncOpenAI, case: Case) -> AgentSession:
    common = {"conn_options": SESSION_CONNECT, "max_tool_steps": 1, "user_away_timeout": None}
    if mode == "cascade":
        return AgentSession(
            **common,
            stt=make_stt("gpt-transcribe", client, case),
            tts=make_tts(client),
            llm=make_llm(client),
            vad=silero.VAD.load(min_silence_duration=0.45),
            turn_handling={"turn_detection": "vad", "endpointing": {"min_delay": 0.2, "max_delay": 1.0}},
        )
    if mode == "realtime":
        model = make_realtime(with_vad=True)
    else:
        model = openai.realtime.GPTLiveModel(
            model=LIVE_MODEL, voice="marin", conn_options=CONNECT, api_key=os.environ["OPENAI_API_KEY"],
            base_url=REST, service_tier="default",
            responses_options={
                "model": TEXT_MODEL, "max_output_tokens": 220,
                "instructions": INSTRUCTIONS,
            },
        )
    return AgentSession(**common, llm=model)


def room_token(room: str, identity: str) -> str:
    return (
        api.AccessToken(os.environ["MEDX_LAB_LIVEKIT_KEY"], os.environ["MEDX_LAB_LIVEKIT_SECRET"])
        .with_identity(identity)
        .with_grants(api.VideoGrants(room_join=True, room=room))
        .to_jwt()
    )


async def room_agent(
    case: Case, mode: str, client: AsyncOpenAI, pcm: bytes, output: Path, *,
    interruption: tuple[Case, bytes] | None = None, pause_resume_s: float | None = None,
) -> dict:
    room = "medx-openai-lab-" + uuid.uuid4().hex
    url = os.getenv("MEDX_LAB_LIVEKIT_URL", "ws://127.0.0.1:17880")
    if url != "ws://127.0.0.1:17880":
        raise ValueError("The benchmark only connects to the dedicated loopback LiveKit room server")
    agent_room, patient = rtc.Room(), rtc.Room()
    replies: list[bytes] = []
    calls: list[dict] = []
    call_times: list[float] = []
    first_audio = last_audio = None
    voiced_at: list[float] = []
    speech_started = asyncio.Event()
    interruption_started = interruption_ended = None
    resume_time = None
    user_commits_before_resume = None
    readers: list[asyncio.Task] = []
    subscribed = asyncio.Event()

    async def read(track: rtc.Track) -> None:
        nonlocal first_audio, last_audio
        stream = rtc.AudioStream(track, sample_rate=RATE, num_channels=1, frame_size_ms=20)
        try:
            async for item in stream:
                pcm_out = bytes(item.frame.data)
                if audioop.rms(pcm_out, 2) >= 80:
                    last_audio = time.perf_counter()
                    voiced_at.append(last_audio)
                    if first_audio is None:
                        first_audio = last_audio
                        speech_started.set()
                if first_audio is not None:
                    replies.append(pcm_out)
        finally:
            await stream.aclose()

    @patient.on("track_subscribed")
    def agent_track(track, _publication, participant) -> None:
        if track.kind == rtc.TrackKind.KIND_AUDIO and participant.identity == "lab-agent":
            readers.append(asyncio.create_task(read(track)))

    @agent_room.on("track_subscribed")
    def patient_track(track, _publication, participant) -> None:
        if track.kind == rtc.TrackKind.KIND_AUDIO and participant.identity == "lab-patient":
            subscribed.set()

    async with contextlib.AsyncExitStack() as stack:
        stack.push_async_callback(patient.disconnect)
        await patient.connect(url, room_token(room, "lab-patient"))
        stack.push_async_callback(agent_room.disconnect)
        await agent_room.connect(url, room_token(room, "lab-agent"))
        source = rtc.AudioSource(RATE, 1, queue_size_ms=60)
        stack.push_async_callback(source.aclose)
        await patient.local_participant.publish_track(
            rtc.LocalAudioTrack.create_audio_track("synthetic-input", source),
            rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE),
        )
        session = await stack.enter_async_context(voice_session(mode, client, case))
        observed = observe(session)
        await session.start(
            make_agent(calls, call_times), room=agent_room, session_host=False, record=False,
            room_options=room_io.RoomOptions(
                participant_identity="lab-patient", text_input=False, text_output=False,
                audio_input=room_io.AudioInputOptions(auto_gain_control=False, pre_connect_audio=False),
            ),
        )
        await asyncio.wait_for(subscribed.wait(), timeout=5)
        try:
            # Open the RTP path before the utterance, then leave trailing silence for VAD.
            lead_in = bytes(RATE // 2)
            resume_frame = (
                round((pause_resume_s + len(lead_in) / (2 * RATE)) * RATE / CHUNK)
                if pause_resume_s is not None else None
            )
            frame_index = 0
            async for audio in paced_chunks(lead_in + pcm):
                if frame_index == resume_frame:
                    resume_time = time.perf_counter()
                    user_commits_before_resume = sum(item["role"] == "user" for item in observed["messages"])
                await source.capture_frame(audio)
                frame_index += 1
            await source.wait_for_playout()
            speech_end = time.perf_counter()
            async for audio in paced_chunks(bytes(int(1.2 * RATE) * 2)):
                await source.capture_frame(audio)
                if interruption and speech_started.is_set():
                    break
            if interruption:
                await asyncio.wait_for(speech_started.wait(), timeout=10)
                await asyncio.sleep(0.15)
                interruption_started = time.perf_counter()
                async for audio in paced_chunks(interruption[1]):
                    await source.capture_frame(audio)
                await source.wait_for_playout()
                interruption_ended = time.perf_counter()
                async for audio in paced_chunks(bytes(int(1.0 * RATE) * 2)):
                    await source.capture_frame(audio)
            deadline = (interruption_ended or speech_end) + 13
            expected_calls = 2 if interruption else 1
            while time.perf_counter() < deadline:
                if observed["errors"]:
                    break
                if (len(call_times) >= expected_calls and last_audio and time.perf_counter() - last_audio > 0.8
                        and time.perf_counter() - call_times[-1] > 2.0):
                    break
                await asyncio.sleep(0.05)
        finally:
            for reader in readers:
                reader.cancel()
            await asyncio.gather(*readers, return_exceptions=True)

    audio = b"".join(replies)
    if audio:
        write_wav(output, audio)
    transcript = " ".join(observed["final_transcripts"])
    status = "ok"
    if observed["errors"]:
        status = "provider_error"
    elif first_audio is None or not calls:
        status = "missing_audio_or_tool"
    if interruption and interruption_started and interruption_ended:
        overlapping = [t for t in voiced_at if interruption_started <= t < interruption_ended]
        if status == "ok" and len(calls) != 2:
            status = "incomplete_interruption"
        metrics = {
            "second_input_started_after_first_audio_s": interruption_started - first_audio,
            "overlap_voiced_frames": len(overlapping),
            "last_voiced_frame_during_interruption_s": overlapping[-1] - interruption_started if overlapping else None,
            "second_call_after_correction_s": call_times[1] - interruption_ended if len(call_times) >= 2 else None,
            **fact_scores(interruption[0], calls[1:]),
        }
    else:
        metrics = fact_scores(case, calls)
    if resume_time is not None:
        metrics.update({
            "user_commits_before_resume": user_commits_before_resume,
            "tool_calls_before_resume": sum(t < resume_time for t in call_times),
            "audio_before_resume": first_audio is not None and first_audio < resume_time,
            "committed_user_turns": sum(item["role"] == "user" for item in observed["messages"]),
        })
    return {
        **observed, "status": status, "calls": calls, "transcript": transcript,
        "first_audible_after_input_s": None if first_audio is None else first_audio - speech_end,
        "first_tool_after_input_s": None if not call_times else call_times[0] - speech_end,
        "audible_after_tool": bool(last_audio and call_times and last_audio > call_times[-1]),
        "output_audio_s": len(audio) / (2 * RATE), "audio": output.name if audio else None,
        **metrics, **(transcript_scores(case, transcript) if transcript and not interruption else {}),
    }
