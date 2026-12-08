"""The intake conversation and its extraction to IntakeFields (DESIGN.md C3).

**Dialogue.** A bounded script: at most `max_turns` questions and a time budget (enforced by the session
runner). Next-question selection is rules first:
- slots are asked in a fixed clinical order (chief complaint, onset, severity, associated symptoms,
  allergies, current medicines, past history);
- a slot already covered by an earlier answer (e.g. "ปวดหัวมา 3 วัน" covers onset) is skipped;
- an empty or "don't know" answer gets one re-ask, then the slot is left `uncertain`;
- optionally (`question_help`), the model may pick which *remaining* slot to ask next. It can only choose
  among the script's own questions; it never writes what the agent says. Any other reply is ignored.

**Extraction.** After the conversation, the transcript goes through the Model Gateway (`structured()`, guided
JSON, the Gateway enforces the session's data policy) to an `Extraction`. The model sees the patient's turns
numbered (`[P1]`, `[P2]`...) and returns, per field, a status (`stated`, `none`, `uncertain`, `missing`) and
**per value** its own evidence: the patient turn number and a verbatim quote from that turn. Nothing is kept on
the extractor's word alone (R24 B4, "never invent a value"). Two kinds of check decide:
- **String checks (grounding), for what strings can check.** Each value needs its own evidence; one quote
  never authorizes a whole list. The quote must be in the turn it names, and that turn must be finished (a
  partial, cut-off turn never counts). Every number in a value must appear in its quote (digits, Thai digits or
  number words), and the value's words must come from the quote; a medicine's dose numbers and unit too.
  `raw_text` is the patient's quote. `none` must be quoted from the turn that answered that very question.
- **The meaning check (meaning.py), for what only meaning can decide.** Every value that passed grounding
  becomes a claim (a plain statement about the patient, with its evidence), and a second Gateway call answers
  each: affirmed, denied, unsure or not said. Only `affirmed` keeps the value. This judges negation and its
  scope ("not allergic to aspirin, but allergic to penicillin"), hedging ("คิดว่าแพ้...", "I think..."),
  which medicine a dose or frequency belongs to (each is its own claim), and whether a "no" denies the whole
  field (`none`) or one item. No word lists decide these. If the check fails, nothing is affirmed.
- a slot with only silence keeps no `stated`/`none` value; a slot the patient answered at all is never
  relabelled `missing`;
- `uncertain` and `missing` fields stay empty and are listed in `IntakeFields.missing_fields`
  (`"<field>"` for missing, `"<field>:uncertain"` for uncertain). A list where only some values passed keeps
  those values and is flagged `"<field>:uncertain"` too. Nothing is invented.

**Transcript.** Each patient turn keeps the normalised text (terms.py) and, if normalisation changed it, the
ASR's original next to it (`[ASR: ...]` in `ClinicalText.text`). A turn cut off unfinished (a partial at a turn
timeout, a deadline or a disconnect) is marked `[partial]` and never counts as a finished answer.

IntakeFields v1 has no severity field and no uncertainty marker (C3 is additive only, and the contract is
not ours to change here): a stated severity is kept as a `"severity: ..."` entry in `symptoms`.

**Fallback.** If the Gateway fails or the reply is still malformed after its one repair, the transcript is
saved as the ClinicalText with every field empty and listed in `missing_fields`, plus `extraction_failed`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from difflib import SequenceMatcher
from enum import StrEnum
from typing import Any, Literal, Protocol

from medx_contracts.common import DataPolicy, MedicationEntry
from medx_contracts.data import IntakeFields, Speaker, Utterance
from medx_gateway import CallLink, GatewayError, Problem
from medx_gateway.validation import schema_names
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .backend_client import safe_code
from .meaning import MEANING_CHECK_FAILED, Checked, Claim, Verdict, check
from .tts import Line

log = logging.getLogger("medx_voice.intake")

EXTRACTION_FAILED = "extraction_failed"
PROMPT_REVISION = "voice-intake-3"


class Slot(StrEnum):
    CHIEF_COMPLAINT = "chief_complaint"
    ONSET = "onset"
    SEVERITY = "severity"
    SYMPTOMS = "symptoms"
    ALLERGIES = "allergies"
    MEDICATIONS = "medications"
    PAST_HISTORY = "past_history"


ORDER: tuple[Slot, ...] = tuple(Slot)

# Fixed lines. Keys match prompts/manifest.json (a test checks this). Polite female register (ค่ะ / คะ).
QUESTIONS: dict[Slot, Line] = {
    Slot.CHIEF_COMPLAINT: Line("ask_chief_complaint", "วันนี้มาด้วยอาการอะไรคะ"),
    Slot.ONSET: Line("ask_onset", "อาการนี้เริ่มเป็นตั้งแต่เมื่อไหร่ หรือเป็นมานานเท่าไหร่แล้วคะ"),
    Slot.SEVERITY: Line("ask_severity", "ถ้าให้คะแนนความรุนแรงจาก 0 ถึง 10 ตอนนี้ประมาณเท่าไหร่คะ"),
    Slot.SYMPTOMS: Line("ask_symptoms", "มีอาการอื่นร่วมด้วยไหมคะ เช่น ไข้ คลื่นไส้ อาเจียน หรือเวียนหัว"),
    Slot.ALLERGIES: Line("ask_allergies", "มีประวัติแพ้ยาหรือแพ้อาหารอะไรไหมคะ"),
    Slot.MEDICATIONS: Line("ask_medications", "ตอนนี้ทานยาอะไรอยู่บ้างคะ ทั้งยาประจำและยาที่ซื้อทานเอง"),
    Slot.PAST_HISTORY: Line("ask_past_history", "มีโรคประจำตัวหรือเคยผ่าตัดอะไรมาก่อนไหมคะ"),
}
GREETING = Line("greeting", "สวัสดีค่ะ ดิฉันเป็นผู้ช่วยซักประวัติเบื้องต้น จะถามคำถามสั้น ๆ ก่อนพบพยาบาลนะคะ")
REASK = Line("reask", "ขอโทษค่ะ ช่วยตอบอีกครั้งได้ไหมคะ")
CLOSING = Line("closing", "ขอบคุณค่ะ ข้อมูลนี้จะส่งให้พยาบาลตรวจสอบนะคะ กรุณารอสักครู่ค่ะ")
TIME_UP = Line("time_up", "ขอบคุณค่ะ หมดเวลาซักประวัติแล้ว พยาบาลจะสอบถามเพิ่มเติมนะคะ")
ALL_LINES: tuple[Line, ...] = (GREETING, *QUESTIONS.values(), REASK, CLOSING, TIME_UP)

_UNSURE = re.compile(r"ไม่แน่ใจ|ไม่รู้|ไม่ทราบ|จำไม่ได้|ไม่ค่อยแน่ใจ|ไม่ได้สังเกต|ไม่ได้ยิน|อะไรนะ|ว่ายังไงนะ")
_DURATION = re.compile(
    r"\d+\s*(?:นาที|ชั่วโมง|ชม\.?|วัน|สัปดาห์|อาทิตย์|เดือน|ปี)|"
    r"(?:หนึ่ง|สอง|สาม|สี่|ห้า|หก|เจ็ด|แปด|เก้า|สิบ)\s*(?:นาที|ชั่วโมง|วัน|สัปดาห์|อาทิตย์|เดือน|ปี)|"
    r"เมื่อวาน|เมื่อคืน|เมื่อเช้า|เมื่อกี้|ตั้งแต่|เช้านี้|คืนนี้|เมื่อสองสามวัน"
)
_SEVERITY = re.compile(r"(?<!\d)(?:10|[0-9])\s*(?:/\s*10|เต็ม\s*10|จาก\s*10|ใน\s*10)|ระดับ\s*(?:10|[0-9])|คะแนน\s*(?:10|[0-9])")


class AnswerState(StrEnum):
    OPEN = "open"
    ANSWERED = "answered"
    UNSURE = "unsure"
    NO_ANSWER = "no_answer"


@dataclass
class SlotState:
    asked: int = 0
    state: AnswerState = AnswerState.OPEN
    covered_by_rule: bool = False
    heard_unsure: bool = False
    """The patient said something unsure (or only a cut-off partial) to this slot at least once."""


@dataclass
class Dialogue:
    """Rules-first question selection. The session runner feeds it answers and asks for the next line."""

    max_turns: int = 12
    slots: dict[Slot, SlotState] = field(default_factory=lambda: {s: SlotState() for s in ORDER})
    turns: int = 0
    current: Slot | None = None

    def remaining(self) -> list[Slot]:
        return [s for s in ORDER if self.slots[s].state is AnswerState.OPEN and not self.slots[s].covered_by_rule]

    def next_question(self, suggestion: Slot | None = None) -> Line | None:
        """The next line to ask, or None when the script is done or out of turns.

        `suggestion` (from the model, optional) is used only if it is one of the remaining slots."""
        if self.turns >= self.max_turns:
            return None
        if self.current is not None:  # the last answer was empty or unsure: one re-ask
            self.slots[self.current].asked += 1
            self.turns += 1
            return REASK
        remaining = self.remaining()
        if not remaining:
            return None
        slot = suggestion if suggestion in remaining else remaining[0]
        self.current = slot
        self.slots[slot].asked = 1
        self.turns += 1
        return QUESTIONS[slot]

    def record(self, answer: str | None, *, partial: bool = False) -> None:
        """The patient's answer to the last question (None: nothing said before the turn timeout).

        `partial`: only a cut-off, unfinished fragment was heard. It never counts as an answer."""
        slot = self.current
        if slot is None:
            return
        st = self.slots[slot]
        text = (answer or "").strip()
        if text and not partial and not _UNSURE.search(text):
            st.state = AnswerState.ANSWERED
            self._cover(text)
        else:
            if text:
                st.heard_unsure = True
            if st.asked < 2:
                return  # keep `current`: the next question is the re-ask
            # An unsure answer followed by silence stays unsure; it is not relabelled "no answer".
            st.state = AnswerState.UNSURE if st.heard_unsure else AnswerState.NO_ANSWER
        self.current = None

    def _cover(self, text: str) -> None:
        """Mark later slots an answer already covered, so they aren't asked again."""
        if self.slots[Slot.ONSET].state is AnswerState.OPEN and _DURATION.search(text):
            self.slots[Slot.ONSET].covered_by_rule = True
        if self.slots[Slot.SEVERITY].state is AnswerState.OPEN and _SEVERITY.search(text):
            self.slots[Slot.SEVERITY].covered_by_rule = True

    def unsure_slots(self) -> set[Slot]:
        """Slots the patient answered unsure (or only partly): always `uncertain`."""
        return {s for s, st in self.slots.items()
                if st.state is AnswerState.UNSURE or (st.heard_unsure and st.state is not AnswerState.ANSWERED)}

    def unanswered_slots(self) -> set[Slot]:
        """Slots asked twice with only silence: a model claim there is downgraded, `missing` stays `missing`."""
        return {s for s, st in self.slots.items() if st.state is AnswerState.NO_ANSWER}


