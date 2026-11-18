"""Text to speech for the agent's lines, with fallbacks (R32).

Order (`MEDX_VOICE_TTS=auto`):
1. **Paxa TTS** (`POST /v1/tts`, `stream: true`, MP3), only for an `external_allowed` session and only with
   `PAXA_API_KEY` set. The MP3 stream is decoded to PCM with **PyAV** (`av`, pinned in pyproject.toml; it
   bundles FFmpeg's MP3 decoder) as the bytes arrive, so playback starts before synthesis ends.
2. **Pre-recorded Thai prompts**: `prompts/manifest.json` maps each fixed line of the intake script to an
   audio file under `prompts/audio/`. No audio is committed; record the files from the synthetic script.
   A line without a file (e.g. a re-ask that names the field) falls through to 3.
3. **Text only**: no audio; the line still goes to the room as a transcript data message.

Every line is also sent as text, whatever speaks it, so the dashboard shows the agent's words.
A `local_only` session never gets Paxa: `make_tts` leaves it out and `PaxaTTS` refuses on every call.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import av
from medx_contracts.common import DataPolicy

from .config import VoiceSettings
from .paxa import PaxaClient, PaxaError
from .policy import SessionRecord, require_external

log = logging.getLogger("medx_voice.tts")

OUT_RATE = 48_000
"""PCM rate the worker publishes to LiveKit."""


@dataclass(frozen=True)
class Line:
    """One thing the agent says: a stable key (for prompt files) and the Thai text."""

    key: str
    text: str


@dataclass(frozen=True)
class Pcm:
    """16-bit little-endian mono PCM."""

    data: bytes
    sample_rate: int = OUT_RATE

    @property
    def samples(self) -> int:
        return len(self.data) // 2


class TextToSpeech(Protocol):
    name: str

    def synthesize(self, line: Line) -> AsyncIterator[Pcm]:
        """PCM for the line. Raises `Unavailable` if this engine can't say it (try the next one)."""
        ...


class Unavailable(Exception):
    """This engine can't say this line; the chain moves on."""


# ---------------------------------------------------------------- decoding (PyAV)


class StreamDecoder:
    """Incremental decoder: compressed bytes in (as they arrive), 16-bit mono PCM at `rate` out.

    A leading ID3v2 tag is skipped, and a packet the decoder can't read is dropped (MP3 decoders resync
    on the next frame). Only if nothing at all decodes does `flush()` raise.
    """

    def __init__(self, codec: str = "mp3", rate: int = OUT_RATE) -> None:
        self._codec = av.CodecContext.create(codec, "r")
        self._resampler = av.AudioResampler(format="s16", layout="mono", rate=rate)
        self.rate = rate
        self._head = b""
        self._head_done = codec != "mp3"
        self._skip = 0
        self._samples = 0
        self._bad = 0

    def _pcm(self, frames) -> list[Pcm]:
        out = []
        for frame in frames:
            for r in self._resampler.resample(frame):
                data = bytes(r.planes[0])[: r.samples * 2]
                if data:
                    out.append(Pcm(data, self.rate))
                    self._samples += len(data) // 2
        return out

    def _decode(self, packet) -> list[Pcm]:
        try:
            return self._pcm(self._codec.decode(packet))
        except av.error.InvalidDataError:
            self._bad += 1
            return []

    def _strip_id3(self, data: bytes) -> bytes:
        if self._head_done:
            return data
        self._head += data
        if len(self._head) < 10:
            return b""
        self._head_done = True
        data, self._head = self._head, b""
        if data[:3] == b"ID3":
            size = (data[6] & 0x7F) << 21 | (data[7] & 0x7F) << 14 | (data[8] & 0x7F) << 7 | (data[9] & 0x7F)
            self._skip = 10 + size + (10 if data[5] & 0x10 else 0)
        return data

    def feed(self, data: bytes) -> list[Pcm]:
        data = self._strip_id3(data)
        if self._skip:
            cut = min(self._skip, len(data))
            data, self._skip = data[cut:], self._skip - cut
        out: list[Pcm] = []
        if data:
            for packet in self._codec.parse(data):
                out += self._decode(packet)
        return out

    def flush(self) -> list[Pcm]:
        out: list[Pcm] = []
        if not self._head_done:  # fewer than 10 bytes in all
            self._head_done, head, self._head = True, self._head, b""
            out += self.feed(head)
        for packet in self._codec.parse(None):
            out += self._decode(packet)
        out += self._decode(None)
        for r in self._resampler.resample(None):
            data = bytes(r.planes[0])[: r.samples * 2]
            if data:
                out.append(Pcm(data, self.rate))
                self._samples += len(data) // 2
        if self._samples == 0 and self._bad:
            raise av.error.InvalidDataError(1094995529, "no decodable audio in the stream")
        return out


