"""Symptom red flags read from what the patient said (part of `rules:redflag` synthetic-0.2 and 0.3).

SYNTHETIC STARTER LEXICON, NOT CLINICALLY VALIDATED. The phrases, the negation handling and the
severities exist so the demo and the tests have symptom red flags. The clinical advisor must
review them before any use beyond synthetic data (proposal question D16).

What it reads (deterministic text only, never a model's output):
- a `chief_complaint` ClinicalText: its whole `text`;
- an `intake_conversation` ClinicalText: its `utterances`. Patient turns count in full; relative
  turns raise at most a WARNING; agent and nurse turns are only used to spot a short "yes" answer
  to a question about a symptom (from the patient, or from 0.3 a relative). `[partial]` turns (cut off mid-sentence) are skipped. A
  conversation without labelled utterances is not read: the agent's own questions are mixed into
  its plain text.
`ClinicalText.extracted` (IntakeFields from a model) is ignored on purpose.

How a match is judged, inside one clause (split on punctuation, "but" / "แต่"):
- a negation just before the phrase (no / denies / without / ไม่มี / ไม่ได้ / ไม่) -> nothing;
- a hypothetical (if / ถ้า) or another person ("my mother" / แม่ / สามี) -> nothing, except in a relative's
  turn from synthetic-0.3: a relative at intake names the patient by their relation ("คุณพ่อเจ็บหน้าอก",
  "my mother can't breathe"), so the mention counts (a WARNING, as for every relative turn). The same
  holds for the agent's question a relative answers "yes" to;
- an uncertain or past mention, on either side of the phrase (not sure / maybe / used to / years ago /
  ไม่แน่ใจ / เคย / ปีที่แล้ว) -> WARNING;
- otherwise, from the patient or a chief complaint -> CRITICAL.
A denial in one clause or turn never cancels a report in another.

Known gaps: misheard speech (ASR errors), synonyms and slang not in the lexicon, Thai written
without the expected spelling, and unusual sentence orders. A missed match is a missed alert, so
staff still read the intake.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from medx_contracts.data import ClinicalText, Speaker, TextKind
from medx_contracts.outputs import Alert, AlertSeverity

TEXT_KINDS: frozenset[TextKind] = frozenset({TextKind.CHIEF_COMPLAINT, TextKind.INTAKE_CONVERSATION})
"""ClinicalText kinds the Red-flag Node reads. The Compiler passes only these."""

PARTIAL_MARK = "[partial]"
"""Prefix of a cut-off patient turn (medx_voice.intake.PARTIAL_MARK)."""


@dataclass(frozen=True)
class SymptomRule:
    rule_id: str
    label: str
    english: tuple[str, ...]
    thai: tuple[str, ...]


RULES: tuple[SymptomRule, ...] = (
    SymptomRule(
        "symptom.chest_pain", "Chest pain",
        ("chest pain", "chest pains", "chest pressure", "chest tightness", "tight chest", "pain in my chest",
         "crushing chest"),
        ("เจ็บหน้าอก", "แน่นหน้าอก", "ปวดหน้าอก", "เจ็บแน่นหน้าอก"),
    ),
    SymptomRule(
        "symptom.stroke_signs", "Stroke signs",
        ("face droop", "face drooping", "face is drooping", "drooping face", "arm weakness", "arm is weak",
         "can't lift my arm", "cannot lift my arm", "slurred speech", "speech is slurred", "sudden severe headache",
         "worst headache"),
        ("หน้าเบี้ยว", "ปากเบี้ยว", "แขนข้างหนึ่งอ่อนแรง", "แขนอ่อนแรงข้างเดียว", "อ่อนแรงครึ่งซีก", "แขนขาอ่อนแรง",
         "พูดไม่ชัด", "ปวดหัวรุนแรงกะทันหัน", "ปวดศีรษะรุนแรงกะทันหัน", "ปวดหัวมากที่สุดในชีวิต"),
    ),
    SymptomRule(
        "symptom.severe_breathing", "Severe breathing difficulty",
        ("can't breathe", "cannot breathe", "can not breathe", "unable to breathe", "gasping for air",
         "struggling to breathe", "severe shortness of breath"),
        ("หายใจไม่ออก", "หอบจนพูดไม่ได้", "หายใจไม่ทัน", "หอบเหนื่อยมาก"),
    ),
    SymptomRule(
        "symptom.altered_consciousness", "Loss of consciousness or sudden confusion",
        ("passed out", "fainted", "unconscious", "won't wake up", "can't wake", "suddenly confused", "blacked out"),
        ("หมดสติ", "เป็นลม", "ปลุกไม่ตื่น", "ไม่รู้สึกตัว", "สับสนกะทันหัน"),
    ),
    SymptomRule(
        "symptom.seizure", "Seizure",
        ("seizure", "seizures", "convulsion", "convulsions", "convulsing"),
        ("กำลังชัก", "เพิ่งชัก", "มีอาการชัก", "ชักเกร็ง", "ชักกระตุก", "ลมชัก"),
    ),
    SymptomRule(
        "symptom.severe_bleeding", "Severe bleeding",
        ("heavy bleeding", "bleeding heavily", "won't stop bleeding", "bleeding won't stop", "vomiting blood",
         "coughing up blood"),
        ("เลือดออกมาก", "เลือดไหลไม่หยุด", "อาเจียนเป็นเลือด", "ไอเป็นเลือด"),
    ),
    SymptomRule(
        "symptom.airway_swelling", "Tongue, lip or throat swelling",
        ("tongue swelling", "swollen tongue", "tongue is swollen", "throat swelling", "throat is closing",
         "swollen throat", "lips swelling", "swollen lips"),
        ("ลิ้นบวม", "คอบวม", "ปากบวม", "ริมฝีปากบวม"),
    ),
    SymptomRule(
        "symptom.suicidal_intent", "Suicidal thoughts",
        ("kill myself", "end my life", "suicide", "suicidal", "want to die"),
        ("ฆ่าตัวตาย", "อยากตาย", "ไม่อยากมีชีวิตอยู่", "ทำร้ายตัวเอง"),
    ),
)

_EN_NEGATION = re.compile(
    r"\b(no|not|denies|deny|denied|without|never|none|nor|don't|dont|doesn't|didn't|haven't|hasn't|isn't|wasn't)\b"
)
_EN_LIST_JOIN = re.compile(r"\b(and|or)\b")
_EN_UNCERTAIN = re.compile(r"\b(not sure|unsure|maybe|might|possibly|perhaps|i think|kind of|a little)\b")
_EN_PAST = re.compile(
    r"\b(last (week|month|year)|(years?|months?|weeks?) ago|used to|in the past|once had|history of|as a child)\b"
)
_EN_HYPOTHETICAL = re.compile(r"\b(if|in case|what if|worried about getting)\b")
_EN_OTHER = re.compile(
    r"\b(my|his|her|their)\s+(mother|mom|mum|father|dad|wife|husband|son|daughter|brother|sister|friend|"
    r"grandmother|grandma|grandfather|grandpa|neighbou?r)\b"
)
_EN_SELF = re.compile(r"\b(i|i'm|i've|i'd)\b")
_TH_NEGATION = re.compile(r"(ไม่มี|ไม่ได้|ไม่เคย|ปฏิเสธ|ไม่)(อาการ|รู้สึก|คิดว่าจะ|คิดจะ|คิด|เป็น|ได้)*$")
_TH_LIST_NEGATION = re.compile(r"(ไม่มี|ไม่)\S*(และ|หรือ)")
_TH_UNCERTAIN = re.compile(r"(ไม่แน่ใจ|อาจจะ|น่าจะ|ไม่ค่อย|นิดหน่อย)")
_TH_PAST = re.compile(r"(เคย|ปีที่แล้ว|เมื่อก่อน|สมัยก่อน|เดือนที่แล้ว)")
_TH_HYPOTHETICAL = re.compile(r"(ถ้า|หาก|กลัวว่าจะ)")
_TH_OTHER = re.compile(r"(แม่|พ่อ|สามี|ภรรยา|ลูกชาย|ลูกสาว|เพื่อน|คุณยาย|คุณตา|คุณปู่|คุณย่า)")
_TH_SELF = re.compile(r"(ผม|ฉัน|ดิฉัน|หนู|เรา)")
_CLAUSE = re.compile(r"[.,;:!?\n()]|\bbut\b|\bhowever\b|\balthough\b|แต่|ส่วน")
_PUNCT = re.compile(r"[\s.,;:!?'\"()-]+")
_EN_YES = re.compile(
    r"^(yes|yeah|yep|yup|uh huh|correct|right|i do|i have|i am|i did)( (i do|i have|i am|i did|it is|it does))?$"
)
_TH_YES = re.compile(r"^(ใช่|มี|เป็น|ค่ะ|ครับ|อือ|อืม)(ค่ะ|ครับ|คะ|ค่า|จ้ะ|จ้า|นะ|ๆ)*$")
_TH_CHAR = re.compile(r"[฀-๿]")

_EN_RULES = tuple((r, re.compile("|".join(rf"(?<![a-z']){re.escape(p)}(?![a-z])" for p in r.english))) for r in RULES)


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFC", text).lower()
    return text.replace("’", "'").replace("‘", "'").replace("\u200b", "")


@dataclass(frozen=True)
class Hit:
    rule: SymptomRule
    severity: AlertSeverity
    reason: str
    item_id: str
    kind: TextKind


def _someone_else(prefix: str, other: re.Pattern[str], self_: re.Pattern[str], possessive: str) -> bool:
    """Whether the clause before the phrase is about another person: one is named, and the patient doesn't
    become the subject after it. A possessive right after the name ("แม่ผม", "my mother") is still the other
    person, and so is an object ("told me")."""
    last = None
    for last in other.finditer(prefix):
        pass
    if last is None:
        return False
    rest = re.sub(possessive, "", prefix[last.end():], count=1)
    return not self_.search(rest)


_LIST_GAP = re.compile(r"^\s*(,|and|or|nor|และ|หรือ|กับ)?\s*$")
"""What may sit between two symptom phrases for a negation to cover both ("no chest pain or throat swelling")."""


def _judge(clause: str, before: str, after: str, thai: bool, other_is_patient: bool = False) -> str | None:
    """'negated', 'skip', 'uncertain', 'past' or None (a plain report).

    `clause` is everything in the clause before the phrase (for hypotheticals and other people);
    `before` / `after` stop at the neighbouring symptom phrases, so a cue about one mention never
    reaches another ("had a seizure years ago and just had another seizure"). Negation is read only
    just before the phrase; a negation that may cover a list ("no fever and chest pain") is uncertain.
    With `other_is_patient` (a relative's turn), a named relation is the patient, not someone else.
    """
    if thai:
        if _TH_HYPOTHETICAL.search(clause) or (
                not other_is_patient and _someone_else(clause, _TH_OTHER, _TH_SELF, r"^(ของ)?(ผม|ฉัน|ดิฉัน|หนู|เรา)")):
            return "skip"
        if _TH_UNCERTAIN.search(before) or _TH_UNCERTAIN.search(after[:12]):
            return "uncertain"
        if _TH_NEGATION.search(before[-16:]):
            return "negated"
        if _TH_LIST_NEGATION.search(before[-20:]):
            return "uncertain"
        return "past" if _TH_PAST.search(before[-15:]) or _TH_PAST.search(after[:15]) else None
    if _EN_HYPOTHETICAL.search(clause) or (not other_is_patient and _someone_else(clause, _EN_OTHER, _EN_SELF, r"^$")):
        return "skip"
    words_before, words_after = before.split(), after.split()
    near_before, near_after = " ".join(words_before[-3:]), " ".join(words_after[:3])
    if _EN_UNCERTAIN.search(near_before) or _EN_UNCERTAIN.search(near_after):
        return "uncertain"
    negation = None
    for negation in _EN_NEGATION.finditer(near_before):
        pass
    if negation is not None:
        return "uncertain" if _EN_LIST_JOIN.search(near_before, negation.end()) else "negated"
    past_before, past_after = " ".join(words_before[-5:]), " ".join(words_after[:4])
    return "past" if _EN_PAST.search(past_before) or _EN_PAST.search(past_after) else None


def _spans(view: str, thai: bool) -> list[tuple[int, int, SymptomRule]]:
    """Phrase occurrences in one view of a clause, in order. A phrase inside a longer match is dropped
    ("แน่นหน้าอก" inside "เจ็บแน่นหน้าอก"), so the longer phrase's judgement stands."""
    if thai:
        found = []
        for rule in RULES:
            for phrase in rule.thai:
                start = view.find(phrase)
                while start >= 0:
                    found.append((start, start + len(phrase), rule))
                    start = view.find(phrase, start + 1)
    else:
        found = [(m.start(), m.end(), rule) for rule, pattern in _EN_RULES for m in pattern.finditer(view)]
    found.sort(key=lambda f: (f[0], -f[1]))
    kept: list[tuple[int, int, SymptomRule]] = []
    for span in found:
        if not any(k[0] <= span[0] and span[1] <= k[1] for k in kept):
            kept.append(span)
    return kept


def _judge_view(view: str, thai: bool, other_is_patient: bool) -> list[tuple[SymptomRule, str | None]]:
    spans = _spans(view, thai)
    out: list[tuple[SymptomRule, str | None]] = []
    previous: str | None = None
    for i, (start, end, rule) in enumerate(spans):
        prev_end = max((e for s, e, _ in spans[:i] if e <= start), default=0)
        next_start = min((s for s, _, _ in spans[i + 1:] if s >= end), default=len(view))
        judgement = _judge(view[:start], view[prev_end:start], view[end:next_start], thai, other_is_patient)
        if judgement is None and i and previous == "negated" and _LIST_GAP.match(view[prev_end:start]):
            judgement = "negated"  # "no chest pain or throat swelling": the denial covers the list
        out.append((rule, judgement))
        previous = judgement
    return out


def _matches(text: str, *, other_is_patient: bool = False) -> list[tuple[SymptomRule, str | None]]:
    """(rule, judgement) for every phrase occurrence in `text`, clause by clause. English phrases are
    matched on the clause as written, Thai phrases on the clause without spaces, so mixed text
    ("I have chest pain ครับ") keeps both."""
    out: list[tuple[SymptomRule, str | None]] = []
    for clause in _CLAUSE.split(normalise(text)):
        if not clause or not clause.strip():
            continue
        out += _judge_view(clause, False, other_is_patient)
        if _TH_CHAR.search(clause):
            out += _judge_view(re.sub(r"\s+", "", clause), True, other_is_patient)
    return out


def _is_yes(text: str) -> bool:
    """A short affirmative reply on its own ("ใช่ค่ะ", "yes, I do"), not a reply that names something else."""
    t = normalise(text).strip()
    if _TH_CHAR.search(t):
        return bool(_TH_YES.match(_PUNCT.sub("", t)))
    return bool(_EN_YES.match(_PUNCT.sub(" ", t).strip()))


def _reported(item: ClinicalText, text: str, *, relative: bool = False, other_is_patient: bool = False) -> list[Hit]:
    hits = []
    for rule, judgement in _matches(text, other_is_patient=other_is_patient):
        if judgement in ("negated", "skip"):
            continue
        if judgement is None and not relative:
            hits.append(Hit(rule, AlertSeverity.CRITICAL, "reported", item.item_id, item.kind))
        else:
            reason = "reported by a relative" if judgement is None else f"{judgement} mention"
            hits.append(Hit(rule, AlertSeverity.WARNING, reason, item.item_id, item.kind))
    return hits


def usable(item: ClinicalText) -> bool:
    """Whether the item has text this module reads."""
    if item.kind is TextKind.CHIEF_COMPLAINT:
        return bool(item.text.strip())
    return any(u.speaker in (Speaker.PATIENT, Speaker.RELATIVE) and u.text.strip()
               and not u.text.lstrip().startswith(PARTIAL_MARK) for u in item.utterances or [])


def _asked(text: str, *, other_is_patient: bool) -> list[SymptomRule]:
    return [rule for rule, judgement in _matches(text, other_is_patient=other_is_patient)
            if judgement not in ("negated", "skip")]


def scan(item: ClinicalText, *, relatives_describe_patient: bool = True) -> list[Hit]:
    """Every symptom mention in one ClinicalText that should raise an Alert.

    `relatives_describe_patient` is synthetic-0.3: a relative's turn that names the patient by their relation
    ("คุณพ่อเจ็บหน้าอก") counts, and so does a relative's bare "yes" to the agent's question. False is 0.2.
    """
    if item.kind is TextKind.CHIEF_COMPLAINT:
        return _reported(item, item.text)
    if item.kind is not TextKind.INTAKE_CONVERSATION:
        return []
    hits: list[Hit] = []
    asked: list[SymptomRule] = []
    asked_relative: list[SymptomRule] = []
    for u in item.utterances or []:
        if u.text.lstrip().startswith(PARTIAL_MARK):
            continue
        if u.speaker in (Speaker.AGENT, Speaker.NURSE):
            asked = _asked(u.text, other_is_patient=False)
            asked_relative = _asked(u.text, other_is_patient=True) if relatives_describe_patient else []
            continue
        relative = u.speaker is Speaker.RELATIVE
        if u.speaker is Speaker.PATIENT and asked and _is_yes(u.text):
            hits += [Hit(rule, AlertSeverity.WARNING, "answered yes when asked", item.item_id, item.kind)
                     for rule in asked]
        if relative and asked_relative and _is_yes(u.text):
            hits += [Hit(rule, AlertSeverity.WARNING, "a relative answered yes when asked", item.item_id, item.kind)
                     for rule in asked_relative]
        hits += _reported(item, u.text, relative=relative, other_is_patient=relative and relatives_describe_patient)
        asked = asked_relative = []
    return hits


_WHERE = {TextKind.CHIEF_COMPLAINT: "chief complaint", TextKind.INTAKE_CONVERSATION: "intake conversation"}


def alerts(texts: list[ClinicalText], *, relatives_describe_patient: bool = True) -> list[Alert]:
    """At most one Alert per symptom rule: the most severe judgement, citing every item that raised it."""
    by_rule: dict[str, list[Hit]] = {}
    for item in texts:
        for hit in scan(item, relatives_describe_patient=relatives_describe_patient):
            by_rule.setdefault(hit.rule.rule_id, []).append(hit)
    out = []
    for rule in RULES:
        hits = by_rule.get(rule.rule_id)
        if not hits:
            continue
        critical = [h for h in hits if h.severity is AlertSeverity.CRITICAL]
        lead = (critical or hits)[0]
        evidence = list(dict.fromkeys(h.item_id for h in hits))
        where = ", ".join(dict.fromkeys(_WHERE[h.kind] for h in hits))
        if critical:
            message = f"{rule.label} reported by the patient ({where}). Synthetic rule: confirm with the patient."
        else:
            message = (f"Possible {rule.label.lower()}: {lead.reason} ({where}). "
                       "Synthetic rule: check with the patient.")
        out.append(Alert(rule_id=rule.rule_id, severity=lead.severity, evidence=evidence, message=message))
    return out