# ---------------------------------------------------------------- the transcript the session keeps

PARTIAL_MARK = "[partial]"
"""Prefix of a patient turn that was cut off unfinished (not a final transcript)."""


@dataclass(frozen=True)
class Said:
    """One line of the conversation as the session keeps it."""

    speaker: Speaker
    text: str
    """Normalised (terms.py) text."""
    asr_text: str | None = None
    """The ASR's original text, when normalisation changed it (kept so term substitutions can be audited)."""
    slot: Slot | None = None
    """For a patient turn: the question it answered (None if it came before any question)."""
    partial: bool = False
    """A cut-off, unfinished turn (a partial at a timeout, a deadline or a disconnect)."""
    start_s: float | None = None
    end_s: float | None = None

    def utterance(self) -> Utterance:
        text = f"{PARTIAL_MARK} {self.text}" if self.partial else self.text
        return Utterance(speaker=self.speaker, text=text, start_s=self.start_s, end_s=self.end_s)

    def line(self) -> str:
        """The line in ClinicalText.text: the normalised text, with the ASR original next to it if different."""
        who = "agent" if self.speaker is Speaker.AGENT else self.speaker.value
        text = f"{PARTIAL_MARK} {self.text}" if self.partial else self.text
        return f"{who}: {text}" + (f" [ASR: {self.asr_text}]" if self.asr_text else "")


