"""Speech to text: one small protocol and its adapters (R32).

Audio in is 16-bit little-endian mono PCM at 16 kHz (`SAMPLE_RATE`); the LiveKit transport resamples to it.
Events out are partials (the open utterance so far, may change) and finals (one finished utterance).

Adapters:
- `visai` (default, the ASR pick, R32, 8 Dec 2026): VISAI OpenSpeech offline (`VISAI-AI/visai-openspeech-offline-flash-preview`,
  337M FastConformer encoder with a CTC head and an attention decoder, CC-BY-SA-4.0, ONNX). It runs in VISAI's own
  inference server (`github.com/visai-ai/visai-openspeech-inference-server`, Apache-2.0) on a machine we control,
  so the 3.3 GB model loads once for every session rather than in each job process. This adapter is its client:
  each utterance cut by `ChunkedSTT` goes to `POST /v1/transcribe` as WAV. Default setup: attention decoder with
  beam search and automatic language (the card's Performance setup); forcing `lang=th` made it write English speech
  in Thai script.
- `typhoon`: Typhoon ASR Realtime (`typhoon-ai/typhoon-asr-realtime`, formerly `scb10x/...`), a 114M NeMo
  FastConformer-Transducer, **in the worker process** behind the `asr` extra. CPU is enough. Picked over a
  separate ASR service because it is the simpler of the two that keeps audio on our machines: no extra
  container, port or protocol, and the audio never leaves the worker process. The model card shows only
  file transcription (`ASRModel.transcribe`), no streaming API, so `ChunkedSTT` streams it: an energy VAD
  cuts utterances, the open utterance is re-transcribed every `partial_interval_s` for partials, and once
  more at the end of the utterance for the final.
- `openthai`: `iapp/OpenThai2.0-ASR-Streaming` (0.64B cache-aware streaming FastConformer-RNNT, OpenMDW-1.1).
  Its model card runs live audio through its own reference server (`serve/`, WebSocket `/v1/live`, 16 kHz
  16-bit PCM in 0.5 s chunks, `partial` and `final` replies, `end` then `done`), and warns against
  `model.transcribe()`. So this adapter is a client of that server, run on a machine we control. It needs
  about 6.5 GB of RAM on CPU.
- `paxa`: Paxa STT Lite (`POST /v1/stt`) per utterance behind the same VAD, as R32's bootstrap. External,
  so only for synthetic `external_allowed` sessions; `make_stt` and the client both refuse otherwise.

- `text`: no ASR at all; the patient's answers arrive as typed data messages (`TypedInput`).

Events carry the ASR's own text. `normalize_terms` (terms.py) is applied later, by the session, which keeps
the original next to the normalised text so a reviewer can audit every term substitution.
"""

from __future__ import annotations

import array
import asyncio
import importlib
import importlib.util
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
from collections.abc import AsyncIterable, AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import httpx
from medx_contracts.common import DataPolicy
from medx_gateway.registry import base_url_allowed
from pydantic import SecretStr

from .config import NEMO_STT, VoiceSettings, nemo_model
from .paxa import PaxaClient, check_base_url, pcm_to_wav
from .policy import SessionRecord, require_external

log = logging.getLogger("medx_voice.speech")

SAMPLE_RATE = 16_000
FRAME_MS = 20
FRAME_BYTES = SAMPLE_RATE * FRAME_MS // 1000 * 2  # 16-bit mono


@dataclass(frozen=True)
class SpeechEvent:
    kind: Literal["partial", "final"]
    text: str
    start_s: float | None = None
    end_s: float | None = None


class SpeechToText(Protocol):
    name: str
    """Model name, for the usage report."""
    external: bool
    """True if audio leaves our machines (only allowed for external_allowed sessions)."""

    def stream(self, audio: AsyncIterable[bytes], *, language: str) -> AsyncIterator[SpeechEvent]:
        """16 kHz 16-bit mono PCM in, partial and final events out. Ends after the audio ends."""
        ...


class Transcriber(Protocol):
    """Whole-utterance transcription, for `ChunkedSTT`."""

    name: str
    external: bool

    async def transcribe(self, pcm: bytes, *, language: str) -> str: ...


# ---------------------------------------------------------------- VAD and chunked streaming


