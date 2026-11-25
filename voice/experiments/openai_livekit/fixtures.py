"""Generate repeatable local speech fixtures from invented scripts."""

from __future__ import annotations

import array
import hashlib
import json
import random
import subprocess
import tempfile
import unicodedata
import wave
from dataclasses import dataclass
from pathlib import Path

RATE = 24_000
FIELDS = ("medication", "dose_mg", "allergy", "allergy_status")
VOICES = {"th": "Kanya", "en": "Samantha"}


@dataclass(frozen=True)
class Case:
    id: str
    split: str
    segments: list[tuple[str, str]]
    facts: list

    @property
    def language(self) -> str:
        languages = {language for language, _ in self.segments}
        return next(iter(languages)) if len(languages) == 1 else "mix"

    @property
    def text(self) -> str:
        return " ".join(text for _, text in self.segments)


def load_cases() -> list[Case]:
    return [Case(**row) for row in json.loads(Path(__file__).with_name("cases.json").read_text())]


def write_wav(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        out.writeframes(pcm)


def read_wav(path: Path) -> bytes:
    with wave.open(str(path), "rb") as source:
        if (source.getframerate(), source.getsampwidth(), source.getnchannels()) != (RATE, 2, 1):
            raise ValueError(f"Unexpected PCM format in {path}")
        return source.readframes(source.getnframes())


def make_fixture(case: Case, directory: Path, variant: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    fingerprint = hashlib.sha256(
        json.dumps([case.segments, VOICES, RATE, variant, 175, "fixture-v1"], ensure_ascii=False).encode()
    ).hexdigest()[:12]
    target = directory / f"{case.id}-{variant}-{fingerprint}.wav"
    if target.exists():
        return target
    parts = []
    with tempfile.TemporaryDirectory(dir=directory) as temp:
        aiff = Path(temp) / "part.aiff"
        for language, sentence in case.segments:
            subprocess.run(
                ["say", "-v", VOICES[language], "-r", "175", "-o", str(aiff), sentence],
                check=True,
                timeout=15,
            )
            audio = subprocess.check_output(
                ["ffmpeg", "-v", "error", "-i", str(aiff), "-ac", "1", "-ar", str(RATE),
                 "-f", "s16le", "pipe:1"],
                timeout=15,
            )
            aiff.unlink()
            samples = array.array("h", audio)
            # Trim the OS voice's padding for a better speech-end anchor.
            voiced = [index for index, sample in enumerate(samples) if abs(sample) > 300]
            if not voiced:
                raise ValueError(f"No local speech was generated for {case.id} ({language})")
            parts.append(samples[max(0, voiced[0] - 480):voiced[-1] + 1].tobytes())
        pcm = bytes(4800).join(parts)  # 100 ms between code-switched segments
        if variant == "noise":
            rng = random.Random(case.id)
            samples = array.array("h", pcm)
            # Roughly 15 dB RMS SNR, with the seed tied to the fixture.
            amplitude = int((sum(x * x for x in samples) / len(samples)) ** 0.5 * 0.31)
            pcm = array.array(
                "h", (max(-32768, min(32767, x + rng.randint(-amplitude, amplitude))) for x in samples)
            ).tobytes()
        write_wav(Path(temp) / "fixture.wav", pcm)
        (Path(temp) / "fixture.wav").replace(target)
    return target


def transcript_scores(case: Case, hypothesis: str) -> dict:
    def tokens(value: str, words: bool) -> list[str]:
        value = unicodedata.normalize("NFC", value).casefold()
        value = "".join(c if unicodedata.category(c)[0] != "P" else " " for c in value)
        return value.split() if words else list("".join(value.split()))

    words = case.language == "en"
    expected = tokens(case.text, words)
    actual = tokens(hypothesis, words)
    row = list(range(len(actual) + 1))
    for index, item in enumerate(expected, 1):
        next_row = [index]
        for col, predicted in enumerate(actual, 1):
            next_row.append(min(next_row[-1] + 1, row[col] + 1, row[col - 1] + (item != predicted)))
        row = next_row
    return {"metric": "wer" if words else "cer", "edits": row[-1], "reference_units": len(expected)}


def fact_scores(case: Case, calls: list[dict]) -> dict:
    fact_matches = {
        key: len(calls) == 1 and calls[0].get(key) == value
        for key, value in zip(FIELDS, case.facts, strict=True)
    }
    return {"fact_matches": fact_matches, "exact_facts": all(fact_matches.values())}