def patient_turns(said: list[Said]) -> list[Said]:
    """The patient's turns in order; turn n (1-based) is `[Pn]` in the model's transcript."""
    return [s for s in said if s.speaker is Speaker.PATIENT and s.text.strip()]


def transcript_for_model(said: list[Said]) -> str:
    label = {Speaker.AGENT: "เจ้าหน้าที่", Speaker.PATIENT: "ผู้ป่วย", Speaker.NURSE: "พยาบาล",
             Speaker.RELATIVE: "ญาติ"}
    lines: list[str] = []
    n = 0
    for s in said:
        if s.speaker is Speaker.PATIENT and s.text.strip():
            n += 1
            tag = f"[P{n}] {label[s.speaker]}" + (" (partial, cut off, unconfirmed)" if s.partial else "")
        else:
            tag = label[s.speaker]
        lines.append(f"{tag}: {s.text}")
    return "\n".join(lines)


def turns_for_model(said: list[Said]) -> list[dict[str, Any]]:
    """The conversation as data, one entry per line, with the speaker from the session (never from the words):
    a patient who says "เจ้าหน้าที่: ..." is still the patient."""
    who = {Speaker.AGENT: "assistant", Speaker.PATIENT: "patient", Speaker.NURSE: "nurse",
           Speaker.RELATIVE: "relative"}
    out: list[dict[str, Any]] = []
    n = 0
    for s in said:
        entry: dict[str, Any] = {"speaker": who[s.speaker], "text": s.text}
        if s.speaker is Speaker.PATIENT and s.text.strip():
            n += 1
            entry["turn"] = n
            if s.partial:
                entry["partial"] = True
        out.append(entry)
    return out


# ---------------------------------------------------------------- extraction schema (model reply)

FieldStatus = Literal["stated", "none", "uncertain", "missing"]


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    turn: int = Field(ge=1, le=500, description="The patient turn number N of [PN].")
    quote: str = Field(min_length=1, max_length=300, description="The patient's exact words in that turn.")