def decode_file(path: Path, rate: int = OUT_RATE) -> list[Pcm]:
    """A whole audio file (WAV, MP3, Ogg...) to 16-bit mono PCM chunks."""
    resampler = av.AudioResampler(format="s16", layout="mono", rate=rate)
    out: list[Pcm] = []
    with av.open(str(path)) as container:
        for frame in container.decode(audio=0):
            for r in resampler.resample(frame):
                out.append(Pcm(bytes(r.planes[0])[: r.samples * 2], rate))
    for r in resampler.resample(None):
        out.append(Pcm(bytes(r.planes[0])[: r.samples * 2], rate))
    return [p for p in out if p.data]


# ---------------------------------------------------------------- engines


class PaxaTTS:
    def __init__(self, client: PaxaClient, *, voice: str, model: str, policy: DataPolicy) -> None:
        require_external(policy, "Paxa TTS")
        self.client = client
        self.voice = voice
        self.name = model
        self._policy = policy

    async def synthesize(self, line: Line) -> AsyncIterator[Pcm]:
        require_external(self._policy, "Paxa TTS")
        decoder = StreamDecoder("mp3")
        try:
            async for chunk in self.client.tts_stream(line.text, voice=self.voice, model=self.name):
                for pcm in decoder.feed(chunk):
                    yield pcm
            for pcm in decoder.flush():
                yield pcm
        except (PaxaError, av.error.FFmpegError) as e:
            raise Unavailable(str(e) if isinstance(e, PaxaError) else f"MP3 decode failed: {type(e).__name__}") from None


class PromptFiles:
    """Pre-recorded lines from `prompts/manifest.json`. Only lines whose file exists can be said."""

    name = "prompt-files"

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.files: dict[str, Path] = {}
        manifest = directory / "manifest.json"
        if manifest.is_file():
            entries = json.loads(manifest.read_text("utf-8")).get("prompts", {})
            for key, entry in entries.items():
                path = (directory / entry["file"]).resolve()
                if path.is_relative_to(directory.resolve()) and path.is_file():
                    self.files[key] = path

    def __bool__(self) -> bool:
        return bool(self.files)

    async def synthesize(self, line: Line) -> AsyncIterator[Pcm]:
        path = self.files.get(line.key)
        if path is None:
            raise Unavailable(f"no prompt file for {line.key!r}")
        try:
            chunks = decode_file(path)
        except av.error.FFmpegError as e:
            raise Unavailable(f"prompt file for {line.key!r} can't be decoded: {type(e).__name__}") from None
        for pcm in chunks:
            yield pcm


class Speaker:
    """Tries each engine in order; text-only when none can say the line.

    `say()` yields the PCM chunks of whichever engine worked. An engine that fails before any audio
    came out is skipped for this line; one that fails midway stops the line (half a sentence twice
    would be worse). `characters` counts what was sent to TTS engines, for the usage report.
    """

    def __init__(self, engines: list[TextToSpeech]) -> None:
        self.engines = engines
        self.characters = 0
        self.used: set[str] = set()

    @property
    def names(self) -> list[str]:
        return [e.name for e in self.engines] + ["text-only"]

    async def say(self, line: Line) -> AsyncIterator[Pcm]:
        for engine in self.engines:
            started = False
            try:
                if isinstance(engine, PaxaTTS):
                    self.characters += len(line.text)
                async for pcm in engine.synthesize(line):
                    started = True
                    self.used.add(engine.name)
                    yield pcm
                if started:
                    return
            except Unavailable as e:
                log.warning("tts engine %s could not say %s: %s", engine.name, line.key, e)
                if started:
                    return
        self.used.add("text-only")


def make_tts(settings: VoiceSettings, session: SessionRecord, *, paxa: PaxaClient | None = None) -> Speaker:
    engines: list[TextToSpeech] = []
    want_paxa = settings.tts in ("auto", "paxa")
    if want_paxa and paxa is not None and session.external_allowed:
        engines.append(PaxaTTS(paxa, voice=settings.paxa_voice, model=settings.paxa_tts_model,
                               policy=session.data_policy))
    elif want_paxa and paxa is not None:
        log.info("session %s is %s: Paxa TTS not used", session.session_id, session.data_policy)
    if settings.tts in ("auto", "paxa", "prompts"):
        prompts = PromptFiles(settings.prompts_dir)
        if prompts:
            engines.append(prompts)
    return Speaker(engines)
