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
**per value** its own evidence: the patient turn number and a verbatim quote from that turn. Then rules, not
the model, decide what is kept (R24 B4, "never invent a value"):
- each value needs its own evidence, in the turn it names. One quote never authorizes a whole list;
- the quote must be in that turn, which must be a finished turn (a partial, cut-off turn never counts);
- every number in a value must appear in its quote (digits, Thai digits or number words), and the value's
  words must come from the quote. A medicine's dose and unit are kept only if the quote states them, so
  "I take metformin" gives `metformin` with no dose. `raw_text` is the patient's quote;
- hedged or negated evidence ("คิดว่าแพ้...", "I think I'm allergic to...", "ไม่ได้แพ้...") is `uncertain`;
- `none` ("no allergies") needs a negative answer in the turn that answered that very question;
- a slot the patient answered unsure stays `uncertain` whatever the model says, even if a silence followed;
  a slot the patient answered at all is never relabelled `missing`;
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

import json
import logging
import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, Protocol

from medx_contracts.common import DataPolicy, MedicationEntry
from medx_contracts.data import IntakeFields, Speaker, Utterance
from medx_gateway import CallLink, GatewayError, Problem
from medx_gateway.validation import schema_names
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .backend_client import safe_code
from .tts import Line

log = logging.getLogger("medx_voice.intake")

EXTRACTION_FAILED = "extraction_failed"
PROMPT_REVISION = "voice-intake-2"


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


_UNIT_ALIASES: dict[str, tuple[str, ...]] = {
    "mg": ("mg", "มก", "มิลลิกรัม"), "g": ("กรัม",), "mcg": ("mcg", "ไมโครกรัม"), "ml": ("ml", "มล", "มิลลิลิตร", "ซีซี", "cc"),
    "tab": ("เม็ด", "tab", "tablet"), "tablet": ("เม็ด", "tablet"), "เม็ด": ("เม็ด", "tab", "tablet"),
    "unit": ("unit", "ยูนิต", "หน่วย"), "units": ("unit", "ยูนิต", "หน่วย"),
}


def unit_supported(unit: str, quote: str) -> bool:
    q = _squash(quote)
    aliases = _UNIT_ALIASES.get(unit.strip().lower(), ())
    return any(_squash(a) in q for a in aliases) or _coverage(unit, quote) >= 0.85


_HEDGE_TH = re.compile(r"คิดว่า|น่าจะ|อาจจะ|อาจ(?!ารย์)|ไม่แน่ใจ|ไม่ค่อยแน่ใจ|มั้ง|มั๊ง|เหมือนจะ|หรือเปล่า|รึเปล่า|"
                       r"จำไม่ได้|ไม่รู้|ไม่ทราบ|สงสัยว่า")
_HEDGE_EN = re.compile(r"\b(?:i think|i guess|maybe|probably|perhaps|might|not sure|unsure|i don'?t know|"
                       r"i'?m not certain|possibly)\b", re.IGNORECASE)
_NEG_EXEMPT = re.compile(r"ไม่สบาย|ไม่หาย|ไม่ดีขึ้น|ไม่ออก|ไม่ค่อยดี|ไม่ไหว|ไม่อยาก")
_NEG_EN = re.compile(r"\b(?:no|not|never|none|nothing|without|don'?t|doesn'?t|didn'?t|isn'?t|aren'?t|"
                     r"haven'?t|hasn'?t)\b", re.IGNORECASE)
_CLAUSE_END = re.compile(r"[.,;!?]")


def _hedged(before: str, quote: str, after: str) -> bool:
    th = _squash(before)[-20:] + _squash(quote) + _squash(after)[:8]
    en = before[-40:] + quote + after[:15]
    return bool(_HEDGE_TH.search(th) or _HEDGE_EN.search(en))


def _negated(before: str, quote: str) -> bool:
    """A negation right before the value or at the start of the quote ("ไม่ได้แพ้ ...", "not allergic to ...")."""
    th = _NEG_EXEMPT.sub("", _squash(before)[-8:] + "|" + _squash(quote))
    head, _, q = th.partition("|")
    if "ไม่" in head[-6:] or q.startswith("ไม่"):
        return True
    clause = _CLAUSE_END.split(before)[-1][-30:]
    return bool(_NEG_EN.search(clause) or _NEG_EN.match(quote.strip()))


def _says_none(quote: str) -> bool:
    return "ไม่" in _NEG_EXEMPT.sub("", _squash(quote)) or bool(_NEG_EN.search(quote))


