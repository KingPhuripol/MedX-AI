"""ASR correction: a model proposes fixes for misheard medicine names, and rules decide which to keep.

The ASR often mangles English drug names ("med foreman", "i view prophin"). Extraction then can't use them,
because every extracted value must come from the patient's words (intake.py, R24 B4). Known Thai-script
misspellings are fixed first, deterministically, by terms.py; this step is for what that list can't know. It runs
once, after the conversation and before extraction, and only when an ASR was used.

**Model.** One Gateway `structured()` call, one attempt (same Provider and data policy as extraction). The model
sees the numbered patient turns and the closed vocabulary (vocabulary.py; short acronyms such as CT are left to
terms.py), and returns `{turn, heard, term}` items: a verbatim span of that turn and the term it should be.

**Rules.** A correction is kept only if all of these hold, otherwise it is dropped:
- the turn exists, is finished (never a cut-off partial) and didn't answer the onset or severity question;
- `heard` is in that turn, on word boundaries for Latin text and syllable boundaries for Thai;
- `heard` has no digit, number word, negation or hedge, and doesn't already contain a correct name; a Latin
  `heard` isn't only everyday words ("morning" ~ morphine);
- `heard` is one script and close to the term: Latin by both spelling and a rough sound key, Thai against the
  term's listed Thai spellings with tone marks, vowel length and same-sound consonants folded;
- `heard` and the term are of similar length, and the term is the closest vocabulary entry by a clear margin;
- corrections in one turn don't overlap, and the corrected turn has the same numbers and negations as before.

**Result.** Kept corrections are applied to a copy of the transcript that only extraction reads. The saved
transcript and its utterances stay exactly as heard, because Red-flag reads them and must never read a model's
output (AGENTS.md hard rule 3). The corrections go into `IntakeFields.asr_corrections`, which the nurse sees as
"heard ... -> term": a value built on one is a suggestion to confirm, not the patient's exact words. Any Gateway
or model problem means no corrections, and extraction runs on the transcript as heard.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from typing import Any

from medx_contracts.common import DataPolicy
from medx_contracts.data import AsrCorrection, Speaker
from medx_gateway import CallLink, GatewayError, Problem
from medx_gateway.validation import schema_names
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .backend_client import safe_code
from .intake import (
    _HEDGE_EN,
    _HEDGE_TH,
    _NEG_EN,
    _NUMBER_WORDS,
    Said,
    Slot,
    StructuredGateway,
    numbers,
    transcript_for_model,
)
from .vocabulary import VOCABULARY

log = logging.getLogger("medx_voice.correction")

PROMPT_REVISION = "asr-correction-3"
LATIN_MIN = 0.45
"""Least spelling similarity of a Latin span to the English term (squashed, lower case). On 32 synthetic clips
(7 Dec 2026) real ASR errors scored 0.48-0.92."""
SOUND_MIN = 0.7
"""Least similarity of the two sound keys (`_key`): "i view prophin" and ibuprofen both key to "ibprfn"."""
THAI_MIN = 0.7
"""Least similarity of a Thai span to one of the term's Thai spellings, both folded (`_fold_thai`)."""
MARGIN = 0.05
"""The term must beat every other vocabulary entry by this much."""
LENGTH_RATIO = (0.65, 1.55)
"""Allowed length of `heard` relative to the term (or its closest Thai spelling), squashed."""
MAX_CORRECTIONS = 20
SKIP_SLOTS = frozenset({Slot.ONSET, Slot.SEVERITY})
"""Answers to these questions are times and scores, never medicine names."""

_THAI = re.compile(r"[\u0e00-\u0e7f]")
_LATIN = re.compile(r"[A-Za-z]")
_DIGITS = re.compile(r"[0-9๐-๙]")
_SPACE = re.compile(r"\s+")
_NEG_TH = re.compile(r"ไม่|มิได้|ปฏิเสธ|หยุด|เลิก|งด|ห้าม|เคย")
_NEG_EN_MORE = re.compile(r"\b(?:can'?t|cannot|won'?t|denies|deny|denied|stop|stopped|quit)\b", re.IGNORECASE)
_NUMBER_MORE = re.compile(r"ศูนย์|พัน|หมื่น|ครึ่ง|\b(?:zero|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|"
                          r"eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|"
                          r"thousand|quarter|once|twice)\b", re.IGNORECASE)
_NEGATION = (_NEG_EN, _NEG_EN_MORE, _NEG_TH)

