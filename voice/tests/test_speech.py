"""STT and TTS: the Paxa data-policy rule, TTS fallbacks, MP3 decoding, chunked streaming, the OpenThai and VISAI
clients."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import math
import struct
import sys
import wave
from collections.abc import Callable
from pathlib import Path

import av
import httpx
import pytest
from conftest import session_info, settings
from medx_contracts.common import DataPolicy
from pydantic import SecretStr

from medx_voice.intake import ALL_LINES
from medx_voice.paxa import PaxaClient, PaxaError
from medx_voice.policy import ExternalNotAllowed
from medx_voice.speech import (
    PROTECTED_GPU_UUID,
    SAMPLE_RATE,
    ChunkedSTT,
    GpuSelectionError,
    NetworkAsrRefused,
    OpenThaiStreamingSTT,
    PaxaTranscriber,
    SttUnavailable,
    TypedInput,
    TyphoonTranscriber,
    VisaiError,
    VisaiTranscriber,
    check_gpu_selection,
    check_stt_ready,
    make_stt,
    no_redirect_connect,
    physical_gpu_index,
    verify_cuda_device,
)
from medx_voice.tts import Line, PaxaTTS, PromptFiles, StreamDecoder, make_tts
from medx_voice.worker import make_paxa

KEY = SecretStr("paxa-test-key-not-real")
LINE = Line("ask_onset", "อาการนี้เริ่มเป็นตั้งแต่เมื่อไหร่คะ")
EXTERNAL = session_info(policy=DataPolicy.EXTERNAL_ALLOWED)
LOCAL = session_info(policy=DataPolicy.LOCAL_ONLY)


def tone(seconds: float, amplitude: float = 0.3, rate: int = SAMPLE_RATE) -> bytes:
    n = int(seconds * rate)
    return b"".join(struct.pack("<h", int(amplitude * 32767 * math.sin(2 * math.pi * 440 * i / rate)))
                    for i in range(n))


def silence(seconds: float, rate: int = SAMPLE_RATE) -> bytes:
    return b"\x00\x00" * int(seconds * rate)


def mp3(seconds: float = 0.5) -> bytes:
    """A synthetic MP3 (a 440 Hz tone), encoded with PyAV."""
    out = io.BytesIO()
    with av.open(out, "w", format="mp3") as container:
        stream = container.add_stream("libmp3lame", rate=24_000, layout="mono")
        pcm = tone(seconds, rate=24_000)
        frame = av.AudioFrame(format="s16", layout="mono", samples=len(pcm) // 2)
        frame.planes[0].update(pcm)
        frame.sample_rate = 24_000
        for packet in stream.encode(frame):
            container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)
    return out.getvalue()


class Chunks(httpx.AsyncByteStream):
    def __init__(self, data: bytes, size: int = 700) -> None:
        self.data, self.size = data, size

    async def __aiter__(self):
        for i in range(0, len(self.data), self.size):
            yield self.data[i:i + self.size]


class FakePaxa:
    def __init__(self, response: httpx.Response | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.response = response

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.response is not None:
            return self.response
        if request.url.path == "/v1/tts":
            return httpx.Response(200, headers={"content-type": "audio/mpeg"}, stream=Chunks(mp3()))
        return httpx.Response(200, json={"text": "ปวดหัวมาสองวัน ทำซีทีแล้ว", "usage": {"seconds": 1.0}})

    def client(self, policy: DataPolicy) -> PaxaClient:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self), trust_env=False)
        return PaxaClient(KEY, policy, http=http)


async def collect(agen) -> list:
    return [x async for x in agen]


# ---------------------------------------------------------------- the Paxa rule


async def test_paxa_is_refused_for_local_only_sessions():
    fake = FakePaxa()
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake), trust_env=False)

    with pytest.raises(ExternalNotAllowed):
        PaxaClient(KEY, DataPolicy.LOCAL_ONLY, http=http)
    s = settings(paxa_api_key=KEY, stt="paxa", tts="paxa")
    assert make_paxa(s, LOCAL) is None
    with pytest.raises(SttUnavailable):
        make_stt(s, LOCAL, paxa=fake.client(DataPolicy.EXTERNAL_ALLOWED))
    # Even handed an external client, the TTS chain for a local_only session has no Paxa in it.
    speaker = make_tts(s, LOCAL, paxa=fake.client(DataPolicy.EXTERNAL_ALLOWED))
    assert not any(isinstance(e, PaxaTTS) for e in speaker.engines)
    assert await collect(speaker.say(LINE)) == [] and speaker.used == {"text-only"}
    with pytest.raises(ExternalNotAllowed):
        PaxaTTS(fake.client(DataPolicy.EXTERNAL_ALLOWED), voice="khanomkrok", model="m", policy=DataPolicy.LOCAL_ONLY)
    with pytest.raises(ExternalNotAllowed):
        PaxaTranscriber(fake.client(DataPolicy.EXTERNAL_ALLOWED), model="m", policy=DataPolicy.LOCAL_ONLY)
    assert fake.requests == []  # nothing was sent


async def test_paxa_client_checks_the_policy_on_every_call():
    fake = FakePaxa()
    client = fake.client(DataPolicy.EXTERNAL_ALLOWED)
    client._policy = DataPolicy.LOCAL_ONLY  # e.g. a bug that reuses a client for another session
    with pytest.raises(ExternalNotAllowed):
        await client.transcribe(tone(0.2), sample_rate=SAMPLE_RATE, model="m", language="th")
    with pytest.raises(ExternalNotAllowed):
        await collect(client.tts_stream("สวัสดีค่ะ", voice="khanomkrok", model="m"))
    assert fake.requests == []


def test_the_key_is_never_shown():
    s = settings(paxa_api_key=KEY)
    client = make_paxa(s, EXTERNAL)
    assert client is not None
    for text in (repr(s), str(s), repr(client), s.model_dump_json()):
        assert KEY.get_secret_value() not in text


# ---------------------------------------------------------------- TTS


async def test_paxa_tts_streams_mp3_decoded_to_pcm():
    fake = FakePaxa()
    s = settings(paxa_api_key=KEY, tts="auto")
    speaker = make_tts(s, EXTERNAL, paxa=fake.client(DataPolicy.EXTERNAL_ALLOWED))
    chunks = await collect(speaker.say(LINE))

    assert sum(c.samples for c in chunks) / 48_000 == pytest.approx(0.5, abs=0.1)
    assert {c.sample_rate for c in chunks} == {48_000}
    (request,) = fake.requests
    assert str(request.url) == "https://api.paxalabs.com/v1/tts"
    assert request.headers["authorization"] == f"Bearer {KEY.get_secret_value()}"
    assert json.loads(request.content) == {"text": LINE.text, "voice": "nomyen", "model": "paxa-tts-flash-v2",
                                           "stream": True}
    assert speaker.used == {"paxa-tts-flash-v2"} and speaker.characters == len(LINE.text)


async def test_tts_falls_back_with_no_key(tmp_path: Path):
    s = settings(tts="auto", prompts_dir=tmp_path)  # no PAXA_API_KEY, no prompt files
    assert make_paxa(s, EXTERNAL) is None
    speaker = make_tts(s, EXTERNAL, paxa=None)
    assert speaker.engines == []
    assert await collect(speaker.say(LINE)) == []
    assert speaker.used == {"text-only"}


async def test_tts_falls_back_to_prompt_files_then_text(tmp_path: Path):
    (tmp_path / "audio").mkdir()
    with wave.open(str(tmp_path / "audio" / "ask_onset.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(tone(0.3))
    (tmp_path / "manifest.json").write_text(json.dumps({"prompts": {
        "ask_onset": {"file": "audio/ask_onset.wav"},
        "closing": {"file": "audio/closing.wav"},          # not recorded
        "evil": {"file": "../../etc/passwd"},              # outside the prompts dir: ignored
    }}))
    failing = FakePaxa(httpx.Response(500, json={"error": "synthesis failed"}))
    s = settings(paxa_api_key=KEY, tts="auto", prompts_dir=tmp_path)
    speaker = make_tts(s, EXTERNAL, paxa=failing.client(DataPolicy.EXTERNAL_ALLOWED))
    assert [e.name for e in speaker.engines] == ["paxa-tts-flash-v2", "prompt-files"]

    played = await collect(speaker.say(LINE))
    assert sum(c.samples for c in played) / 48_000 == pytest.approx(0.3, abs=0.05)
    assert speaker.used == {"prompt-files"}
    assert await collect(speaker.say(Line("closing", "ขอบคุณค่ะ"))) == []
    assert "text-only" in speaker.used
    assert len(failing.requests) == 2


def test_manifest_matches_the_intake_script():
    manifest = json.loads((Path(__file__).parents[1] / "prompts" / "manifest.json").read_text("utf-8"))["prompts"]
    assert {k: v["text"] for k, v in manifest.items()} == {line.key: line.text for line in ALL_LINES}
    assert not PromptFiles(Path(__file__).parents[1] / "prompts")  # no audio committed


def test_stream_decoder_handles_arbitrary_chunks():
    data = mp3(0.4)
    decoder = StreamDecoder("mp3", rate=16_000)
    pcm = [p for i in range(0, len(data), 97) for p in decoder.feed(data[i:i + 97])] + decoder.flush()
    assert sum(p.samples for p in pcm) / 16_000 == pytest.approx(0.4, abs=0.1)


# ---------------------------------------------------------------- STT


class FakeTranscriber:
    name = "fake-asr"
    external = False

    def __init__(self, text: str = "หมอให้ไปทำซีที") -> None:
        self.text = text
        self.calls: list[int] = []

    async def transcribe(self, pcm: bytes, *, language: str) -> str:
        self.calls.append(len(pcm))
        return self.text


async def audio(*parts: bytes, chunk: int = 1000):
    for part in parts:
        for i in range(0, len(part), chunk):
            yield part[i:i + chunk]


async def test_chunked_stt_streams_partials_and_finals():
    stt = ChunkedSTT(FakeTranscriber(), endpoint_silence_s=0.5, partial_interval_s=0.3)
    events = await collect(stt.stream(audio(silence(0.3), tone(0.8), silence(0.7), tone(0.4)), language="th"))

    kinds = [e.kind for e in events]
    assert kinds[0] == "partial" and kinds.count("final") == 2 and kinds[-1] == "final"
    assert all(e.text == "หมอให้ไปทำซีที" for e in events)  # the ASR's own text; the session normalises it
    first = next(e for e in events if e.kind == "final")
    assert first.start_s == pytest.approx(0.3, abs=0.03)


async def test_paxa_stt_is_per_utterance_without_partials():
    fake = FakePaxa()
    s = settings(paxa_api_key=KEY, stt="paxa")
    stt = make_stt(s, EXTERNAL, paxa=fake.client(DataPolicy.EXTERNAL_ALLOWED))
    assert stt.external
    events = await collect(stt.stream(audio(tone(0.6), silence(1.0)), language="th"))
    assert [(e.kind, e.text) for e in events] == [("final", "ปวดหัวมาสองวัน ทำซีทีแล้ว")]
    (request,) = fake.requests
    assert request.url.path == "/v1/stt" and b"paxa-stt-lite-v1-preview" in request.content
    assert b'name="audio"' in request.content and b"RIFF" in request.content


async def test_paxa_errors_do_not_echo_the_key():
    fake = FakePaxa(httpx.Response(401, json={"error": "bad key"}))
    with pytest.raises(PaxaError) as e:
        await fake.client(DataPolicy.EXTERNAL_ALLOWED).transcribe(tone(0.1), sample_rate=SAMPLE_RATE, model="m",
                                                                 language="th")
    assert KEY.get_secret_value() not in str(e.value)


class FakeWs:
    def __init__(self, replies: list[str]) -> None:
        self.sent: list = []
        self.replies = replies

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    async def send(self, data) -> None:
        self.sent.append(data)

    async def recv(self):
        if self.replies[0] != "ack":  # replies come after the audio, like the real server
            while "end" not in self.sent:
                await asyncio.sleep(0)
        return self.replies.pop(0)


async def test_openthai_client_speaks_the_reference_server_protocol():
    ws = FakeWs(["ack", json.dumps({"type": "partial", "text": "ปวด"}),
                 json.dumps({"type": "final", "text": "ปวดหัวต้องทำเอ็มอาร์ไอไหม"}), "done"])
    stt = OpenThaiStreamingSTT("ws://127.0.0.1:18081/v1/live", allowlist=["ws://127.0.0.1:18081"],
                               connect=lambda url: ws)
    events = await collect(stt.stream(audio(tone(1.2)), language="th"))

    assert [(e.kind, e.text) for e in events] == [("partial", "ปวด"), ("final", "ปวดหัวต้องทำเอ็มอาร์ไอไหม")]
    assert json.loads(ws.sent[0]) == {"mode": "standard", "lang": "th-TH", "latency_ms": 560}
    pcm = [m for m in ws.sent if isinstance(m, bytes)]
    assert [len(m) for m in pcm] == [16_000, 16_000, 6_400]  # 0.5 s chunks of 16 kHz 16-bit
    assert ws.sent[-1] == "end"


def test_typhoon_is_lazy_and_needs_the_extra():
    t = TyphoonTranscriber()
    assert "nemo" not in sys.modules and "torch" not in sys.modules
    if importlib.util.find_spec("nemo") is None:
        with pytest.raises(RuntimeError, match="asr extra"):
            t.load()
    assert make_stt(settings(stt="typhoon"), LOCAL).name == "typhoon-asr-realtime"


def test_tests_have_no_network():
    import socket

    with pytest.raises(OSError, match="network access in tests"):
        socket.create_connection(("127.0.0.1", 9), timeout=1)


# ---------------------------------------------------------------- egress: network ASR and Paxa


def test_openthai_gets_local_only_audio_only_from_an_allowlisted_url():
    url = "ws://127.0.0.1:18081/v1/live"
    with pytest.raises(NetworkAsrRefused):
        OpenThaiStreamingSTT(url)                                             # empty allowlist: fail closed
    with pytest.raises(NetworkAsrRefused):
        OpenThaiStreamingSTT(url, allowlist=["ws://127.0.0.1:18082"])         # another port
    with pytest.raises(NetworkAsrRefused):
        OpenThaiStreamingSTT("ws://asr.example.test/v1/live", allowlist=["ws://127.0.0.1:18081"])
    assert OpenThaiStreamingSTT(url, allowlist=["ws://127.0.0.1:18081"]).url == url
    # Synthetic external_allowed sessions may use any ASR server.
    OpenThaiStreamingSTT("wss://asr.example.test/v1/live", policy=DataPolicy.EXTERNAL_ALLOWED)
    with pytest.raises(NetworkAsrRefused):
        OpenThaiStreamingSTT("http://127.0.0.1:18081/v1/live", policy=DataPolicy.EXTERNAL_ALLOWED)
    # Through make_stt: a refusal is "speech-to-text unavailable", never a silent fallback.
    s = settings(stt="openthai", openthai_url=url)
    with pytest.raises(SttUnavailable) as e:
        make_stt(s, LOCAL)
    assert e.value.code == "stt_not_allowed"
    ok = settings(stt="openthai", openthai_url=url, local_only_allowlist="ws://127.0.0.1:18081,ws://10.0.0.5:18081")
    assert isinstance(make_stt(ok, LOCAL), OpenThaiStreamingSTT)


async def test_openthai_checks_the_allowlist_again_before_streaming():
    stt = OpenThaiStreamingSTT("ws://127.0.0.1:18081/v1/live", allowlist=["ws://127.0.0.1:18081"],
                               connect=lambda url: pytest.fail("must not connect"))
    stt._allowlist = ()  # e.g. a bug that reuses a client with another configuration
    with pytest.raises(NetworkAsrRefused):
        await collect(stt.stream(audio(tone(0.1)), language="th"))


VISAI_KEY = SecretStr("visai-test-key-not-real")
VISAI_URL = "http://127.0.0.1:18082"


def visai_http(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)


async def test_visai_client_posts_each_utterance_as_wav_with_the_configured_setup():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"text": "กินพาราเซตามอล", "windows": 1})

    t = VisaiTranscriber(VISAI_URL + "/", api_key=VISAI_KEY, allowlist=[VISAI_URL], http=visai_http(handler))
    assert await t.transcribe(tone(0.2), language="th") == "กินพาราเซตามอล"
    request = seen[0]
    assert str(request.url).startswith("http://127.0.0.1:18082/v1/transcribe?")
    assert dict(request.url.params) == {"mode": "decoder", "decode": "beam", "lang": "auto"}
    assert request.headers["authorization"] == "Bearer visai-test-key-not-real"
    with wave.open(io.BytesIO(request.content)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (SAMPLE_RATE, 1, 2)
        assert w.readframes(w.getnframes()) == tone(0.2)
    assert t.name == "visai-decoder-beam" and t.external is False

    ctc = VisaiTranscriber(VISAI_URL, api_key=VISAI_KEY, allowlist=[VISAI_URL], mode="ctc", http=visai_http(handler))
    await ctc.transcribe(tone(0.2), language="th")
    assert dict(seen[1].url.params) == {"mode": "ctc"}  # the server refuses decoder-only options for ctc


async def test_visai_errors_never_carry_the_reply_or_follow_a_redirect():
    replies = iter([httpx.Response(500, text="secret transcript"), httpx.Response(200, json={"nope": 1}),
                    httpx.Response(200, json={"text": 5}),
                    httpx.Response(307, headers={"Location": "http://evil.test/v1/transcribe"})])
    t = VisaiTranscriber(VISAI_URL, api_key=VISAI_KEY, allowlist=[VISAI_URL],
                         http=visai_http(lambda request: next(replies)))
    with pytest.raises(VisaiError, match="HTTP 500") as e:
        await t.transcribe(tone(0.1), language="th")
    assert "secret" not in str(e.value)
    with pytest.raises(VisaiError, match="no text"):
        await t.transcribe(tone(0.1), language="th")
    with pytest.raises(VisaiError, match="not a string"):
        await t.transcribe(tone(0.1), language="th")
    with pytest.raises(VisaiError, match="HTTP 307"):
        await t.transcribe(tone(0.1), language="th")
    with pytest.raises(ValueError, match="redirects"):
        VisaiTranscriber(VISAI_URL, api_key=VISAI_KEY, allowlist=[VISAI_URL],
                         http=httpx.AsyncClient(follow_redirects=True))


async def test_visai_gets_local_only_audio_only_from_an_allowlisted_url():
    with pytest.raises(NetworkAsrRefused):
        VisaiTranscriber(VISAI_URL, api_key=VISAI_KEY)                                  # empty allowlist
    with pytest.raises(NetworkAsrRefused):
        VisaiTranscriber(VISAI_URL, api_key=VISAI_KEY, allowlist=["http://127.0.0.1:18083"])
    with pytest.raises(NetworkAsrRefused):
        VisaiTranscriber("ws://127.0.0.1:18082", api_key=VISAI_KEY, policy=DataPolicy.EXTERNAL_ALLOWED)
    VisaiTranscriber("https://asr.example.test", api_key=VISAI_KEY, policy=DataPolicy.EXTERNAL_ALLOWED)

    t = VisaiTranscriber(VISAI_URL, api_key=VISAI_KEY, allowlist=[VISAI_URL],
                         http=visai_http(lambda request: pytest.fail("must not send")))
    t._allowlist = ()  # e.g. a bug that reuses a client with another configuration
    with pytest.raises(NetworkAsrRefused):
        await t.transcribe(tone(0.1), language="th")

    s = settings(stt="visai", visai_url=VISAI_URL, visai_api_key="k")
    with pytest.raises(SttUnavailable) as e:
        make_stt(s, LOCAL)
    assert e.value.code == "stt_not_allowed"
    ok = settings(stt="visai", visai_url=VISAI_URL, visai_api_key="k", local_only_allowlist=VISAI_URL)
    stt = make_stt(ok, LOCAL)
    assert isinstance(stt, ChunkedSTT) and isinstance(stt.transcriber, VisaiTranscriber)
    with pytest.raises(SttUnavailable, match="VISAI_API_KEY"):
        make_stt(settings(stt="visai", local_only_allowlist=VISAI_URL), LOCAL)


def test_websocket_redirects_are_refused():
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    connector = no_redirect_connect()("ws://127.0.0.1:18081/v1/live")
    assert connector.ws_uri.host == "127.0.0.1"
    redirect = InvalidStatus(Response(302, "Found", Headers({"Location": "ws://evil.test/v1/live"})))
    assert connector.process_redirect(redirect) is redirect  # raised, not followed
    assert connector.uri == "ws://127.0.0.1:18081/v1/live"


@pytest.mark.parametrize("url", [
    "http://api.paxalabs.com",               # not https
    "https://api.paxalabs.com.evil.test",    # look-alike host
    "https://evil.test",
    "https://user:pw@api.paxalabs.com",      # user info
    "https://api.paxalabs.com:8443",         # another port
    "https://api.paxalabs.com/proxy",        # a path
    "https://api.paxalabs.com?x=1",
])
def test_paxa_base_url_must_be_https_on_the_allowlist(url):
    from medx_voice.paxa import PaxaUrlRefused, check_base_url

    with pytest.raises(PaxaUrlRefused) as e:
        check_base_url(url)
    assert "pw" not in str(e.value)
    fake = FakePaxa()
    with pytest.raises(PaxaUrlRefused):
        PaxaClient(KEY, DataPolicy.EXTERNAL_ALLOWED, base_url=url,
                   http=httpx.AsyncClient(transport=httpx.MockTransport(fake), trust_env=False))
    assert fake.requests == []


def test_paxa_base_url_allowlist_and_redirects():
    from medx_voice.paxa import check_base_url

    assert check_base_url("https://api.paxalabs.com/") == "https://api.paxalabs.com"
    assert check_base_url("https://staging.paxa.test", ["staging.paxa.test"]) == "https://staging.paxa.test"
    follows = httpx.AsyncClient(follow_redirects=True, trust_env=False)
    with pytest.raises(ValueError, match="redirects"):
        PaxaClient(KEY, DataPolicy.EXTERNAL_ALLOWED, http=follows)
    with pytest.raises(Exception, match="ALLOWED_HOSTS"):
        make_paxa(settings(paxa_api_key=KEY, paxa_base_url="https://evil.test"), EXTERNAL)


async def test_paxa_redirect_is_an_error_not_followed():
    hops: list[str] = []

    def redirecting(request: httpx.Request) -> httpx.Response:
        hops.append(str(request.url))
        return httpx.Response(307, headers={"Location": "https://evil.test/v1/stt"})

    client = PaxaClient(KEY, DataPolicy.EXTERNAL_ALLOWED,
                        http=httpx.AsyncClient(transport=httpx.MockTransport(redirecting), trust_env=False))
    with pytest.raises(PaxaError, match="307"):
        await client.transcribe(tone(0.1), sample_rate=SAMPLE_RATE, model="m", language="th")
    assert hops == ["https://api.paxalabs.com/v1/stt"]


# ---------------------------------------------------------------- the default STT and startup checks


def test_default_stt_is_visai_and_needs_no_asr_extra():
    from medx_voice.config import VoiceSettings

    s = VoiceSettings()
    assert s.stt == "visai" and (s.visai_mode, s.visai_decode, s.visai_lang) == ("decoder", "beam", "auto")
    assert s.typhoon_device == "cpu" and s.local_only_allowlist == []
    with pytest.raises(SttUnavailable, match="VISAI_API_KEY"):
        check_stt_ready(s)  # fails at startup, not on the first patient
    keyed = VoiceSettings(visai_api_key="k", local_only_allowlist="http://127.0.0.1:18082")
    check_stt_ready(keyed)  # nothing to import, nothing to reach until a session
    assert isinstance(make_stt(keyed, LOCAL).transcriber, VisaiTranscriber)
    assert isinstance(make_stt(VoiceSettings(stt="text"), LOCAL), TypedInput)
    assert "nemo" not in sys.modules and "torch" not in sys.modules


def test_startup_check_fails_loudly_for_a_missing_backend():
    missing = lambda name: None
    with pytest.raises(SttUnavailable, match="asr extra"):
        check_stt_ready(settings(stt="typhoon"), find_spec=missing)
    with pytest.raises(SttUnavailable, match="PAXA_API_KEY"):
        check_stt_ready(settings(stt="paxa"))
    with pytest.raises(SttUnavailable, match="ws://"):
        check_stt_ready(settings(stt="openthai", openthai_url="http://127.0.0.1:18081/v1/live"))
    with pytest.raises(SttUnavailable, match="VISAI_API_KEY"):
        check_stt_ready(settings(stt="visai"))
    with pytest.raises(SttUnavailable, match="http://"):
        check_stt_ready(settings(stt="visai", visai_url="ws://127.0.0.1:18082", visai_api_key="k"))
    check_stt_ready(settings(stt="visai", visai_api_key="k"))  # not on the allowlist: a warning, not fatal
    present = lambda name: object()
    with pytest.raises(GpuSelectionError):
        check_stt_ready(settings(stt="typhoon", typhoon_device="cuda", cuda_uuid="0"), find_spec=present)
    check_stt_ready(settings(stt="typhoon"), find_spec=present)


# ---------------------------------------------------------------- GPU safety

ALLOWED_UUID = "GPU-05f1cfd1-0219-e850-913d-159b6ed72d60"


@pytest.mark.parametrize("device, uuid, visible, ok", [
    ("cpu", None, None, True),                                       # CPU is the default
    ("cuda", ALLOWED_UUID, None, True),
    ("cuda", ALLOWED_UUID.lower(), ALLOWED_UUID, True),              # already pinned to the same GPU
    ("cuda", None, None, False),                                     # no UUID: never "all GPUs"
    ("cuda", "0", None, False),                                      # ordinals are refused
    ("cuda", "3", None, False),
    ("cuda", "GPU-05f1cfd1", None, False),                           # prefixes are refused
    ("cuda", f"{ALLOWED_UUID},GPU-11111111-2222-3333-4444-555555555555", None, False),  # lists
    ("cuda", PROTECTED_GPU_UUID, None, False),                       # GPU 3
    ("cuda", PROTECTED_GPU_UUID.upper().replace("GPU-", "GPU-"), None, False),
    ("cuda", ALLOWED_UUID, "3", False),                              # CUDA_VISIBLE_DEVICES says otherwise
    ("cuda:0", ALLOWED_UUID, None, False),                           # device ordinals are refused
    ("cuda:3", ALLOWED_UUID, None, False),
])
def test_gpu_selection_never_allows_gpu_3(device, uuid, visible, ok):
    if ok:
        check_gpu_selection(device, uuid, visible)
    else:
        with pytest.raises(GpuSelectionError):
            check_gpu_selection(device, uuid, visible)


def test_gpu_device_setting_refuses_ordinals():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        settings(typhoon_device="cuda:1")


class FakeTorch:
    """torch.cuda as far as the check needs it."""

    def __init__(self, uuids: list[str], *, available: bool = True) -> None:
        outer = self

        class Cuda:
            @staticmethod
            def is_available() -> bool:
                return available

            @staticmethod
            def device_count() -> int:
                return len(outer.uuids)

            @staticmethod
            def get_device_properties(i: int):
                return type("Props", (), {"uuid": outer.uuids[i]})()

            @staticmethod
            def is_initialized() -> bool:
                return False

        self.uuids = uuids
        self.cuda = Cuda()


def smi(allowed_index: int) -> Callable[[], str]:
    """Fake `nvidia-smi --query-gpu=index,uuid --format=csv,noheader`: the allowed GPU at `allowed_index`, GPU 3
    (the protected UUID) wherever it is not displaced, and filler cards elsewhere."""
    rows = {i: f"GPU-0000000{i}-0000-0000-0000-00000000000{i}" for i in range(4)}
    rows[3] = PROTECTED_GPU_UUID
    rows[allowed_index] = ALLOWED_UUID
    return lambda: "".join(f"{i}, {u}\n" for i, u in sorted(rows.items()))


@pytest.mark.parametrize("index", [0, 1, 2])
def test_physical_index_0_1_or_2_is_allowed(index):
    assert physical_gpu_index(ALLOWED_UUID, smi(index)) == index


def test_physical_index_3_is_refused_even_for_an_unprotected_uuid(monkeypatch):
    """The card at physical index 3 is off-limits whatever its UUID (e.g. after a card swap)."""
    with pytest.raises(GpuSelectionError, match="physical index 3"):
        physical_gpu_index(ALLOWED_UUID, smi(3))
    with pytest.raises(GpuSelectionError, match="not exactly one"):
        physical_gpu_index(ALLOWED_UUID, lambda: f"0, {PROTECTED_GPU_UUID}\n")   # not listed at all
    with pytest.raises(GpuSelectionError, match="not exactly one"):
        physical_gpu_index(ALLOWED_UUID, lambda: f"0, {ALLOWED_UUID}\n1, {ALLOWED_UUID}\n")
    # Loading refuses before CUDA_VISIBLE_DEVICES is set and before torch or NeMo are imported.
    import os

    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    imported: list[str] = []
    t = TyphoonTranscriber(device="cuda", cuda_uuid=ALLOWED_UUID, importer=lambda name: imported.append(name),
                           gpu_query=smi(3))
    with pytest.raises(GpuSelectionError):
        t.load()
    assert imported == [] and os.environ["CUDA_VISIBLE_DEVICES"] == ""
    # The startup check reads the index too.
    present = lambda name: object()
    with pytest.raises(GpuSelectionError):
        check_stt_ready(settings(stt="typhoon", typhoon_device="cuda", cuda_uuid=ALLOWED_UUID), find_spec=present,
                        gpu_query=smi(3))
    check_stt_ready(settings(stt="typhoon", typhoon_device="cuda", cuda_uuid=ALLOWED_UUID), find_spec=present,
                    gpu_query=smi(2))


def test_cuda_device_uuid_is_verified():
    bare = ALLOWED_UUID.removeprefix("GPU-")  # torch prints it without the prefix
    verify_cuda_device(FakeTorch([bare]), ALLOWED_UUID)
    with pytest.raises(GpuSelectionError, match="does not match"):
        verify_cuda_device(FakeTorch([PROTECTED_GPU_UUID.removeprefix("GPU-")]), ALLOWED_UUID)
    with pytest.raises(GpuSelectionError, match="exactly one"):
        verify_cuda_device(FakeTorch([bare, bare]), ALLOWED_UUID)
    with pytest.raises(GpuSelectionError, match="not available"):
        verify_cuda_device(FakeTorch([bare], available=False), ALLOWED_UUID)


class FakeNemo:
    def __init__(self) -> None:
        self.loaded: list[tuple[str, str]] = []
        outer = self

        class ASRModel:
            @staticmethod
            def from_pretrained(model_id: str, map_location: str):
                outer.loaded.append((model_id, map_location))
                return type("M", (), {"eval": lambda self: None})()

            restore_from = from_pretrained

        self.models = type("Models", (), {"ASRModel": ASRModel})


class FakeHub:
    """huggingface_hub.snapshot_download into a temporary folder holding the given .nemo files."""

    def __init__(self, folder, names: tuple[str, ...] = ()) -> None:
        self.folder, self.calls = folder, []
        for name in names:
            (folder / name).write_bytes(b"")

    def snapshot_download(self, repo_id: str, allow_patterns: list[str]) -> str:
        self.calls.append((repo_id, allow_patterns))
        return str(self.folder)


def fake_imports(nemo, hub, torch):
    return lambda name: nemo if name.startswith("nemo") else hub if name == "huggingface_hub" else torch


def test_a_hub_repo_with_one_bare_nemo_file_is_restored_from_it(monkeypatch, tmp_path):
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    nemo, hub = FakeNemo(), FakeHub(tmp_path, ("pathumma-stt-th-fastconformer-rnnt-large.nemo",))
    t = TyphoonTranscriber("nectec/Pathumma-stt-th-fastconformer-rnnt-large",
                           importer=fake_imports(nemo, hub, FakeTorch([])))
    t.load()
    assert hub.calls == [("nectec/Pathumma-stt-th-fastconformer-rnnt-large", ["*.nemo"])]
    assert nemo.loaded == [(str(tmp_path / "pathumma-stt-th-fastconformer-rnnt-large.nemo"), "cpu")]
    # No single .nemo file: NeMo's own from_pretrained, with the Hub id.
    nemo2, empty = FakeNemo(), tmp_path / "empty"
    empty.mkdir()
    TyphoonTranscriber(importer=fake_imports(nemo2, FakeHub(empty), FakeTorch([]))).load()
    assert nemo2.loaded == [("typhoon-ai/typhoon-asr-realtime", "cpu")]


def test_pathumma_is_an_stt_choice_with_its_own_model():
    assert make_stt(settings(stt="pathumma"), LOCAL).name == "Pathumma-stt-th-fastconformer-rnnt-large"
    missing = lambda name: None
    with pytest.raises(SttUnavailable, match="MEDX_VOICE_STT=pathumma needs the asr extra"):
        check_stt_ready(settings(stt="pathumma"), find_spec=missing)


def test_typhoon_pins_the_gpu_by_uuid_before_loading(monkeypatch, tmp_path):
    import os

    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")  # restored after the test
    nemo = FakeNemo()
    seen_visible: list[str | None] = []

    def importer(name: str):
        seen_visible.append(os.environ.get("CUDA_VISIBLE_DEVICES"))
        return fake_imports(nemo, FakeHub(tmp_path), FakeTorch([ALLOWED_UUID.removeprefix("GPU-")]))(name)

    t = TyphoonTranscriber(device="cuda", cuda_uuid=ALLOWED_UUID, importer=importer, gpu_query=smi(1))
    t.load()
    assert seen_visible[:2] == [ALLOWED_UUID, ALLOWED_UUID]  # set before torch/NeMo were imported
    assert nemo.loaded == [("typhoon-ai/typhoon-asr-realtime", "cuda:0")]


def test_typhoon_refuses_a_mismatched_or_protected_gpu_before_loading(monkeypatch):
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    nemo = FakeNemo()
    wrong = TyphoonTranscriber(device="cuda", cuda_uuid=ALLOWED_UUID, importer=lambda name: nemo if name.startswith(
        "nemo") else FakeTorch([PROTECTED_GPU_UUID.removeprefix("GPU-")]), gpu_query=smi(1))
    with pytest.raises(GpuSelectionError):
        wrong.load()
    imported: list[str] = []
    protected = TyphoonTranscriber(device="cuda", cuda_uuid=PROTECTED_GPU_UUID,
                                   importer=lambda name: imported.append(name))
    with pytest.raises(GpuSelectionError):
        protected.load()
    assert nemo.loaded == [] and imported == []  # nothing loaded, torch never imported for GPU 3


def test_typhoon_on_cpu_hides_every_gpu(monkeypatch, tmp_path):
    import os

    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    nemo = FakeNemo()
    t = TyphoonTranscriber(importer=fake_imports(nemo, FakeHub(tmp_path), FakeTorch([])))
    t.load()
    assert os.environ["CUDA_VISIBLE_DEVICES"] == "" and nemo.loaded[0][1] == "cpu"