# Words that may make up a field-wide "no" ("ไม่แพ้อะไรค่ะ", "ไม่มีโรคประจำตัว", "no, I don't have any allergies").
# Anything else left in the answer (a drug, a food, a symptom: "ไม่แพ้ penicillin", "no fever") makes the denial
# scoped to that item, so it can't be `none` for the whole field.
_DENIAL_TH = sorted({
    "ไม่", "ได้", "เคย", "มี", "แพ้", "ยา", "อาหาร", "อะไร", "เลย", "ทาน", "กิน", "ใช้", "ประจำ", "ตัวไหน", "ตัว",
    "ใดๆ", "ใด", "ไหน", "ค่ะ", "คะ", "ค่า", "ครับ", "คับ", "นะ", "จ้ะ", "จ้า", "จ๊ะ", "เจ้าค่ะ", "ทั้ง", "และ",
    "หรือ", "อยู่", "ตอนนี้", "ปัจจุบัน", "อาการ", "อื่น", "ร่วม", "ด้วย", "โรค", "เป็น", "ผ่าตัด", "มาก่อน", "ก่อน",
    "อย่าง", "ชนิด", "ที่", "ซื้อ", "เอง", "ประวัติ", "ค่ะคุณหมอ", "คุณหมอ", "หมอ", "คุณพยาบาล", "พยาบาล", "ๆ",
}, key=len, reverse=True)
_DENIAL_TH_WORDS = re.compile("|".join(re.escape(w) for w in _DENIAL_TH))
_DENIAL_EN = frozenset({
    "no", "none", "nope", "nothing", "not", "never", "don't", "dont", "do", "i", "i'm", "im", "am", "have", "has",
    "haven't", "havent", "i've", "ive", "been", "ever", "had", "any", "anything", "at", "all", "allergies",
    "allergy", "allergic", "to", "known", "drug", "drugs", "medicine", "medicines", "medication", "medications",
    "meds", "pills", "food", "foods", "take", "taking", "currently", "now", "on", "really", "thanks", "thank", "you",
    "other", "symptoms", "symptom", "else", "past", "history", "illness", "illnesses", "condition", "conditions",
    "disease", "diseases", "surgery", "surgeries", "operation", "operations", "regular", "regularly", "of", "the",
    "a", "and", "or", "that", "there", "is", "are", "aren't", "isn't", "nothing's", "kind", "sort",
})
_EN_WORD = re.compile(r"[a-z]+(?:'[a-z]+)?")
_ASCII = re.compile(r"[\x00-\x7f]")


def field_wide_denial(text: str) -> bool:
    """A "no" for the whole field: a negation and nothing but generic words ("ไม่มีค่ะ", "ไม่แพ้อะไร",
    "no allergies"). "ไม่แพ้ penicillin ค่ะ" or "No penicillin allergy, but ..." deny one item only."""
    if not text.strip() or _HEDGE_TH.search(_squash(text)) or _HEDGE_EN.search(text):
        return False
    lower = text.lower().replace("’", "'")
    words = _EN_WORD.findall(lower)
    if any(w not in _DENIAL_EN for w in words):
        return False
    thai = _ASCII.sub("", _squash(lower))
    if _DENIAL_TH_WORDS.sub("", thai).strip(" ๆ"):
        return False
    return "ไม่" in thai or any(w in ("no", "none", "nope", "nothing", "not", "never", "don't", "dont",
                                      "haven't", "havent") for w in words)


# ---------------------------------------------------------------- one medicine and its own dose

_MED_BREAK = re.compile(r"(?<!\d)[.,]|[.,](?!\d)|[;!?\n]|\b(?:and|plus|also|then|or|but|as well as)\b|"
                        r"และ|กับ|แล้วก็|แล้ว|ส่วน|รวมถึง|อีกตัว|อีกอย่าง|แต่|หรือ", re.IGNORECASE)
_TH_NUMBER_WORD = re.compile(rf"(?:(?:{_U})?ร้อย)?(?:(?:{_U}|ยี่)?สิบ)?(?:{_U})?")


def _squash_map(text: str) -> tuple[str, list[int]]:
    """The text without spaces, lowercased, and each kept character's index in the original."""
    chars: list[str] = []
    index: list[int] = []
    for i, c in enumerate(text):
        if not c.isspace():
            chars.append(c.lower())
            index.append(i)
    return "".join(chars), index