# Everyday words a patient says that sound like a medicine ("morning" ~ morphine, "something" ~ simvastatin).
# A Latin span made only of these is never corrected; "med foreman" still is, since "foreman" is not here.
_EVERYDAY_WORDS = """
a an the i my me take took taking have has had am is are was be not no yes and or but for of to in on at with
every each one some something anything nothing morning noon evening night day daily week before after food
meal meals medicine medicines medication medications drug drugs pill pills tablet tablets capsule capsules
shot shots injection pressure blood sugar heart pain fever cough cold head stomach allergy allergic sometimes
usually doctor hospital clinic pharmacy remember strength dose milligram milligrams gram grams mg ml normal
kidney kidneys liver chest side sides inside self extra need needs code coding operation insurance present
presence painkiller painkillers steroid steroids allergen marine murphy morphing ketone ketones sulfur
"""
_EVERYDAY = frozenset(_EVERYDAY_WORDS.split())

SHORT_KEY = 3
"""A term whose sound key is this short ("ktn" for codeine, "slf" for sulfa) matches too many English words by
sound ("kidney", "self"), so its spelling must be close too: at least `SHORT_KEY_SPELLING_MIN`."""
SHORT_KEY_SPELLING_MIN = 0.7

TERMS = sorted(t for t in VOCABULARY if len(t) > 3 and not _DIGITS.search(t))
"""The terms the model may write. Short acronyms (CT, MRI, ECG) and terms with digits stay with terms.py."""
_TERM_WORDS = [re.compile(rf"(?<![a-z0-9]){re.escape(t.casefold())}(?![a-z0-9])") for t in VOCABULARY]


class Fix(BaseModel):
    model_config = ConfigDict(extra="forbid")
    turn: int = Field(ge=1, description="The patient turn number, n in [Pn].")
    heard: str = Field(max_length=80, description="The exact words of that turn that the ASR got wrong.")
    term: str = Field(json_schema_extra={"enum": TERMS})


class Fixes(BaseModel):
    model_config = ConfigDict(extra="forbid")
    corrections: list[Fix] = Field(default_factory=list, max_length=MAX_CORRECTIONS)


SCHEMA = Fixes.model_json_schema()

SYSTEM = (
    "You fix speech-recognition mistakes in a Thai triage intake. The patient's turns are numbered [P1], [P2], "
    "...; the staff questions before them are there for context only. The recogniser often mishears English medicine names, writing them as wrong English words (e.g. "
    "'med foreman' for metformin) or in Thai script (e.g. 'เพนิซินลิน' for penicillin). For each such mistake, "
    "give the turn number, the exact misheard words copied from that turn, and the correct term from the list. "
    "Copy only the misheard name itself. Only fix a medicine name. Never change numbers, doses, units, "
    "'no'/'not'/'ไม่', or any other word. Propose a fix whenever a word in a patient turn sounds like a listed "
    "term, even if it is also an ordinary Thai or English word (e.g. 'เมฆ' in 'เมฆฟอมิล' for metformin): rules check "
    "every fix and the nurse confirms it. Leave a name out only if it is already correct or could be two different "
    "terms. Reply with JSON only; an empty list is a good answer when no name was misheard.\n\nTerms: "
    + ", ".join(TERMS)
)


@dataclass(frozen=True)
class Correction:
    turn: int
    heard: str
    term: str
    start: int
    end: int


# ---------------------------------------------------------------- similarity


def _squash(text: str) -> str:
    return _SPACE.sub("", text).casefold()


def _ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


_SOUNDS = (("ph", "f"), ("th", "t"), ("ck", "k"), ("ch", "k"), ("qu", "k"), ("q", "k"), ("c", "k"), ("x", "ks"),
           ("z", "s"), ("v", "b"), ("d", "t"), ("w", ""), ("y", "i"), ("h", ""))


def _key(text: str) -> str:
    """A rough sound key for English-ish spelling: similar consonants merged, vowels after the first dropped."""
    s = re.sub(r"[^a-z]", "", text.casefold())
    for a, b in _SOUNDS:
        s = s.replace(a, b)
    s = s[:1] + re.sub(r"[aeiou]", "", s[1:])
    return re.sub(r"(.)\1+", r"\1", s)