def rms(frame: bytes) -> float:
    """Root mean square of 16-bit PCM, scaled to 0..1."""
    samples = array.array("h")
    samples.frombytes(frame[: len(frame) - len(frame) % 2])
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples)) / 32768.0


class ChunkedSTT:
    """Streams a whole-utterance `Transcriber` with an energy VAD.

    - A 20 ms frame with RMS at or above `vad_threshold` is speech.
    - An utterance starts at the first speech frame and ends after `endpoint_silence_s` of silence; it is
      then transcribed once more and emitted as a final (if the text is not empty).
    - While it is open, it is re-transcribed every `partial_interval_s` of audio for a partial
      (`partials=False` skips this, e.g. for a paid API).
    - When the audio ends, an open utterance is finalised.
    """

    def __init__(self, transcriber: Transcriber, *, vad_threshold: float = 0.015, endpoint_silence_s: float = 0.8,
                 partial_interval_s: float = 0.6, partials: bool = True, min_speech_s: float = 0.1) -> None:
        self.transcriber = transcriber
        self.name = transcriber.name
        self.external = transcriber.external
        self.vad_threshold = vad_threshold
        self.endpoint_silence_s = endpoint_silence_s
        self.partial_interval_s = partial_interval_s
        self.partials = partials
        self.min_speech_s = min_speech_s
        self.asr_seconds = 0.0
        """Wall time spent in the transcriber, for the usage report."""

    async def _text(self, pcm: bytes, language: str) -> str:
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            return (await self.transcriber.transcribe(pcm, language=language)).strip()
        finally:
            self.asr_seconds += loop.time() - started

    async def stream(self, audio: AsyncIterable[bytes], *, language: str) -> AsyncIterator[SpeechEvent]:
        frame_s = FRAME_MS / 1000
        pending = b""
        buf = bytearray()
        t = 0.0
        start = 0.0
        speech_s = 0.0
        silence = 0.0
        since_partial = 0.0
        last_partial = ""

        async def finish() -> SpeechEvent | None:
            nonlocal buf, speech_s, silence, since_partial, last_partial
            event = None
            if speech_s >= self.min_speech_s:
                text = await self._text(bytes(buf), language)
                if text:
                    event = SpeechEvent("final", text, start, t)
            buf, speech_s, silence, since_partial, last_partial = bytearray(), 0.0, 0.0, 0.0, ""
            return event

        async for chunk in audio:
            pending += chunk
            while len(pending) >= FRAME_BYTES:
                frame, pending = pending[:FRAME_BYTES], pending[FRAME_BYTES:]
                t += frame_s
                speaking = rms(frame) >= self.vad_threshold
                if not buf and not speaking:
                    continue
                if not buf:
                    start = t - frame_s
                buf += frame
                since_partial += frame_s
                if speaking:
                    speech_s += frame_s
                    silence = 0.0
                else:
                    silence += frame_s
                if silence >= self.endpoint_silence_s:
                    if (event := await finish()) is not None:
                        yield event
                elif self.partials and since_partial >= self.partial_interval_s and speech_s >= self.min_speech_s:
                    since_partial = 0.0
                    text = await self._text(bytes(buf), language)
                    if text and text != last_partial:
                        last_partial = text
                        yield SpeechEvent("partial", text, start, t)
        if buf and (event := await finish()) is not None:
            yield event


# ---------------------------------------------------------------- (a) Typhoon ASR Realtime, in-process

PROTECTED_GPU_UUID = "GPU-ee119897-9e3d-7c79-98dc-b21213969a90"
"""Physical GPU 3 on the team's GPU server. Never used (AGENTS.md hard rule 5, modelharbor-server/AGENTS.md)."""