def _name_span(quote: str, name: str) -> tuple[int, int] | None:
    """Where the medicine's name is in the quote: the whole name, else its longest run of 3+ letters."""
    span = _locate(quote, name)
    if span is not None:
        return span
    squashed, index = _squash_map(quote)
    letters = _NOT_LETTERS.sub("", name).lower()
    for size in range(len(letters), 2, -1):
        for i in range(len(letters) - size + 1):
            k = squashed.find(letters[i:i + size])
            if k >= 0:
                return index[k], index[k + size - 1] + 1
    return None


def _number_at(text: str, start: int, end: int) -> tuple[float, int] | None:
    """The first number in text[start:end] (digits, Thai digits, Thai or English number words) and its end."""
    text = text.translate(_THAI_DIGITS)
    found: list[tuple[int, int, float]] = []
    if (m := _DIGITS.search(text, start, end)) and (digits := m.group(0).rstrip(",").replace(",", "")):
        found.append((m.start(), m.start() + len(m.group(0).rstrip(",")), float(digits)))
    for m in _TH_NUMBER_WORD.finditer(text, start, end):
        if m.group(0):
            value = numbers(m.group(0))
            if value:
                found.append((m.start(), m.end(), max(value)))
            break
    if (m := _EN_NUMBER.search(text, start, end)):
        found.append((m.start(), m.end(), float(_EN_VALUES[m.group(1).lower()])))
    if not found:
        return None
    _, end_at, value = min(found, key=lambda f: (f[0], -f[1]))
    return value, end_at


def _unit_follows(unit: str, after: str) -> bool:
    """The dose unit comes right after the number ("500 mg", "ห้าร้อยมิลลิกรัม", "1 เม็ด")."""
    head = _squash(after)[:24]
    aliases = (*_UNIT_ALIASES.get(unit.strip().lower(), ()), unit)
    return any(a.strip() and head.startswith(_squash(a)) for a in aliases)


def _dose_said(quote: str, name: tuple[int, int], others: list[int], value: float, unit: str) -> bool:
    """B4 attribution: the dose is the first amount after this medicine's name, with its unit right after it,
    before the next medicine's name or a clause boundary ("metformin 250 mg and amoxicillin 500 mg" never gives
    metformin 500 mg)."""
    end = name[1]
    stop = min([o for o in others if o >= end] + [len(quote)])
    brk = _MED_BREAK.search(quote, end, stop)
    if brk is not None:
        stop = brk.start()
    found = _number_at(quote, end, stop)
    if found is None:
        return False
    said, number_end = found
    return abs(said - value) < 1e-9 and _unit_follows(unit, quote[number_end:stop])


@dataclass
class _Rules:
    turns: list[Said]
    unsure: set[Slot]
    unanswered: set[Slot]

    def quote(self, ev: Evidence | None) -> tuple[str, str, str, Said] | None:
        """(before, quote, after, turn) if the quote is in the finished patient turn it names."""
        if ev is None or not 1 <= ev.turn <= len(self.turns):
            return None
        turn = self.turns[ev.turn - 1]
        if turn.partial:
            return None
        span = _locate(turn.text, ev.quote)
        if span is None:
            return None
        s, e = span
        return turn.text[:s], turn.text[s:e], turn.text[e:], turn

    def definite(self, ev: Evidence | None) -> str | None:
        """The quote, if it is grounded and neither hedged nor negated."""
        found = self.quote(ev)
        if found is None:
            return None
        before, quote, after, _ = found
        if _hedged(before, quote, after) or _negated(before, quote):
            return None
        return quote

    def supports(self, ev: Evidence | None, value: str | None) -> bool:
        quote = self.definite(ev)
        return quote is not None and value is not None and value_supported(value, quote)

    def none_ok(self, ev: Evidence | None, slot: Slot) -> bool:
        """'None' needs a field-wide "no" in the turn that answered this very question. The whole turn must be
        that denial: "ไม่แพ้ penicillin แต่แพ้ amoxicillin" denies one item and is never `none`."""
        found = self.quote(ev)
        if found is None:
            return False
        before, quote, after, turn = found
        return (turn.slot is slot and _says_none(quote) and not _hedged(before, quote, after)
                and field_wide_denial(turn.text))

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
        if f.value and rules.supports(f.evidence, f.value):
            return "stated", f.value.strip()
        return "uncertain", None
    if f.status == "none":
        return "uncertain", None  # a text field can't be "none"; let the nurse ask
    return f.status, None


def _list(rules: _Rules, slot: Slot, f: ListField) -> tuple[str, list[str]]:
    if f.status == "stated":
        kept = [i.value.strip() for i in f.items if rules.supports(i.evidence, i.value)]
        if not kept:
            return "uncertain", []
        return ("stated" if len(kept) == len(f.items) else "partly_stated"), kept
    if f.status == "none":
        return ("none", []) if not f.items and rules.none_ok(f.evidence, slot) else ("uncertain", [])
    return f.status, []