_THAI_FOLD = str.maketrans({"ี": "ิ", "ู": "ุ", "ื": "ึ", "ณ": "น", "ศ": "ส", "ษ": "ส", "ฎ": "ด", "ฏ": "ต", "ธ": "ท",
                            "ฒ": "ท", "ฑ": "ท", "ภ": "พ", "ฬ": "ล", "ญ": "ย", "ฆ": "ค", "ฌ": "ช", "ฐ": "ถ"})
_THAI_MARKS = re.compile(r"[่้๊๋์็ํ]")


def _fold_thai(text: str) -> str:
    """Thai spelling without tone marks, vowel length or same-sound consonant choices."""
    return _THAI_MARKS.sub("", _squash(text)).translate(_THAI_FOLD)


def _closeness(heard: str, term: str, thai: bool) -> tuple[float, str] | None:
    """(score, the form it was compared with) if `heard` is close enough to `term`, else None."""
    if thai:
        scored = [(_ratio(_fold_thai(heard), _fold_thai(s)), s) for s in VOCABULARY[term]]
        best = max(scored, default=None)
        return best if best and best[0] >= THAI_MIN else None
    spelling, sound = _ratio(_squash(heard), _squash(term)), _ratio(_key(heard), _key(term))
    least = SHORT_KEY_SPELLING_MIN if len(_key(term)) <= SHORT_KEY else LATIN_MIN
    return (max(spelling, sound), term) if spelling >= least and sound >= SOUND_MIN else None


def _score(heard: str, term: str, thai: bool) -> float:
    if thai:
        return max((_ratio(_fold_thai(heard), _fold_thai(s)) for s in VOCABULARY[term]), default=0.0)
    return max(_ratio(_squash(heard), _squash(term)), _ratio(_key(heard), _key(term)))


# ---------------------------------------------------------------- the rules


def _has_term(heard: str) -> bool:
    """`heard` already contains a term in English. A correct Thai spelling (วาร์ฟาริน) is not refused: extraction
    needs the English term, and terms.py only maps a short list."""
    folded = heard.casefold()
    return any(p.search(folded) for p in _TERM_WORDS)


def _forbidden(heard: str) -> bool:
    """Numbers, negations and hedges are never part of a correction."""
    return any(p.search(heard) for p in (_DIGITS, _NUMBER_WORDS, _NUMBER_MORE, *_NEGATION, _HEDGE_EN, _HEDGE_TH))


def _latin_edge(ch: str) -> bool:
    """A Latin span may touch anything but another Latin letter or digit (Thai text needs no space)."""
    return not (ch.isascii() and ch.isalnum())


def _thai_edge(text: str, start: int, end: int) -> bool:
    """A Thai span must not start on, or cut off, a combining mark (vowel sign or tone mark) of a syllable."""
    def mark(i: int) -> bool:
        return 0 <= i < len(text) and unicodedata.category(text[i]) == "Mn"
    cuts_vowel_after = end < len(text) and text[end] in "ะาำๅ"
    cuts_vowel_before = start > 0 and text[start - 1] in "เแโใไ"
    return not (mark(start) or mark(end) or cuts_vowel_after or cuts_vowel_before)


def _locate(text: str, heard: str, thai: bool) -> tuple[int, int] | None:
    """The span of `heard` in `text` (case ignored), on word or syllable boundaries."""
    folded, target = text.casefold(), heard.casefold()
    if len(folded) != len(text):  # casefold changed lengths: offsets would not map back
        return None
    start = folded.find(target)
    while start != -1:
        end = start + len(target)
        if thai:
            if _thai_edge(text, start, end):
                return start, end
        elif _latin_edge(folded[start - 1] if start else " ") and _latin_edge(folded[end] if end < len(text) else " "):
            return start, end
        start = folded.find(target, start + 1)
    return None


def check(fix: Fix, turns: list[Said]) -> Correction | None:
    """The correction if every rule holds, else None (see the module docstring)."""
    if not 1 <= fix.turn <= len(turns) or fix.term not in TERMS:
        return None
    said = turns[fix.turn - 1]
    heard = fix.heard.strip()
    if said.partial or said.slot in SKIP_SLOTS or not 3 <= len(_squash(heard)) <= 40:
        return None
    if _has_term(heard) or _forbidden(heard):
        return None
    thai, latin = bool(_THAI.search(heard)), bool(_LATIN.search(heard))
    if thai == latin:  # mixed script, or neither
        return None
    if latin and all(w in _EVERYDAY for w in re.findall(r"[a-z']+", heard.casefold())):
        return None
    close = _closeness(heard, fix.term, thai)
    if close is None:
        return None
    score, form = close
    ratio = len(_squash(heard)) / len(_squash(form))
    if not LENGTH_RATIO[0] <= ratio <= LENGTH_RATIO[1]:
        return None
    if any(_score(heard, t, thai) > score - MARGIN for t in TERMS if t != fix.term):
        return None
    span = _locate(said.text, heard, thai)
    if span is None:
        return None
    return Correction(fix.turn, said.text[span[0]:span[1]], fix.term, *span)