class TextField(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: FieldStatus
    value: str | None = Field(default=None, max_length=300)
    evidence: Evidence | None = None


class ListItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: str = Field(min_length=1, max_length=200)
    evidence: Evidence


class ListField(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: FieldStatus
    items: list[ListItem] = Field(default_factory=list, max_length=20)
    evidence: Evidence | None = Field(default=None, description="For status 'none': the patient's 'no' answer.")


class MedItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    dose_value: float | None = Field(default=None, ge=0)
    dose_unit: str | None = Field(default=None, max_length=32)
    frequency: str | None = Field(default=None, max_length=64)
    evidence: Evidence


class MedsField(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: FieldStatus
    items: list[MedItem] = Field(default_factory=list, max_length=20)
    evidence: Evidence | None = None


class Extraction(BaseModel):
    """What the model returns. Validated, then checked against the patient's turns by `to_intake`."""

    model_config = ConfigDict(extra="forbid")

    chief_complaint: TextField
    onset: TextField
    severity: TextField
    symptoms: ListField
    allergies: ListField
    medications: MedsField
    past_history: ListField


SCHEMA = Extraction.model_json_schema()


class NextSlot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    next: str


# ---------------------------------------------------------------- grounding rules

_SPACE = re.compile(r"\s+")


def _squash(text: str) -> str:
    return _SPACE.sub("", text).lower()


def grounded(evidence: str | None, text: str) -> bool:
    """True if the quote appears in the text (spaces and case ignored)."""
    if not evidence or not evidence.strip():
        return False
    quote = _squash(evidence)
    return len(quote) >= 2 and quote in _squash(text)


def _locate(text: str, quote: str) -> tuple[int, int] | None:
    """The span of `quote` in `text`, matching with spaces and case ignored."""
    chars: list[str] = []
    index: list[int] = []
    for i, c in enumerate(text):
        if not c.isspace():
            chars.append(c.lower())
            index.append(i)
    q = _squash(quote)
    if len(q) < 2:
        return None
    k = "".join(chars).find(q)
    if k < 0:
        return None
    return index[k], index[k + len(q) - 1] + 1


NEAR_MIN_CHARS = 8
NEAR_MIN_RATIO = 0.9
NEAR_MAX_EDITS = 2


def _near(text: str, quote: str) -> tuple[int, int] | None:
    """The span of `text` that `quote` copies with a slip or two (the model wrote "ฉันกืน" for "ฉันกิน"), or None.

    Only for quotes of at least NEAR_MIN_CHARS characters, with at most NEAR_MAX_EDITS characters different and a
    single best match. The caller then uses the turn's own words, never the model's copy, so every later check
    (value, dose, the meaning check) reads what the patient said."""
    chars: list[str] = []
    index: list[int] = []
    for i, c in enumerate(text):
        if not c.isspace():
            chars.append(c.lower())
            index.append(i)
    squashed, q = "".join(chars), _squash(quote)
    if len(q) < NEAR_MIN_CHARS:
        return None
    best: tuple[float, int, int] | None = None
    tie = False
    for size in range(max(1, len(q) - NEAR_MAX_EDITS), len(q) + NEAR_MAX_EDITS + 1):
        for k in range(len(squashed) - size + 1):
            m = SequenceMatcher(None, q, squashed[k:k + size], autojunk=False)
            edits = max(len(q), size) - sum(b.size for b in m.get_matching_blocks())
            if edits > NEAR_MAX_EDITS:
                continue
            ratio = m.ratio()
            if best is None or ratio > best[0]:
                best, tie = (ratio, k, size), False
            elif ratio == best[0] and (k, size) != best[1:] and not (abs(k - best[1]) <= NEAR_MAX_EDITS):
                tie = True
    if best is None or tie or best[0] < NEAR_MIN_RATIO:
        return None
    _, k, size = best
    return index[k], index[k + size - 1] + 1


_THAI_DIGITS = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")
_TH_UNITS = {"หนึ่ง": 1, "เอ็ด": 1, "สอง": 2, "ยี่": 2, "สาม": 3, "สี่": 4, "ห้า": 5, "หก": 6, "เจ็ด": 7, "แปด": 8,
             "เก้า": 9}
_U = "หนึ่ง|เอ็ด|สอง|สาม|สี่|ห้า|หก|เจ็ด|แปด|เก้า"
_TH_NUMBER = re.compile(rf"(?:(?P<hd>{_U})?(?P<h>ร้อย))?(?:(?P<td>{_U}|ยี่)?(?P<t>สิบ))?(?P<u>{_U})?")
_EN_NUMBER = re.compile(r"\b(one|two|three|four|five|six|seven|eight|nine|ten|half)\b", re.IGNORECASE)
_EN_VALUES = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
              "ten": 10, "half": 0.5}
_DIGITS = re.compile(r"\d[\d,]*(?:\.\d+)?")


def numbers(text: str) -> set[float]:
    """Every number in the text: digits (Thai or Arabic), Thai number words (up to hundreds), English words."""
    text = text.translate(_THAI_DIGITS)
    out = {float(m.group(0).replace(",", "")) for m in _DIGITS.finditer(text) if m.group(0).replace(",", "")}
    for m in _TH_NUMBER.finditer(text):
        if not m.group(0):
            continue
        value = 0
        if m.group("h"):
            value += _TH_UNITS.get(m.group("hd") or "หนึ่ง", 1) * 100
        if m.group("t"):
            value += _TH_UNITS.get(m.group("td") or "หนึ่ง", 1) * 10
        if m.group("u"):
            value += _TH_UNITS[m.group("u")]
        out.add(float(value))
    out |= {float(_EN_VALUES[m.group(1).lower()]) for m in _EN_NUMBER.finditer(text)}
    return out


def numbers_supported(value: str, quote: str) -> bool:
    """B4: every number in the value appears in the quote."""
    return numbers(value) <= numbers(quote)


_NOT_LETTERS = re.compile(r"[\s\d๐-๙/()\[\].,:;\-–_'\"!?%+*]")
_NUMBER_WORDS = re.compile(rf"{_U}|ยี่|สิบ|ร้อย|\b(?:one|two|three|four|five|six|seven|eight|nine|ten|half)\b",
                           re.IGNORECASE)


def _coverage(value: str, quote: str) -> float:
    """Share of the value's letters found in the quote as runs of 2+ characters."""
    v = _NOT_LETTERS.sub("", _NUMBER_WORDS.sub("", value)).lower()
    q = _squash(quote)
    if not v:
        return 1.0
    i = covered = 0
    while i < len(v):
        best = 0
        for j in range(len(v), i + 1, -1):
            if v[i:j] in q:
                best = j - i
                break
        if best >= 2:
            covered += best
            i += best
        else:
            i += 1
    return covered / len(v)


def value_supported(value: str, quote: str) -> bool:
    """The value's numbers are in the quote and its words come from the quote (B4)."""
    return bool(value.strip()) and numbers_supported(value, quote) and _coverage(value, quote) >= 0.85


# Unit words, by unit. Every spelling in a group means the same unit. Units we don't use for doses (kg, mg/ml)
# are listed so that "กรัม" in "กิโลกรัม" or "mg" in "mg/ml" can't be read as g or mg.
_UNIT_GROUPS: tuple[tuple[str, ...], ...] = (
    ("mg", "mgs", "มก", "มก.", "มิลลิกรัม", "milligram", "milligrams"),
    ("g", "gm", "gram", "grams", "กรัม"),
    ("mcg", "µg", "ug", "microgram", "micrograms", "ไมโครกรัม"),
    ("ml", "มล", "มล.", "มิลลิลิตร", "ซีซี", "cc", "milliliter", "milliliters", "millilitre", "millilitres"),
    ("tab", "tabs", "tablet", "tablets", "เม็ด"),
    ("unit", "units", "iu", "ยูนิต", "หน่วย"),
    ("kg", "กิโลกรัม", "กิโล", "kilogram", "kilograms"),
    ("mg/ml",), ("mg/kg", "มิลลิกรัมต่อกิโลกรัม"), ("mcg/kg",), ("mg/day",),
)
_UNIT_GROUP = {a: frozenset(g) for g in _UNIT_GROUPS for a in g}
_KNOWN_UNITS = sorted(_UNIT_GROUP, key=len, reverse=True)
_THAI_GAP = re.compile(r"(?<=[฀-๿])\s+(?=[฀-๿])")
_AMOUNT_DIGITS = re.compile(r"(?<![\d.,/])(?:\d[\d,]*(?:\.\d+)?|\.\d+)(?!\s*/\s*\d)")
_ASCII_LETTER = re.compile(r"[a-z/]")
_PER = re.compile(r"\s*(?:/|per\b|ต่อ)")
# A number word right before an amount makes it part of a larger number ("twenty five", "สองพันห้าร้อย",
# "สองจุดห้า"): not a whole amount, so it grounds nothing.
_WORD_BEFORE_EN = re.compile(r"(?:\b(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|"
                             r"and|point|\w+teen)|[\d.])[\s-]*$")
_WORD_BEFORE_TH = re.compile(rf"(?:พัน|หมื่น|แสน|ล้าน|จุด|ร้อย|สิบ|{_U}|[\d.])\s*$")


def _amounts(text: str) -> list[tuple[int, int, float]]:
    """(start, end, value) of every amount in the text: digits (a leading "." too), Thai number words, English
    number words. The text is already lowercased with Thai digits translated (same length)."""
    found: list[tuple[int, int, float]] = []
    for m in _AMOUNT_DIGITS.finditer(text):
        digits = m.group(0).replace(",", "")
        if digits and digits != ".":
            found.append((m.start(), m.end(), float(digits)))
    for m in _TH_NUMBER.finditer(text):
        if m.group(0) and not _WORD_BEFORE_TH.search(text, 0, m.start()):
            value = 0
            if m.group("h"):
                value += _TH_UNITS.get(m.group("hd") or "หนึ่ง", 1) * 100
            if m.group("t"):
                value += _TH_UNITS.get(m.group("td") or "หนึ่ง", 1) * 10
            if m.group("u"):
                value += _TH_UNITS[m.group("u")]
            found.append((m.start(), m.end(), float(value)))
    found += [(m.start(), m.end(), float(_EN_VALUES[m.group(1).lower()])) for m in _EN_NUMBER.finditer(text)
              if not _WORD_BEFORE_EN.search(text, 0, m.start())]
    return found


def _unit_at(text: str, i: int, extra: str | None) -> tuple[str, int] | None:
    """The whole unit word starting at `i` (after spaces), longest first, and where it ends, or None. A Latin
    unit must end before any Latin letter, and no unit may be followed by "/", "per" or "ต่อ" (a compound unit
    such as "mg / mL" is not mg)."""
    while i < len(text) and text[i].isspace():
        i += 1
    for u in ([extra] if extra else []) + _KNOWN_UNITS:
        end = i + len(u)
        if (text.startswith(u, i) and (not u.isascii() or end == len(text) or not _ASCII_LETTER.match(text[end]))
                and not _PER.match(text, end)):
            return u, end
    return None


def _dose_text(text: str) -> str:
    return _THAI_GAP.sub("", text.lower()).translate(_THAI_DIGITS)


def dose_said(quote: str, value: float, unit: str, after: str = "") -> bool:
    """The quote says this whole amount with this whole unit right after it ("500 mg", "ห้าร้อยมิลลิกรัม", ".5 mg"):
    not "500 mg/ml", not "500 กิโลกรัม" for g, not 5 out of ".5", "1/2" or "twenty five". `after` is the rest of
    the turn, so a quote cut off at "500 mg" of "500 mg/mL" is still read as mg/mL. Which medicine the dose
    belongs to is for the meaning check."""
    u = unit.strip().lower()
    if not u:
        return False
    group = _UNIT_GROUP.get(u, frozenset({u}))
    text = _dose_text(quote)
    full = text + _dose_text(after)
    extra = None if u in _UNIT_GROUP else u
    for start, end, v in _amounts(full):
        if start >= len(text) or abs(v - value) >= 1e-9:
            continue
        found = _unit_at(full, end, extra)
        if found is not None and found[0] in group and found[1] <= len(text):
            return True
    return False


def unit_as_said(quote: str, value: float, unit: str, after: str = "") -> str | None:
    """The unit word the quote has right after this amount, if the model's unit is a near-copy of it (it wrote
    "มิลลิกกรัม" for "มิลลิกรัม"). The saved unit is then the patient's word, and dose_said checks it as usual."""
    u = unit.strip().lower()
    if not u:
        return None
    text = _dose_text(quote)
    full = text + _dose_text(after)
    for start, end, v in _amounts(full):
        if start >= len(text) or abs(v - value) >= 1e-9:
            continue
        found = _unit_at(full, end, None)
        if found is not None and found[1] <= len(text) and SequenceMatcher(None, u, found[0]).ratio() >= 0.85:
            return found[0]
    return None


def split_dose(value: float | None, unit: str | None) -> tuple[float | None, str | None]:
    """The extractor sometimes puts the whole spoken dose in the unit and no value ("ห้ามิลลิกรัม", "500 mg").
    Split it into (5, "มิลลิกรัม") only when the unit is exactly one amount and one known unit; otherwise unchanged.
    The pair is then checked against the quote like any other dose (dose_said) and by the meaning check."""
    if value is not None or not unit:
        return value, unit
    text = _dose_text(unit.strip())
    found = _amounts(text)
    if len(found) != 1 or text[:found[0][0]].strip():
        return value, unit
    at = _unit_at(text, found[0][1], None)
    if at is None or text[at[1]:].strip():
        return value, unit
    return found[0][2], at[0]


def _number_text(value: float) -> str:
    """The dose as stated in the claim and saved: the exact value, never rounded or in e-notation."""
    text = format(Decimal(repr(float(value))), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


# Hedge and negation words. Not used to judge meaning (the meaning check does that, meaning.py); correction.py uses
# them to keep a name fix away from any word that could change what the patient said.
_HEDGE_TH = re.compile(r"คิดว่า|น่าจะ|อาจจะ|อาจ(?!ารย์)|ไม่แน่ใจ|ไม่ค่อยแน่ใจ|มั้ง|มั๊ง|เหมือนจะ|หรือเปล่า|รึเปล่า|"
                       r"จำไม่ได้|ไม่รู้|ไม่ทราบ|สงสัยว่า")
_HEDGE_EN = re.compile(r"\b(?:i think|i guess|maybe|probably|perhaps|might|not sure|unsure|i don'?t know|"
                       r"i'?m not certain|possibly)\b", re.IGNORECASE)
_NEG_EN = re.compile(r"\b(?:no|not|never|none|nothing|without|don'?t|doesn'?t|didn'?t|isn'?t|aren'?t|"
                     r"haven'?t|hasn'?t)\b", re.IGNORECASE)


# ---------------------------------------------------------------- statements for the meaning check

_TEXT_STATEMENT = {
    Slot.CHIEF_COMPLAINT: "The patient's main complaint today is",
    Slot.ONSET: "The problem started, or has lasted,",
    Slot.SEVERITY: "The patient rates the severity now as",
}
_LIST_STATEMENT = {
    Slot.SYMPTOMS: "The patient has this symptom now",
    Slot.ALLERGIES: "The patient is allergic to",
    Slot.PAST_HISTORY: "The patient has, or had, this illness or surgery",
}
_NONE_STATEMENT = {
    Slot.SYMPTOMS: "The patient has no other symptoms at all.",
    Slot.ALLERGIES: "The patient has no drug or food allergies at all.",
    Slot.MEDICATIONS: "The patient takes no medicines at all.",
    Slot.PAST_HISTORY: "The patient has no past illnesses or surgeries at all.",
}


@dataclass
class _Rules:
    """String checks (grounding) plus the meaning check's verdicts.

    With `verdicts` None it collects the claims to check instead: every grounded value counts as affirmed for
    now, so a medicine's dose and frequency are collected too. The same code then decides with the verdicts, so
    what was asked and what is decided can't drift apart."""

    turns: list[Said]
    unanswered: set[Slot]
    verdicts: Mapping[str, Verdict] | None = None
    claims: list[Claim] = field(default_factory=list)

    def quote(self, ev: Evidence | None) -> tuple[str, str, str, Said] | None:
        """(before, quote, after, turn) if the quote is in the finished patient turn it names."""
        if ev is None or not 1 <= ev.turn <= len(self.turns):
            return None
        turn = self.turns[ev.turn - 1]
        if turn.partial:
            return None
        span = _locate(turn.text, ev.quote) or _near(turn.text, ev.quote)
        if span is None:
            return None
        s, e = span
        return turn.text[:s], turn.text[s:e], turn.text[e:], turn

    def grounded_quote(self, ev: Evidence | None, value: str | None) -> str | None:
        """The quote, if it is in its finished turn and the value's numbers and words come from it."""
        found = self.quote(ev)
        if found is None or not value or not value_supported(value, found[1]):
            return None
        return found[1]

    def affirmed(self, claim_id: str, statement: str, ev: Evidence) -> bool:
        if self.verdicts is None:
            found = self.quote(ev)  # the turn's own words, also when the model's copy had a slip
            self.claims.append(Claim(claim_id, statement, ev.turn, found[1] if found else ev.quote))
            return True
        return self.verdicts.get(claim_id) is Verdict.AFFIRMED

    def none_ok(self, ev: Evidence | None, slot: Slot) -> bool:
        """'None' needs its evidence in the turn that answered this very question, and the meaning check must
        agree that the patient denied the whole field ("ไม่แพ้ penicillin แต่แพ้ amoxicillin" denies one item)."""
        found = self.quote(ev)
        if found is None or ev is None or found[3].slot is not slot:
            return False
        return self.affirmed(f"{slot.value}.none", _NONE_STATEMENT[slot], ev)

    def answered(self, slot: Slot) -> bool:
        return any(t.slot is slot for t in self.turns)


# ---------------------------------------------------------------- extraction result


@dataclass
class IntakeResult:
    fields: IntakeFields
    extracted_ok: bool
    statuses: dict[str, str]
    call_ids: list[str] = field(default_factory=list)
    tokens_in: int | None = None
    tokens_out: int | None = None
    model: str | None = None


def failed_fields(reason: str = EXTRACTION_FAILED) -> IntakeFields:
    """Every field empty and flagged: the transcript is saved, but nothing is claimed from it."""
    return IntakeFields(missing_fields=[*(s.value for s in ORDER), reason])


def _text(rules: _Rules, slot: Slot, f: TextField) -> tuple[str, str | None]:
    if f.status == "stated":
        if (f.evidence is not None and rules.grounded_quote(f.evidence, f.value) is not None
                and rules.affirmed(slot.value, f"{_TEXT_STATEMENT[slot]}: {f.value}", f.evidence)):
            return "stated", (f.value or "").strip()
        return "uncertain", None
    if f.status == "none":
        return "uncertain", None  # a text field can't be "none"; let the nurse ask
    return f.status, None


def _list(rules: _Rules, slot: Slot, f: ListField) -> tuple[str, list[str]]:
    if f.status == "stated":
        kept = [i.value.strip() for n, i in enumerate(f.items)
                if rules.grounded_quote(i.evidence, i.value) is not None
                and rules.affirmed(f"{slot.value}.{n}", f"{_LIST_STATEMENT[slot]}: {i.value}", i.evidence)]
        if not kept:
            return "uncertain", []
        return ("stated" if len(kept) == len(f.items) else "partly_stated"), kept
    if f.status == "none":
        return ("none", []) if not f.items and rules.none_ok(f.evidence, slot) else ("uncertain", [])
    return f.status, []


def _med(rules: _Rules, n: int, m: MedItem) -> tuple[MedicationEntry | None, bool]:
    """The entry with only what the patient affirmed, and whether everything the model said was kept.

    The name, the dose and the frequency are separate claims: the dose's numbers and unit must be in the quote,
    and the meaning check decides whether they are this medicine's ("metformin 250 mg and amoxicillin 500 mg"
    never gives metformin 500 mg)."""
    quote = rules.grounded_quote(m.evidence, m.name)
    found = rules.quote(m.evidence)
    m_value, m_unit = split_dose(m.dose_value, m.dose_unit)
    after = found[2] if found else ""
    if quote is None or not rules.affirmed(f"medications.{n}", f"The patient currently takes: {m.name}",
                                           m.evidence):
        return None, False
    clean = True
    dose_value: float | None = None
    dose_unit: str | None = None
    if m_value is not None or m_unit:
        unit = (m_unit or "").strip()
        if m_value is not None and unit and not dose_said(quote, m_value, unit, after):
            unit = unit_as_said(quote, m_value, unit, after) or unit
        dose = f"{_number_text(m_value)} {unit}" if m_value is not None else ""
        if (m_value is not None and unit and dose_said(quote, m_value, unit, after)
                and rules.affirmed(f"medications.{n}.dose", f"The patient's dose of {m.name} is {dose}", m.evidence)):
            dose_value, dose_unit = m_value, unit  # exactly the pair the meaning check affirmed
        else:
            clean = False  # never a dose or unit the patient didn't say for this medicine
    frequency: str | None = None
    if m.frequency:
        if value_supported(m.frequency, quote) and rules.affirmed(
                f"medications.{n}.frequency", f"The patient takes {m.name}: {m.frequency}", m.evidence):
            frequency = m.frequency.strip()
        else:
            clean = False
    return MedicationEntry(name=m.name.strip(), dose_value=dose_value, dose_unit=dose_unit, frequency=frequency,
                           raw_text=quote.strip()), clean


def _meds(rules: _Rules, f: MedsField) -> tuple[str, list[MedicationEntry]]:
    if f.status == "stated":
        results = [_med(rules, n, m) for n, m in enumerate(f.items)]
        kept = [e for e, _ in results if e is not None]
        if not kept:
            return "uncertain", []
        return ("stated" if all(ok for _, ok in results) else "partly_stated"), kept
    if f.status == "none":
        ok = not f.items and rules.none_ok(f.evidence, Slot.MEDICATIONS)
        return ("none", []) if ok else ("uncertain", [])
    return f.status, []


def _decide(ext: Extraction, rules: _Rules) -> tuple[IntakeFields, dict[str, str]]:
    decided: dict[Slot, tuple[str, Any]] = {
        Slot.CHIEF_COMPLAINT: _text(rules, Slot.CHIEF_COMPLAINT, ext.chief_complaint),
        Slot.ONSET: _text(rules, Slot.ONSET, ext.onset),
        Slot.SEVERITY: _text(rules, Slot.SEVERITY, ext.severity),
        Slot.SYMPTOMS: _list(rules, Slot.SYMPTOMS, ext.symptoms),
        Slot.ALLERGIES: _list(rules, Slot.ALLERGIES, ext.allergies),
        Slot.MEDICATIONS: _meds(rules, ext.medications),
        Slot.PAST_HISTORY: _list(rules, Slot.PAST_HISTORY, ext.past_history),
    }
    statuses: dict[str, str] = {}
    missing: list[str] = []
    values: dict[Slot, Any] = {}
    for slot in ORDER:
        status, value = decided[slot]
        if slot in rules.unanswered and status in ("stated", "partly_stated", "none"):
            status = "uncertain"  # only silence was heard for this question
        elif status == "missing" and rules.answered(slot):
            status = "uncertain"  # the patient said something to this question: not "missing"
        if status in ("uncertain", "missing"):
            value = [] if isinstance(value, list) else None
        statuses[slot.value] = status
        if status in ("uncertain", "partly_stated"):
            missing.append(f"{slot.value}:uncertain")
        elif status == "missing":
            missing.append(slot.value)
        values[slot] = value
    symptoms = list(values[Slot.SYMPTOMS] or [])
    if values[Slot.SEVERITY]:
        symptoms.append(f"severity: {values[Slot.SEVERITY]}")
    fields = IntakeFields(chief_complaint=values[Slot.CHIEF_COMPLAINT], onset=values[Slot.ONSET], symptoms=symptoms,
                          allergies=values[Slot.ALLERGIES] or [], medications=values[Slot.MEDICATIONS] or [],
                          past_history=values[Slot.PAST_HISTORY] or [], missing_fields=missing)
    return fields, statuses


def claims_for(ext: Extraction, said: list[Said], unanswered: set[Slot] | None = None) -> list[Claim]:
    """The grounded values to send to the meaning check, one claim each."""
    rules = _Rules(patient_turns(said), set(unanswered or ()))
    _decide(ext, rules)
    return rules.claims


def to_intake(ext: Extraction, said: list[Said], verdicts: Mapping[str, Verdict],
              unanswered: set[Slot] | None = None) -> tuple[IntakeFields, dict[str, str]]:
    """Apply the rules and the meaning check's verdicts (module docstring). Returns the fields and each field's
    final status. A value is kept only if it is grounded and its claim was `affirmed`."""
    return _decide(ext, _Rules(patient_turns(said), set(unanswered or ()), dict(verdicts)))


# ---------------------------------------------------------------- Gateway calls


class StructuredGateway(Protocol):
    """The part of `medx_gateway.Gateway` the worker uses."""

    async def structured(self, provider: Any, messages: list[dict[str, Any]], *, validate: Any, schema: dict,
                         schema_name: str, inputs: list | tuple = (), data_policy: DataPolicy | None = None,
                         params: dict[str, Any] | None = None, retries: int = 1, max_calls: int | None = None,
                         call_id_sink: list[str] | None = None, attachments: Any = (), link: Any = None,
                         prompt_revision: str | None = None) -> Any: ...


SYSTEM = (
    "You extract intake fields from a Thai triage conversation between an intake assistant and a patient. "
    "The patient's turns are numbered [P1], [P2], ... Use only what the patient said. Never guess or add "
    "anything: no dose, unit, frequency or number the patient did not say. For each field give a status: "
    "'stated' (the patient said it), 'none' (the patient clearly said there is none, e.g. no drug allergy), "
    "'uncertain' (the patient was unsure or hedged, e.g. 'I think' / 'คิดว่า' / 'น่าจะ', contradicted themselves, "
    "or the words are unclear or cut off), 'missing' (not discussed). Every value (each list item, each "
    "medicine) needs its own evidence: the turn number and the patient's exact words in that turn, copied "
    "character for character. For a medicine, dose_value is the number only, in digits (ห้า = 5, ห้าร้อย = 500, "
    "two point five = 2.5), and dose_unit the unit only (mg, มิลลิกรัม, tablet). For 'none', "
    "give the patient's 'no' answer as evidence. A turn marked partial is cut off: never use it for 'stated' "
    "or 'none'. Keep values short, in the patient's language; keep English medical terms (CT, X-ray, MRI, ECG, "
    "drug names) in English. Severity is the patient's score or words, e.g. '7/10'. Reply with JSON only."
)


def _validator(raw: str) -> tuple[Extraction | None, Any]:
    try:
        return Extraction.model_validate_json(raw), None
    except ValidationError as e:
        return None, Problem.from_validation_error(e, schema_names(SCHEMA))


async def extract(gateway: StructuredGateway, provider: str, said: list[Said], *,
                  policy: DataPolicy, session_id: str, unanswered: set[Slot] | None = None,
                  language: str = "th", check_provider: str | None = None,
                  deadline: float | None = None, fallback: list[IntakeResult] | None = None) -> IntakeResult:
    """Transcript -> IntakeFields through the Gateway: extraction, then the meaning check (meaning.py) on the
    grounded values, by `check_provider` (default: the same Provider). Never raises for a model or Gateway
    problem. If the meaning check fails, nothing is affirmed: every proposed value is left out, the fields are
    `uncertain` and `meaning_check_failed` is in `missing_fields`.

    `deadline` (event loop time) is when the caller stops waiting. The check stops `CHECK_MARGIN_S` before it,
    so a slow check fails closed here instead of losing the extraction to the caller's timeout. If the caller's
    timeout still wins (Gateway cleanup can outlast the margin), `fallback` already holds that fail-closed result:
    it is appended as soon as the extraction is in, before the check starts."""
    if not patient_turns(said):
        return IntakeResult(failed_fields("no_patient_speech"), False, {})
    ids: list[str] = []
    transcript = transcript_for_model(said)
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": f"Language: {language}\nConversation:\n{transcript}"},
    ]
    try:
        r = await gateway.structured(
            provider, messages, validate=_validator, schema=SCHEMA, schema_name="voice_intake",
            data_policy=policy, call_id_sink=ids, link=CallLink(voice_session_id=session_id),
            prompt_revision=PROMPT_REVISION,
        )
        ext = r.value if isinstance(r.value, Extraction) else Extraction.model_validate(r.value)
        claims = claims_for(ext, said, unanswered)
    except (GatewayError, ValidationError, TypeError, ValueError) as e:
        # Codes and types only: never the model's or the patient's words.
        log.warning("extraction failed for %s: %s %s", session_id, type(e).__name__,
                    safe_code(getattr(e, "code", None)) or "")
        return IntakeResult(failed_fields(), False, {}, call_ids=ids)
    usage = getattr(r, "usage", None)
    tokens = (getattr(usage, "prompt_tokens", None), getattr(usage, "completion_tokens", None))
    if fallback is not None:
        closed, closed_statuses = to_intake(ext, said, {}, unanswered)
        closed = closed.model_copy(update={"missing_fields": [*closed.missing_fields, MEANING_CHECK_FAILED]})
        fallback.append(IntakeResult(closed, True, closed_statuses, call_ids=list(ids), tokens_in=tokens[0],
                                     tokens_out=tokens[1], model=provider))
    checked = await _check_in_time(gateway, check_provider or provider, said, claims, policy=policy,
                                   session_id=session_id, language=language, deadline=deadline)
    fields, statuses = to_intake(ext, said, checked.verdicts, unanswered)
    if not checked.ok:
        fields = fields.model_copy(update={"missing_fields": [*fields.missing_fields, MEANING_CHECK_FAILED]})

    def plus(a: int | None, b: int | None) -> int | None:
        return None if a is None and b is None else (a or 0) + (b or 0)

    return IntakeResult(fields, True, statuses, call_ids=[*ids, *checked.call_ids],
                        tokens_in=plus(tokens[0], checked.tokens_in), tokens_out=plus(tokens[1], checked.tokens_out),
                        model=provider)


CHECK_MARGIN_S = 2.0


async def _check_in_time(gateway: StructuredGateway, provider: str, said: list[Said], claims: list[Claim], *,
                         policy: DataPolicy, session_id: str, language: str, deadline: float | None) -> Checked:
    call = check(gateway, provider, turns_for_model(said), claims, policy=policy, session_id=session_id,
                 language=language)
    if deadline is None or not claims:
        return await call
    left = deadline - asyncio.get_running_loop().time() - CHECK_MARGIN_S
    if left <= 0:
        call.close()
        log.warning("meaning check for %s: no time left", session_id)
        return Checked({}, False)
    try:
        async with asyncio.timeout(left):
            return await call
    except TimeoutError:
        log.warning("meaning check for %s ran out of time", session_id)
        return Checked({}, False)


async def suggest_next(gateway: StructuredGateway, provider: str, said: list[Said],
                       remaining: list[Slot], *, policy: DataPolicy, session_id: str) -> Slot | None:
    """Optional model help: which remaining slot to ask next. Any problem or odd reply -> None (rules decide)."""
    if len(remaining) < 2:
        return None
    options = [s.value for s in remaining]
    schema = {"type": "object", "properties": {"next": {"type": "string", "enum": options}}, "required": ["next"],
              "additionalProperties": False}

    def validate(raw: str) -> tuple[Any, Any]:
        try:
            choice = NextSlot.model_validate_json(raw).next
        except ValidationError:
            return None, "not a choice"
        return (choice, None) if choice in options else (None, "not among the options")

    messages = [
        {"role": "system", "content": "Pick which intake question to ask next, given the conversation so far. "
                                      f"Answer with JSON: one of {json.dumps(options)}."},
        {"role": "user", "content": transcript_for_model(said)},
    ]
    try:
        r = await gateway.structured(provider, messages, validate=validate, schema=schema, schema_name="next_slot",
                                     data_policy=policy, max_calls=1, link=CallLink(voice_session_id=session_id))
    except GatewayError:
        return None
    try:
        return Slot(r.value)
    except ValueError:
        return None