def _med(rules: _Rules, m: MedItem, names: list[str]) -> tuple[MedicationEntry | None, bool]:
    """The entry with only what the quote states, and whether everything the model said was supported.

    The dose and unit must belong to this medicine: the first amount after its name, unit right after, before
    the next medicine (`names`: every medicine the model listed) or a clause boundary. The frequency must be
    said between this name and the next medicine's name."""
    quote = rules.definite(m.evidence)
    if quote is None or not value_supported(m.name, quote):
        return None, False
    span = _name_span(quote, m.name)
    if span is None:
        return None, False
    others = [s[0] for n in names if _squash(n) != _squash(m.name) and (s := _name_span(quote, n)) is not None
              and s[0] >= span[1]]
    clean = True
    dose_value: float | None = None
    dose_unit: str | None = None
    if m.dose_value is not None or m.dose_unit:
        if (m.dose_value is not None and m.dose_unit and unit_supported(m.dose_unit, quote)
                and _dose_said(quote, span, others, m.dose_value, m.dose_unit)):
            dose_value, dose_unit = m.dose_value, m.dose_unit.strip()
        else:
            clean = False  # never a dose or unit the patient didn't say for this medicine
    frequency: str | None = None
    if m.frequency:
        own = quote[span[0]:min(others + [len(quote)])]
        if value_supported(m.frequency, own):
            frequency = m.frequency.strip()
        else:
            clean = False
    return MedicationEntry(name=m.name.strip(), dose_value=dose_value, dose_unit=dose_unit, frequency=frequency,
                           raw_text=quote.strip()), clean


def _meds(rules: _Rules, f: MedsField) -> tuple[str, list[MedicationEntry]]:
    if f.status == "stated":
        names = [m.name for m in f.items]
        results = [_med(rules, m, names) for m in f.items]
        kept = [e for e, _ in results if e is not None]
        if not kept:
            return "uncertain", []
        return ("stated" if all(ok for _, ok in results) else "partly_stated"), kept
    if f.status == "none":
        ok = not f.items and rules.none_ok(f.evidence, Slot.MEDICATIONS)
        return ("none", []) if ok else ("uncertain", [])
    return f.status, []


def to_intake(ext: Extraction, said: list[Said], unsure: set[Slot],
              unanswered: set[Slot] | None = None) -> tuple[IntakeFields, dict[str, str]]:
    """Apply the rules (module docstring). Returns the fields and each field's final status."""
    rules = _Rules(patient_turns(said), set(unsure), set(unanswered or ()))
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
        if slot in rules.unsure:
            status = "uncertain"  # an unsure answer stays uncertain, whatever the model says
        elif slot in rules.unanswered and status in ("stated", "partly_stated", "none"):
            status = "uncertain"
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
    "medicine) needs its own evidence: the turn number and the patient's exact words in that turn. For 'none', "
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
                  policy: DataPolicy, session_id: str, unsure: set[Slot], unanswered: set[Slot] | None = None,
                  language: str = "th") -> IntakeResult:
    """Transcript -> IntakeFields through the Gateway. Never raises for a model or Gateway problem."""
    if not patient_turns(said):
        return IntakeResult(failed_fields("no_patient_speech"), False, {})
    ids: list[str] = []
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": f"Language: {language}\nConversation:\n{transcript_for_model(said)}"},
    ]
    try:
        r = await gateway.structured(
            provider, messages, validate=_validator, schema=SCHEMA, schema_name="voice_intake",
            data_policy=policy, call_id_sink=ids, link=CallLink(voice_session_id=session_id),
            prompt_revision=PROMPT_REVISION,
        )
        ext = r.value if isinstance(r.value, Extraction) else Extraction.model_validate(r.value)
        fields, statuses = to_intake(ext, said, unsure, unanswered)
    except (GatewayError, ValidationError, TypeError, ValueError) as e:
        # Codes and types only: never the model's or the patient's words.
        log.warning("extraction failed for %s: %s %s", session_id, type(e).__name__,
                    safe_code(getattr(e, "code", None)) or "")
        return IntakeResult(failed_fields(), False, {}, call_ids=ids)
    usage = getattr(r, "usage", None)
    return IntakeResult(fields, True, statuses, call_ids=ids,
                        tokens_in=getattr(usage, "prompt_tokens", None),
                        tokens_out=getattr(usage, "completion_tokens", None), model=provider)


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