def _same_meaning_marks(before: str, after: str) -> bool:
    """The corrected turn says the same numbers and has the same negations as the turn as heard."""
    return numbers(before) == numbers(after) and all(
        len(p.findall(before)) == len(p.findall(after)) for p in _NEGATION)


def apply(said: list[Said], fixes: list[Fix]) -> tuple[list[Said], list[Correction]]:
    """A corrected copy of the transcript (the input is not changed) and the corrections kept, in turn order."""
    turns = [s for s in said if s.speaker is Speaker.PATIENT and s.text.strip()]
    accepted: dict[int, list[Correction]] = {}
    for fix in fixes:
        c = check(fix, turns)
        if c is None:
            continue
        kept = accepted.setdefault(c.turn, [])
        if all(c.end <= k.start or c.start >= k.end for k in kept):
            kept.append(c)
    changed: dict[int, Said] = {}
    for n, items in list(accepted.items()):
        s = turns[n - 1]
        text = s.text
        for c in sorted(items, key=lambda c: c.start, reverse=True):
            text = text[:c.start] + _spaced(text, c) + text[c.end:]
        if not _same_meaning_marks(s.text, text):
            del accepted[n]
            continue
        changed[id(s)] = replace(s, text=text)
    if not changed:
        return said, []
    return ([changed.get(id(s), s) for s in said],
            [c for n in sorted(accepted) for c in sorted(accepted[n], key=lambda c: c.start)])


def _spaced(text: str, c: Correction) -> str:
    """The term, spaced off from Thai letters on either side, as terms.py does ("แพ้ penicillin ค่ะ")."""
    before = " " if c.start > 0 and _THAI.match(text[c.start - 1]) else ""
    after = " " if c.end < len(text) and _THAI.match(text[c.end]) else ""
    return f"{before}{c.term}{after}"


def to_contract(corrections: list[Correction]) -> list[AsrCorrection]:
    return [AsrCorrection(turn=c.turn, heard=c.heard, term=c.term) for c in corrections]


# ---------------------------------------------------------------- the model call


@dataclass
class Corrected:
    said: list[Said]
    """The transcript extraction should read: a corrected copy, or the input itself."""
    corrections: list[Correction]
    call_ids: list[str]
    tokens_in: int | None = None
    tokens_out: int | None = None
    model: str | None = None
    """The Provider asked, when a call was made."""


def _validator(raw: str) -> tuple[Fixes | None, Any]:
    try:
        return Fixes.model_validate_json(raw), None
    except ValidationError as e:
        return None, Problem.from_validation_error(e, schema_names(SCHEMA))


async def correct(gateway: StructuredGateway, provider: str, said: list[Said], *, policy: DataPolicy,
                  session_id: str) -> Corrected:
    """Ask the model for fixes and keep the ones the rules accept. Never raises for a model or Gateway problem."""
    ids: list[str] = []
    if not any(s.speaker is Speaker.PATIENT and s.text.strip() and not s.partial for s in said):
        return Corrected(said, [], ids)
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": transcript_for_model(said)}]
    try:
        r = await gateway.structured(
            provider, messages, validate=_validator, schema=SCHEMA, schema_name="asr_correction",
            data_policy=policy, max_calls=1, call_id_sink=ids, link=CallLink(voice_session_id=session_id),
            prompt_revision=PROMPT_REVISION,
        )
        fixes = r.value if isinstance(r.value, Fixes) else Fixes.model_validate(r.value)
    except (GatewayError, ValidationError, TypeError, ValueError) as e:
        # Codes and types only: never the model's or the patient's words.
        log.warning("asr correction skipped for %s: %s %s", session_id, type(e).__name__,
                    safe_code(getattr(e, "code", None)) or "")
        return Corrected(said, [], ids, model=provider if ids else None)
    out, kept = apply(said, fixes.corrections)
    usage = getattr(r, "usage", None)
    return Corrected(out, kept, ids, getattr(usage, "prompt_tokens", None), getattr(usage, "completion_tokens", None),
                     provider)