_GPU_UUID = re.compile(r"^GPU-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


class GpuSelectionError(RuntimeError):
    """The CUDA device choice is refused (not one full allowed UUID, the protected GPU, or a mismatch)."""


def _uuid_key(value: str) -> str:
    return value.strip().lower().removeprefix("gpu-")


def check_gpu_selection(device: str, cuda_uuid: str | None, visible: str | None) -> str | None:
    """The physical GPU UUID to use, or None for CPU (the default). Checked before torch is imported.

    For CUDA, `MEDX_VOICE_CUDA_UUID` must be one full physical UUID (`GPU-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx`)
    of GPU 0, 1 or 2. Ordinals (`3`, `cuda:1`), prefixes (`GPU-ee11`), lists and the protected GPU 3 are refused.
    A `CUDA_VISIBLE_DEVICES` already set to anything else is refused too.
    """
    if device == "cpu":
        return None
    if device != "cuda":
        raise GpuSelectionError("MEDX_VOICE_TYPHOON_DEVICE must be cpu or cuda; device ordinals are refused")
    uuid = (cuda_uuid or "").strip()
    if not _GPU_UUID.match(uuid):
        raise GpuSelectionError("MEDX_VOICE_CUDA_UUID must be one full physical GPU UUID (GPU-xxxxxxxx-...); "
                                "ordinals, prefixes and lists are refused")
    if _uuid_key(uuid) == _uuid_key(PROTECTED_GPU_UUID):
        raise GpuSelectionError("GPU 3 is off-limits; select GPU 0, 1 or 2 by its full UUID")
    if visible is not None and visible.strip() and _uuid_key(visible) != _uuid_key(uuid):
        raise GpuSelectionError("CUDA_VISIBLE_DEVICES is already set to something other than MEDX_VOICE_CUDA_UUID")
    return uuid


ALLOWED_GPU_INDICES = frozenset({0, 1, 2})
"""Physical GPU indices the worker may use (modelharbor-server/AGENTS.md). Never 3."""

GpuQuery = Callable[[], str]
"""Returns `nvidia-smi --query-gpu=index,uuid --format=csv,noheader` output. Tests pass a fake."""


def nvidia_smi_query() -> str:
    """Read-only list of the GPUs' current physical indices and UUIDs. Changes nothing on any GPU."""
    exe = shutil.which("nvidia-smi")
    if exe is None:
        raise GpuSelectionError("nvidia-smi not found; can't confirm the selected GPU's physical index")
    try:
        r = subprocess.run([exe, "--query-gpu=index,uuid", "--format=csv,noheader"], capture_output=True,
                           text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        raise GpuSelectionError(f"nvidia-smi failed ({type(e).__name__})") from None
    if r.returncode != 0:
        raise GpuSelectionError(f"nvidia-smi failed (exit {r.returncode})")
    return r.stdout


def physical_gpu_index(uuid: str, query: GpuQuery = nvidia_smi_query) -> int:
    """The selected GPU's current physical index, from nvidia-smi. Refused unless it is 0, 1 or 2, so GPU 3 is
    never used even if its UUID changes (e.g. a replaced card)."""
    matches: list[int] = []
    for line in query().splitlines():
        index, _, found = (part.strip() for part in line.partition(","))
        if not found:
            continue
        if _uuid_key(found) == _uuid_key(uuid):
            try:
                matches.append(int(index))
            except ValueError:
                raise GpuSelectionError("nvidia-smi gave an unreadable GPU index") from None
    if len(matches) != 1:
        raise GpuSelectionError("MEDX_VOICE_CUDA_UUID is not exactly one GPU listed by nvidia-smi")
    if matches[0] not in ALLOWED_GPU_INDICES:
        raise GpuSelectionError(f"the selected GPU is physical index {matches[0]}; only GPU 0, 1 or 2 may be used "
                                "(GPU 3 is off-limits)")
    return matches[0]


def verify_cuda_device(torch: Any, uuid: str) -> None:
    """After CUDA_VISIBLE_DEVICES=<uuid>: exactly one device is visible and its UUID is the one selected."""
    if not torch.cuda.is_available():
        raise GpuSelectionError("CUDA is not available")
    if torch.cuda.device_count() != 1:
        raise GpuSelectionError("expected exactly one visible GPU")
    got = str(getattr(torch.cuda.get_device_properties(0), "uuid", "") or "")
    if not got or _uuid_key(got) != _uuid_key(uuid):
        raise GpuSelectionError("the visible GPU's UUID does not match MEDX_VOICE_CUDA_UUID")
    if _uuid_key(got) == _uuid_key(PROTECTED_GPU_UUID):
        raise GpuSelectionError("GPU 3 is off-limits")


class TyphoonTranscriber:
    """A NeMo ASR model (Pathumma or Typhoon ASR Realtime) in this process. Needs `uv sync --extra asr`.

    A Hugging Face id whose repo holds a single bare `.nemo` file (Pathumma's does, with a name NeMo's
    `from_pretrained` doesn't expect) is downloaded with `huggingface_hub` and restored from that file.

    NeMo and torch are imported on first use, never at module import, so the base worker stays light.
    The model loads once per job process (`load()`, called from the worker's prewarm). CPU is the default and
    hides every GPU (`CUDA_VISIBLE_DEVICES=""`). For CUDA, the GPU is pinned by its full UUID before torch is
    imported, and its UUID is checked again through torch before NeMo loads anything onto it.
    """

    external = False

    def __init__(self, model: str = "typhoon-ai/typhoon-asr-realtime", device: str = "cpu",
                 cuda_uuid: str | None = None, *, importer: Callable[[str], Any] = importlib.import_module,
                 gpu_query: GpuQuery = nvidia_smi_query) -> None:
        self.name = model.rsplit("/", 1)[-1][:128]
        self._model_id = model
        self._device = device
        self._cuda_uuid = cuda_uuid
        self._import = importer
        self._gpu_query = gpu_query
        self._model: Any = None

    def check(self) -> str | None:
        """The configuration check alone (no imports): the GPU UUID to use, or None for CPU."""
        return check_gpu_selection(self._device, self._cuda_uuid, os.environ.get("CUDA_VISIBLE_DEVICES"))

    def load(self) -> None:
        if self._model is not None:
            return
        uuid = self.check()
        torch_loaded = sys.modules.get("torch")
        if torch_loaded is not None and torch_loaded.cuda.is_initialized():
            raise GpuSelectionError("CUDA was initialised before the GPU was pinned; start a fresh process")
        if uuid:
            physical_gpu_index(uuid, self._gpu_query)  # before CUDA_VISIBLE_DEVICES: index 0, 1 or 2 only
        os.environ["CUDA_VISIBLE_DEVICES"] = uuid or ""  # CPU: no GPU visible at all
        if uuid:
            os.environ["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
        try:
            nemo_asr = self._import("nemo.collections.asr")
            torch = self._import("torch")
        except ImportError as e:
            raise RuntimeError("Typhoon ASR needs the asr extra: cd voice && uv sync --extra asr") from e
        location = "cpu"
        if uuid:
            verify_cuda_device(torch, uuid)
            location = "cuda:0"  # the only visible device, checked above
        path = self._model_id if self._model_id.endswith(".nemo") else self._hub_nemo_file()
        if path:
            model = nemo_asr.models.ASRModel.restore_from(path, map_location=location)
        else:
            model = nemo_asr.models.ASRModel.from_pretrained(self._model_id, map_location=location)
        model.eval()
        self._model = model

    def _hub_nemo_file(self) -> str | None:
        """The local path of the repo's only `.nemo` file (downloaded or from the Hugging Face cache), else None."""
        from pathlib import Path

        hub = self._import("huggingface_hub")
        folder = Path(hub.snapshot_download(self._model_id, allow_patterns=["*.nemo"]))
        files = sorted(folder.glob("*.nemo"))
        return str(files[0]) if len(files) == 1 else None

    def _run(self, pcm: bytes) -> str:
        import numpy as np

        self.load()
        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        out = self._model.transcribe([audio], batch_size=1, verbose=False)
        if isinstance(out, tuple):  # some NeMo versions return (best, all)
            out = out[0]
        first = out[0] if out else ""
        return getattr(first, "text", first) or ""

    async def transcribe(self, pcm: bytes, *, language: str) -> str:
        return await asyncio.to_thread(self._run, pcm)


# ---------------------------------------------------------------- (b) OpenThai2.0-ASR-Streaming, local server

WsConnect = Callable[[str], Any]
"""`websockets.asyncio.client.connect`-compatible: url -> async context manager of a connection."""


class NetworkAsrRefused(PermissionError):
    """A network ASR may not receive this session's audio (local_only and not on the allowlist)."""


def check_network_asr(url: str, policy: DataPolicy, allowlist: list[str] | tuple[str, ...],
                      schemes: tuple[str, ...] = ("ws", "wss")) -> None:
    """local_only audio goes to a network ASR only if its URL is on MEDX_VOICE_LOCAL_ONLY_ALLOWLIST (fail closed)."""
    scheme = url.split(":", 1)[0].lower()
    if scheme not in schemes:
        raise NetworkAsrRefused(f"the network ASR URL must be {' or '.join(f'{x}://' for x in schemes)}")
    if policy is DataPolicy.LOCAL_ONLY and not base_url_allowed(url, list(allowlist)):
        raise NetworkAsrRefused("refused: local_only audio and the ASR URL is not on "
                                "MEDX_VOICE_LOCAL_ONLY_ALLOWLIST")


def no_redirect_connect() -> WsConnect:
    """websockets' client with redirects refused (a 3xx is an error) and no proxy."""
    from websockets.asyncio.client import connect

    class _NoRedirect(connect):
        def process_redirect(self, exc: Exception) -> Exception | str:
            return exc  # never follow: the audio goes to the checked URL or nowhere

    def open_(url: str) -> Any:
        return _NoRedirect(url, max_size=2**20, proxy=None, open_timeout=10)

    return open_


class OpenThaiStreamingSTT:
    """Client of the OpenThai2.0-ASR-Streaming reference server (`serve/`, WebSocket `/v1/live`).

    Protocol from the model card: send `{"mode", "lang", "latency_ms"}` and read the ack; send 16 kHz
    16-bit PCM in 0.5 s binary chunks; send `"end"`; read `partial` / `final` replies until `done`.
    The server must run on a machine we control: for a local_only session its URL must be on
    MEDX_VOICE_LOCAL_ONLY_ALLOWLIST (checked here, on construction and before every stream). Redirects are
    refused and no proxy is used. Reply fields are read tolerantly (`type` or `event`, and `text`).
    """

    external = False

    def __init__(self, url: str, *, policy: DataPolicy = DataPolicy.LOCAL_ONLY,
                 allowlist: list[str] | tuple[str, ...] = (), latency_ms: int = 560,
                 connect: WsConnect | None = None) -> None:
        check_network_asr(url, policy, allowlist)
        self.url = url
        self.name = "OpenThai2.0-ASR-Streaming"
        self.latency_ms = latency_ms
        self._policy = policy
        self._allowlist = tuple(allowlist)
        self._connect = connect

    def _connector(self) -> WsConnect:
        return self._connect if self._connect is not None else no_redirect_connect()

    async def stream(self, audio: AsyncIterable[bytes], *, language: str) -> AsyncIterator[SpeechEvent]:
        check_network_asr(self.url, self._policy, self._allowlist)
        lang = "th-TH" if language.lower().startswith("th") else language
        chunk_bytes = SAMPLE_RATE // 2 * 2  # 0.5 s
        async with self._connector()(self.url) as ws:
            final_uri = getattr(ws, "request", None)
            if final_uri is not None and getattr(final_uri, "path", None) not in (None, _path_of(self.url)):
                raise NetworkAsrRefused("the ASR server answered on another path")
            await ws.send(json.dumps({"mode": "standard", "lang": lang, "latency_ms": self.latency_ms}))
            await ws.recv()

            async def pump() -> None:
                pending = b""
                async for chunk in audio:
                    pending += chunk
                    while len(pending) >= chunk_bytes:
                        await ws.send(pending[:chunk_bytes])
                        pending = pending[chunk_bytes:]
                if pending:
                    await ws.send(pending)
                await ws.send("end")

            sender = asyncio.create_task(pump())
            try:
                while True:
                    raw = await ws.recv()
                    kind, text = _parse_live(raw)
                    if kind == "done":
                        break
                    if kind in ("partial", "final") and text:
                        yield SpeechEvent(kind, text)  # type: ignore[arg-type]
            finally:
                if not sender.done():
                    sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)


def _path_of(url: str) -> str:
    rest = url.split("://", 1)[-1]
    path = "/" + rest.split("/", 1)[1] if "/" in rest else "/"
    return path.split("?", 1)[0] or "/"


def _parse_live(raw: str | bytes) -> tuple[str, str]:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    if raw.strip() == "done":
        return "done", ""
    try:
        msg = json.loads(raw)
    except json.JSONDecodeError:
        return "unknown", ""
    if not isinstance(msg, dict):
        return "unknown", ""
    kind = str(msg.get("type") or msg.get("event") or "")
    text = msg.get("text") or ""
    return kind, text if isinstance(text, str) else ""


# ---------------------------------------------------------------- (e) VISAI OpenSpeech, local server


class VisaiError(RuntimeError):
    """A VISAI ASR call failed. The message holds the HTTP status or error type only, never audio or text."""


class VisaiTranscriber:
    """Client of the VISAI OpenSpeech inference server: `POST /v1/transcribe` with one finished utterance as WAV,
    `{"text": ...}` back. Streamed by `ChunkedSTT`.

    The server must run on a machine we control: for a local_only session its URL must be on
    MEDX_VOICE_LOCAL_ONLY_ALLOWLIST (checked here, on construction and before every request). Redirects are
    refused and no proxy is used, so the audio and the key go to the checked URL or nowhere. The session's
    language is not passed on: `lang` comes from the settings (auto by default)."""

    external = False

    def __init__(self, url: str, *, api_key: SecretStr, policy: DataPolicy = DataPolicy.LOCAL_ONLY,
                 allowlist: list[str] | tuple[str, ...] = (), mode: str = "decoder", decode: str = "beam",
                 lang: str = "auto", timeout_s: float = 20.0, http: httpx.AsyncClient | None = None) -> None:
        self.url = url.rstrip("/")
        self._policy = policy
        self._allowlist = tuple(allowlist)
        check_network_asr(self.url, policy, self._allowlist, schemes=("http", "https"))
        if http is not None and http.follow_redirects:
            raise ValueError("the VISAI client must not follow redirects")
        self._key = api_key
        self._params = {"mode": mode} | ({"decode": decode, "lang": lang} if mode == "decoder" else {})
        self.name = f"visai-{mode}" + (f"-{decode}" if mode == "decoder" else "")
        self._http = http or httpx.AsyncClient(timeout=timeout_s, follow_redirects=False, trust_env=False)

    async def transcribe(self, pcm: bytes, *, language: str) -> str:
        check_network_asr(self.url, self._policy, self._allowlist, schemes=("http", "https"))
        headers = {"Authorization": f"Bearer {self._key.get_secret_value()}", "Content-Type": "audio/wav"}
        try:
            r = await self._http.post(f"{self.url}/v1/transcribe", params=self._params, headers=headers,
                                      content=pcm_to_wav(pcm, SAMPLE_RATE), follow_redirects=False)
        except httpx.HTTPError as e:
            raise VisaiError(f"VISAI ASR request failed: {type(e).__name__}") from None
        if r.status_code != 200:
            raise VisaiError(f"VISAI ASR answered HTTP {r.status_code}")
        try:
            text = r.json()["text"]
        except (ValueError, KeyError, TypeError):
            raise VisaiError("VISAI ASR reply has no text") from None
        if not isinstance(text, str):
            raise VisaiError("VISAI ASR reply text is not a string")
        return text


# ---------------------------------------------------------------- (c) Paxa STT Lite, synthetic sessions only


class PaxaTranscriber:
    external = True

    def __init__(self, client: PaxaClient, *, model: str, policy: DataPolicy) -> None:
        require_external(policy, "Paxa STT")
        self.client = client
        self.name = model
        self._policy = policy

    async def transcribe(self, pcm: bytes, *, language: str) -> str:
        require_external(self._policy, "Paxa STT")
        return await self.client.transcribe(pcm, sample_rate=SAMPLE_RATE, model=self.name, language=language)


# ---------------------------------------------------------------- (d) typed answers, no ASR


class TypedInput:
    """No speech recognition: the patient speaker's answers arrive as typed data messages (topic
    `medx.patient_text`). Nothing leaves the worker."""

    name = "typed-text"
    external = False

    def stream(self, audio: AsyncIterable[bytes], *, language: str) -> AsyncIterator[SpeechEvent]:
        raise RuntimeError("typed input has no audio stream")


# ---------------------------------------------------------------- choice


class SttUnavailable(RuntimeError):
    """The configured STT can't serve this session. `code` is safe to log and report."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def check_stt_ready(settings: VoiceSettings, *, find_spec: Callable[[str], Any] = importlib.util.find_spec,
                    gpu_query: GpuQuery = nvidia_smi_query) -> None:
    """Fail at worker startup, not on the first call, if the configured STT backend can't work at all."""
    if settings.stt in NEMO_STT:
        if find_spec("nemo") is None or find_spec("torch") is None:
            raise SttUnavailable("stt_missing", f"MEDX_VOICE_STT={settings.stt} needs the asr extra "
                                                "(uv sync --extra asr, or build with MEDX_VOICE_EXTRAS=asr)")
        uuid = check_gpu_selection(settings.typhoon_device, settings.cuda_uuid,
                                   os.environ.get("CUDA_VISIBLE_DEVICES"))
        if uuid:
            physical_gpu_index(uuid, gpu_query)
    elif settings.stt == "visai":
        if not settings.visai_url.lower().startswith(("http://", "https://")):
            raise SttUnavailable("stt_bad_url", "MEDX_VOICE_VISAI_URL must be http:// or https://")
        if settings.visai_api_key is None or not settings.visai_api_key.get_secret_value():
            raise SttUnavailable("stt_missing", "MEDX_VOICE_STT=visai needs MEDX_VOICE_VISAI_API_KEY (the server's "
                                                "SPEECH_API_KEY)")
        if not base_url_allowed(settings.visai_url, settings.local_only_allowlist):
            log.warning("MEDX_VOICE_VISAI_URL is not on MEDX_VOICE_LOCAL_ONLY_ALLOWLIST: local_only sessions "
                        "will be refused speech-to-text")
    elif settings.stt == "openthai":
        if not settings.openthai_url.lower().startswith(("ws://", "wss://")):
            raise SttUnavailable("stt_bad_url", "MEDX_VOICE_OPENTHAI_URL must be ws:// or wss://")
        if not base_url_allowed(settings.openthai_url, settings.local_only_allowlist):
            # Not fatal: external_allowed sessions may still use it. local_only sessions are refused per session.
            log.warning("MEDX_VOICE_OPENTHAI_URL is not on MEDX_VOICE_LOCAL_ONLY_ALLOWLIST: local_only sessions "
                        "will be refused speech-to-text")
    elif settings.stt == "paxa":
        if settings.paxa_api_key is None or not settings.paxa_api_key.get_secret_value():
            raise SttUnavailable("stt_missing", "MEDX_VOICE_STT=paxa needs PAXA_API_KEY")
        check_base_url(settings.paxa_base_url, settings.paxa_allowed_hosts)


def make_stt(settings: VoiceSettings, session: SessionRecord, *, paxa: PaxaClient | None = None,
             typhoon: TyphoonTranscriber | None = None) -> SpeechToText:
    """The STT for this session. Paxa only for an external_allowed session with a key; never a fallback.
    Raises SttUnavailable (with a code) if the configured STT may not or can't serve this session."""
    vad = {"vad_threshold": settings.vad_threshold, "endpoint_silence_s": settings.endpoint_silence_s,
           "partial_interval_s": settings.partial_interval_s}
    if settings.stt == "text":
        return TypedInput()
    if settings.stt == "paxa":
        if not session.external_allowed:
            raise SttUnavailable("stt_not_allowed", "STT is Paxa (external) and the session is local_only")
        if paxa is None:
            raise SttUnavailable("stt_missing", "MEDX_VOICE_STT=paxa needs PAXA_API_KEY")
        return ChunkedSTT(PaxaTranscriber(paxa, model=settings.paxa_stt_model, policy=session.data_policy),
                          partials=False, **vad)
    if settings.stt == "visai":
        if settings.visai_api_key is None:
            raise SttUnavailable("stt_missing", "MEDX_VOICE_STT=visai needs MEDX_VOICE_VISAI_API_KEY")
        try:
            return ChunkedSTT(VisaiTranscriber(settings.visai_url, api_key=settings.visai_api_key,
                                               policy=session.data_policy, allowlist=settings.local_only_allowlist,
                                               mode=settings.visai_mode, decode=settings.visai_decode,
                                               lang=settings.visai_lang, timeout_s=settings.visai_timeout_s),
                              **vad)
        except NetworkAsrRefused as e:
            raise SttUnavailable("stt_not_allowed", str(e)) from None
    if settings.stt == "openthai":
        try:
            return OpenThaiStreamingSTT(settings.openthai_url, policy=session.data_policy,
                                        allowlist=settings.local_only_allowlist,
                                        latency_ms=settings.openthai_latency_ms)
        except NetworkAsrRefused as e:
            raise SttUnavailable("stt_not_allowed", str(e)) from None
    return ChunkedSTT(typhoon or TyphoonTranscriber(nemo_model(settings), settings.typhoon_device,
                                                    settings.cuda_uuid), **vad)
