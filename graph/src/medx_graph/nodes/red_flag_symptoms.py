"""Symptom red flags read from what the patient said (part of `rules:redflag` synthetic-0.2 to 0.6).

SYNTHETIC STARTER LEXICON, NOT CLINICALLY VALIDATED. The phrases, the negation handling and the
severities exist so the demo and the tests have symptom red flags. The clinical advisor must
review them before any use beyond synthetic data (proposal question D16).

What it reads (deterministic text only, never a model's output):
- a `chief_complaint` ClinicalText: its whole `text`;
- an `intake_conversation` ClinicalText: its `utterances`. Patient turns count in full; relative
  turns raise at most a WARNING; agent and nurse turns are only used to spot a short "yes" answer
  to a question about a symptom (from the patient, or from 0.3 a relative). `[partial]` turns (cut
  off mid-sentence) are skipped. A conversation without labelled utterances is not read: the agent's
  own questions are mixed into its plain text.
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

synthetic-0.4 (27 Nov 2026) closes gaps found on the card-first synthetic set:
- siblings (พี่ชาย, น้องสาว...) count as another person, like parents and spouses;
- Thai cues around an English phrase count in mixed text ("ไม่มี chest pain", "พี่ชายฉันมี chest pain",
  "เมื่อวานมี lip swelling");
- more denial forms: "ไม่ได้มี...", "ไม่ได้คิดอยาก...", "ไม่มีความคิด..."; a Thai list after a denial
  with a short qualifier ("ไม่มีหน้าเบี้ยว แขนขาอ่อนแรงข้างเดียว หรือพูดไม่ชัด"); and an English list
  split by commas ("I don't have any facial drooping, weakness on one side, or slurred speech"). A
  list item joined by "or" / "nor" is denied; one joined by "and" or nothing is uncertain;
- doubt that scopes over a whole clause ("I'm not sure if I had a seizure", "can't tell if");
- yesterday / last night and their Thai forms are past cues, but not after "since" / "started";
- Thai worry ("กลัวว่า...จะ", "กังวลว่า...อาจ") is hypothetical unless a cause or "now" follows it;
- common wording added to the lexicon (see `_ADDED_04`), and "เคยชัก" is always a past mention.

synthetic-0.6 (9 Dec 2026) adds `symptom.thunderclap_headache` (level 5): "worst headache of my life", "sudden
severe headache", a stiff neck, and their Thai forms. Levels 2 to 4 are unchanged.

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
    thai_patterns: tuple[str, ...] = ()
    """Regular expressions for Thai wording that varies inside the phrase ("มุมปากข้างซ้ายตก"). 0.4 only."""
    past_phrases: frozenset[str] = frozenset()
    """Phrases that already say the event is past ("เคยชัก"): a plain match is a past mention. 0.4 only."""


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
"""The 0.2 and 0.3 lexicon, unchanged."""

_ADDED_04: dict[str, tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = {
    # rule_id: (English phrases, Thai phrases, Thai patterns)
    "symptom.chest_pain": (("chest hurts", "chest is hurting", "chest hurting"), (), ()),
    "symptom.stroke_signs": (
        ("face drooped", "facial drooping", "facial droop", "speech was slurred", "slurring my words",
         "slurred my words"),
        (),
        (r"มุมปาก(ข้าง)?(ซ้าย|ขวา|นึง|หนึ่ง)?(ก็)?ตก", r"(แขน|ขา|แขนขา)(ข้าง)?(ซ้าย|ขวา)อ่อนแรง",
         r"อ่อนแรง(ครึ่ง)?ซีก(ซ้าย|ขวา)"),
    ),
    "symptom.severe_breathing": (
        ("severe trouble breathing", "severe difficulty breathing", "can barely breathe", "could barely breathe",
         "can hardly breathe", "could hardly breathe", "really hard time breathing"),
        ("หายใจลำบากมาก", "หายใจแทบไม่ออก"),
        (),
    ),
    "symptom.altered_consciousness": (("blackout", "black out"), (), ()),
    "symptom.seizure": ((), ("เคยชัก", "อาการชัก", "ตัวเองชัก"), ()),
    "symptom.severe_bleeding": (
        ("threw up blood", "throwing up blood", "vomited blood", "vomiting a lot of blood",
         "throwing up a lot of blood"),
        ("อ้วกเป็นเลือด", "อ้วกออกมาเป็นเลือด", "อาเจียนออกมาเป็นเลือด"),
        (),
    ),
    "symptom.airway_swelling": (
        ("lip swelling", "lips were swollen", "lips are swollen", "lips are swelling", "tongue is swelling",
         "tongue swelled"),
        (),
        (),
    ),
    "symptom.suicidal_intent": (
        ("killing myself", "killing himself", "killing herself", "kill himself", "kill herself", "ending my life",
         "end it all", "take my own life", "taking my own life"),
        (),
        (),
    ),
}

RULES_04: tuple[SymptomRule, ...] = tuple(
    SymptomRule(r.rule_id, r.label, r.english + _ADDED_04[r.rule_id][0], r.thai + _ADDED_04[r.rule_id][1],
                _ADDED_04[r.rule_id][2], frozenset({"เคยชัก"}) if r.rule_id == "symptom.seizure" else frozenset())
    for r in RULES
)
"""The 0.4 lexicon: the 0.2 phrases plus `_ADDED_04`."""

THUNDERCLAP = SymptomRule(
    "symptom.thunderclap_headache", "Thunderclap headache or stiff neck (possible subarachnoid haemorrhage or meningitis)",
    ("thunderclap", "thunderclap headache", "worst headache", "worst headache of my life", "worst headache ever",
     "sudden severe headache", "sudden terrible headache", "stiff neck", "neck stiffness", "neck is stiff",
     "neck feels stiff", "stiffness in my neck"),
    ("ปวดหัวรุนแรงที่สุดในชีวิต", "ปวดศีรษะรุนแรงที่สุดในชีวิต", "ปวดหัวมากที่สุดในชีวิต",
     "ปวดศีรษะมากที่สุดในชีวิต", "ปวดหัวรุนแรงเฉียบพลัน", "ปวดศีรษะรุนแรงเฉียบพลัน", "ปวดหัวรุนแรงกะทันหัน",
     "ปวดศีรษะรุนแรงกะทันหัน", "ปวดหัวแบบฟ้าผ่า", "คอแข็ง"),
)
"""Level 5, rule set synthetic-0.6 (9 Dec 2026): sudden worst-ever headache and a stiff neck. The English and Thai phrases that
`symptom.stroke_signs` already has are repeated on purpose: from level 5 a phrase may match in two rules,
so a thunderclap headache raises this Alert as well as the stroke one (which is unchanged). A stiff neck on
its own is also CRITICAL, because it is how meningitis and subarachnoid haemorrhage present."""

RULES_05: tuple[SymptomRule, ...] = (*RULES_04, THUNDERCLAP)
"""The level-5 lexicon (rule set synthetic-0.6): the level-4 rules plus the thunderclap rule, last."""

CURRENT_LEVEL = 5
"""Rule set synthetic-0.N is level N up to 0.4; 0.5 runs level 4 and 0.6 runs level 5 (see `red_flag.SYMPTOM_LEVELS`).
2 is the first symptom lexicon, 3 reads a relative's turn as the patient, 4 adds the gap fixes and lexicon
above, 5 adds the thunderclap rule."""

_EN_NEGATION = re.compile(
    r"\b(no|not|denies|deny|denied|without|never|none|nor|don't|dont|doesn't|didn't|haven't|hasn't|isn't|wasn't)\b"
)
_EN_LIST_JOIN = re.compile(r"\b(and|or)\b")
_EN_UNCERTAIN = re.compile(r"\b(not sure|unsure|maybe|might|possibly|perhaps|i think|kind of|a little)\b")
_EN_UNCERTAIN_SCOPE = re.compile(
    r"\b(not sure|unsure|can't tell|cannot tell|can not tell|don't know|not certain) (if|whether)\b"
)
_EN_PAST = re.compile(
    r"\b(last (week|month|year)|(years?|months?|weeks?) ago|used to|in the past|once had|history of|as a child)\b"
)
_EN_PAST_04 = re.compile(
    r"\b(last (week|month|year)|(years?|months?|weeks?) ago|used to|in the past|once had|history of|as a child"
    r"|(?<!since )(?<!started )(?<!began )(?<!from )(yesterday|last night)|the other day)\b"
)
_EN_HYPOTHETICAL = re.compile(r"\b(if|in case|what if|worried about getting)\b")
_EN_OTHER = re.compile(
    r"\b(my|his|her|their)\s+(mother|mom|mum|father|dad|wife|husband|son|daughter|brother|sister|friend|"
    r"grandmother|grandma|grandfather|grandpa|neighbou?r)\b"
)
_EN_SELF = re.compile(r"\b(i|i'm|i've|i'd)\b")
_EN_LIST_ITEM = re.compile(r"^\s*(or|nor|and)?\s*$")
_TH_NEGATION = re.compile(r"(ไม่มี|ไม่ได้|ไม่เคย|ปฏิเสธ|ไม่)(อาการ|รู้สึก|คิดว่าจะ|คิดจะ|คิด|เป็น|ได้)*$")
_TH_NEGATION_04 = re.compile(r"(ไม่มี|ไม่ได้|ไม่เคย|ปฏิเสธ|ไม่)(อาการ|รู้สึก|คิดว่าจะ|คิดจะ|ความคิด|คิด|เป็น|ได้|มี|อยาก)*$")
_TH_LIST_NEGATION = re.compile(r"(ไม่มี|ไม่)\S*(และ|หรือ)")
_TH_NEGATED_RESULT = re.compile(r"ไม่ได้(หอบ|หายใจลำบาก|เหนื่อย)(หอบ|เหนื่อย|มาก|เลย|ขนาด)?จน(แทบ)?$")
"""0.4: denied breathlessness covers its result ("ไม่ได้หอบจน|หายใจแทบไม่ออก"). Only breathlessness, and not ไม่มี:
"ไม่มีแรงจน...", "ไม่ได้หายใจเต็มปอดจนเจ็บหน้าอก" and "ไม่ได้หอบ ไอจนเจ็บหน้าอก" are reports."""
_TH_CLEFT = re.compile(r"คนที่\S{0,6}$")
_TH_SELF_CLEFT = re.compile(r"^(?:(?!คือ|เป็น).){0,25}(คือ|เป็น)(ผม|ฉัน|ดิฉัน|หนู|เรา)")
"""0.4: "คนที่<symptom>คือผม" is the patient even after another person is named ("พี่ชายพามาส่ง คนที่เจ็บหน้าอกคือผม")."""
"""0.4: "คนที่<symptom>...คือ<someone>" names who has it after the phrase."""
_TH_LIST_QUALIFIER = re.compile(r"^(ข้างเดียว|ข้างหนึ่ง|ข้างนึง|ข้างซ้าย|ข้างขวา|ครึ่งซีก|ทั้งสองข้าง|มาก|เลย){1,2}หรือ$")
"""A short qualifier then "or" / "and" between two denied phrases ("หน้าเบี้ยว|แขนขาอ่อนแรง|ข้างเดียวหรือ|พูดไม่ชัด")."""
_TH_UNCERTAIN = re.compile(r"(ไม่แน่ใจ|อาจจะ|น่าจะ|ไม่ค่อย|นิดหน่อย)")
_TH_PAST = re.compile(r"(เคย|ปีที่แล้ว|เมื่อก่อน|สมัยก่อน|เดือนที่แล้ว)")
_TH_PAST_04 = re.compile(
    r"(เคย|ปีที่แล้ว|เมื่อก่อน|สมัยก่อน|เดือนที่แล้ว|ปีก่อน|สัปดาห์ที่แล้ว|อาทิตย์ที่แล้ว|เมื่อวันก่อน"
    r"|(?<!ตั้งแต่)(?<!เริ่ม)(เมื่อวาน|เมื่อคืน))"
)
_TH_HYPOTHETICAL = re.compile(r"(ถ้า|หาก|กลัวว่าจะ)")
_TH_HYPOTHETICAL_04 = re.compile(r"(ถ้า|หาก|(กลัว|กังวล)ว่า(?:(?!เพราะ|เนื่องจาก|ตอนนี้).){0,20}?(จะ|อาจ))")
_TH_HYPOTHETICAL_CANCEL = re.compile(r"(เพราะ|เนื่องจาก|ตอนนี้|จาก|ผม|ฉัน|ดิฉัน|หนู)")
_TH_NOW_AFTER = re.compile(r"^.{0,6}(ตอนนี้|อยู่|ตั้งแต่|มา.{0,14}แล้ว)")
_TH_FRAME = re.compile(r"(ถาม|ให้บอก|ให้เล่า|ให้พูด)")
"""0.4: "ถ้าถามว่า..." / "ถ้าให้เล่า..." introduces an answer; it is not a conditional."""
_TH_OTHER = re.compile(r"(แม่|พ่อ|สามี|ภรรยา|ลูกชาย|ลูกสาว|เพื่อน|คุณยาย|คุณตา|คุณปู่|คุณย่า)")
_TH_OTHER_04 = re.compile(
    r"(แม่|พ่อ|สามี|ภรรยา|ลูกชาย|ลูกสาว|เพื่อน|คุณยาย|คุณตา|คุณปู่|คุณย่า|พี่ชาย|พี่สาว|น้องชาย|น้องสาว|พี่เขา|น้องเขา)"
)
"""พี่ / น้อง alone are not in it: a patient often calls themself พี่ when talking to a younger nurse."""
_TH_SELF = re.compile(r"(ผม|ฉัน|ดิฉัน|หนู|เรา)")
_TH_POSSESSIVE = r"^(ของ)?(ผม|ฉัน|ดิฉัน|หนู|เรา)"
_TH_SELF_04 = re.compile(r"(ผม|ฉัน|ดิฉัน|หนู|เรา|คุณ)")
"""0.4 adds คุณ: in the agent's question "พี่ชายพาคุณมา ตอนนี้คุณเจ็บหน้าอกไหม" the question is about the patient."""
_TH_POSSESSIVE_04 = r"^(ของ)?(ผม|ฉัน|ดิฉัน|หนู|เรา|คุณ)"
_MIXED_SELF = re.compile(r"(ผม|ฉัน|ดิฉัน|หนู|เรา|คุณ)|(?<![a-z'])(i|i'm|i've|i'd)(?![a-z'])")
_MIXED_POSSESSIVE = r"^\s*(ของ)?\s*(ผม|ฉัน|ดิฉัน|หนู|เรา|คุณ)"
_CLAUSE = re.compile(r"[.,;:!?\n()]|\bbut\b|\bhowever\b|\balthough\b|แต่|ส่วน")
_PUNCT = re.compile(r"[\s.,;:!?'\"()-]+")
_EN_YES = re.compile(
    r"^(yes|yeah|yep|yup|uh huh|correct|right|i do|i have|i am|i did)( (i do|i have|i am|i did|it is|it does))?$"
)
_TH_YES = re.compile(r"^(ใช่|มี|เป็น|ค่ะ|ครับ|อือ|อืม)(ค่ะ|ครับ|คะ|ค่า|จ้ะ|จ้า|นะ|ๆ)*$")
_TH_CHAR = re.compile(r"[฀-๿]")


def _english_patterns(rules: tuple[SymptomRule, ...]) -> tuple[tuple[SymptomRule, re.Pattern[str]], ...]:
    return tuple((r, re.compile("|".join(rf"(?<![a-z']){re.escape(p)}(?![a-z])" for p in r.english))) for r in rules)


@dataclass(frozen=True)
class _Level:
    """What one rule-set version reads. Each older version keeps its exact behaviour (Replay)."""
    level: int
    rules: tuple[SymptomRule, ...]
    english: tuple[tuple[SymptomRule, re.Pattern[str]], ...]
    thai_patterns: tuple[tuple[SymptomRule, re.Pattern[str]], ...]
    th_negation: re.Pattern[str]
    th_past: re.Pattern[str]
    th_hypothetical: re.Pattern[str]
    th_other: re.Pattern[str]
    en_past: re.Pattern[str]

    @property
    def relatives_describe_patient(self) -> bool:
        return self.level >= 3

    @property
    def gap_fixes(self) -> bool:
        return self.level >= 4


def _make_level(level: int) -> _Level:
    rules = RULES_05 if level >= 5 else RULES_04 if level >= 4 else RULES
    new = level >= 4
    return _Level(
        level, rules, _english_patterns(rules),
        tuple((r, re.compile("|".join(r.thai_patterns))) for r in rules if r.thai_patterns),
        _TH_NEGATION_04 if new else _TH_NEGATION, _TH_PAST_04 if new else _TH_PAST,
        _TH_HYPOTHETICAL_04 if new else _TH_HYPOTHETICAL, _TH_OTHER_04 if new else _TH_OTHER,
        _EN_PAST_04 if new else _EN_PAST,
    )


_LEVELS = {n: _make_level(n) for n in (2, 3, 4, 5)}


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


def _hypothetical_th(clause: str, after: str, cfg: _Level) -> bool:
    """From 0.4 a worry ("กลัวว่า...จะ") is not hypothetical when a cause, "from" or "now" follows it, or
    "now" / "still" follows the phrase ("กังวลว่าอาจเป็นหัวใจวายจากอาการเจ็บหน้าอกตอนนี้")."""
    if not cfg.gap_fixes:
        return bool(cfg.th_hypothetical.search(clause))
    last = None
    for last in cfg.th_hypothetical.finditer(clause):
        if _TH_FRAME.match(clause, last.end()):
            last = None
    if last is None:
        return False
    worry = last.group(0)[:2] not in ("ถ้", "หา")  # ถ้า / หาก are plain conditionals
    return not (worry and (_TH_HYPOTHETICAL_CANCEL.search(clause, last.end()) or _TH_NOW_AFTER.match(after)))


_LIST_GAP = re.compile(r"^\s*(,|and|or|nor|และ|หรือ|กับ)?\s*$")
"""What may sit between two symptom phrases for a negation to cover both ("no chest pain or throat swelling")."""

_STRENGTH = ("skip", "uncertain", "negated", "past")


def _judge_th(clause: str, before: str, after: str, other_is_patient: bool, cfg: _Level,
              spaced_clause: str | None = None) -> str | None:
    """Thai cues. `spaced_clause` (0.4, mixed text) is the clause as written: the other-person check reads it
    with English "I" / "my" as the patient too ("พี่ชายพามา I have chest pain" is the patient's report)."""
    if spaced_clause is None:
        self_, possessive = (_TH_SELF_04, _TH_POSSESSIVE_04) if cfg.gap_fixes else (_TH_SELF, _TH_POSSESSIVE)
        someone_else = _someone_else(clause, cfg.th_other, self_, possessive)
    else:
        someone_else = _someone_else(spaced_clause, cfg.th_other, _MIXED_SELF, _MIXED_POSSESSIVE)
    if someone_else and cfg.gap_fixes and _TH_CLEFT.search(before) and _TH_SELF_CLEFT.match(after):
        someone_else = False
    if _hypothetical_th(clause, after, cfg) or (not other_is_patient and someone_else):
        return "skip"
    if cfg.gap_fixes and not other_is_patient and _TH_CLEFT.search(before) and re.match(
            rf"^(?:(?!คือ|คนที่|เป็น|ผม|ฉัน|ดิฉัน|หนู|เรา).){{0,25}}คือ(คุณ)?{cfg.th_other.pattern}", after):
        return "skip"
    if _TH_UNCERTAIN.search(before) or _TH_UNCERTAIN.search(after[:12]):
        return "uncertain"
    if cfg.th_negation.search(before[-16:]) or (cfg.gap_fixes and _TH_NEGATED_RESULT.search(before[-24:])):
        return "negated"
    if _TH_LIST_NEGATION.search(before[-20:]):
        return "uncertain"
    return "past" if cfg.th_past.search(before[-15:]) or cfg.th_past.search(after[:15]) else None


def _judge_en(clause: str, before: str, after: str, other_is_patient: bool, cfg: _Level) -> str | None:
    # From 0.4 the "if" of "not sure if" / "can't tell if" is doubt, not a hypothetical.
    hypothetical = _EN_HYPOTHETICAL.search(_EN_UNCERTAIN_SCOPE.sub(" ", clause) if cfg.gap_fixes else clause)
    if hypothetical or (not other_is_patient and _someone_else(clause, _EN_OTHER, _EN_SELF, r"^$")):
        return "skip"
    words_before, words_after = before.split(), after.split()
    near_before, near_after = " ".join(words_before[-3:]), " ".join(words_after[:3])
    if _EN_UNCERTAIN.search(near_before) or _EN_UNCERTAIN.search(near_after) or (
            cfg.gap_fixes and _EN_UNCERTAIN_SCOPE.search(before)):
        return "uncertain"
    negation = None
    for negation in _EN_NEGATION.finditer(near_before):
        pass
    if negation is not None:
        return "uncertain" if _EN_LIST_JOIN.search(near_before, negation.end()) else "negated"
    past_before, past_after = " ".join(words_before[-5:]), " ".join(words_after[:4])
    return "past" if cfg.en_past.search(past_before) or cfg.en_past.search(past_after) else None


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _judge(clause: str, before: str, after: str, thai: bool, other_is_patient: bool, cfg: _Level) -> str | None:
    """'negated', 'skip', 'uncertain', 'past' or None (a plain report).

    `clause` is everything in the clause before the phrase (for hypotheticals and other people);
    `before` / `after` stop at the neighbouring symptom phrases, so a cue about one mention never
    reaches another ("had a seizure years ago and just had another seizure"). Negation is read only
    just before the phrase; a negation that may cover a list ("no fever and chest pain") is uncertain.
    With `other_is_patient` (a relative's turn), a named relation is the patient, not someone else.
    From 0.4 an English phrase in a clause with Thai also takes the Thai cues around it ("ไม่มี chest
    pain"); the stronger of the two judgements wins, in the order skip, uncertain, negated, past.
    """
    if thai:
        return _judge_th(clause, before, after, other_is_patient, cfg)
    english = _judge_en(clause, before, after, other_is_patient, cfg)
    if not (cfg.gap_fixes and _TH_CHAR.search(clause + before + after)):
        return english
    thai_cue = _judge_th(_squash(clause), _squash(before), _squash(after), other_is_patient, cfg, spaced_clause=clause)
    found = {english, thai_cue}
    return next((j for j in _STRENGTH if j in found), None)


def _spans(view: str, thai: bool, cfg: _Level) -> list[tuple[int, int, SymptomRule]]:
    """Phrase occurrences in one view of a clause, in order. A phrase inside a longer match is dropped
    ("แน่นหน้าอก" inside "เจ็บแน่นหน้าอก"), so the longer phrase's judgement stands."""
    if thai:
        found = []
        for rule in cfg.rules:
            for phrase in rule.thai:
                start = view.find(phrase)
                while start >= 0:
                    found.append((start, start + len(phrase), rule))
                    start = view.find(phrase, start + 1)
        found += [(m.start(), m.end(), rule) for rule, pattern in cfg.thai_patterns for m in pattern.finditer(view)]
    else:
        found = [(m.start(), m.end(), rule) for rule, pattern in cfg.english for m in pattern.finditer(view)]
    found.sort(key=lambda f: (f[0], -f[1]))
    kept: list[tuple[int, int, SymptomRule]] = []
    for span in found:
        # From level 5 only a span of the same rule hides it, so the thunderclap rule can share a phrase with stroke.
        if not any(k[0] <= span[0] and span[1] <= k[1] and (cfg.level < 5 or k[2] is span[2]) for k in kept):
            kept.append(span)
    return kept


def _judge_view(view: str, thai: bool, other_is_patient: bool, cfg: _Level,
                list_open: bool = False) -> list[tuple[SymptomRule, str | None]]:
    """Judge every phrase in one view of a clause. `list_open` (0.4, English) means the clause before it
    ended a denial with a comma, so a phrase at the start of this clause is a list item of that denial."""
    spans = _spans(view, thai, cfg)
    out: list[tuple[SymptomRule, str | None]] = []
    previous: str | None = None
    for i, (start, end, rule) in enumerate(spans):
        prev_end = max((e for s, e, _ in spans[:i] if e <= start), default=0)
        next_start = min((s for s, _, _ in spans[i + 1:] if s >= end), default=len(view))
        gap = view[prev_end:start]
        judgement = _judge(view[:start], gap, view[end:next_start], thai, other_is_patient, cfg)
        if judgement is None and i and previous == "negated" and (
                _LIST_GAP.match(gap) or (thai and cfg.gap_fixes and _TH_LIST_QUALIFIER.match(gap))) and not (
                cfg.gap_fixes and not thai and _EN_REPORTING.search(view[end:next_start])):
            # "no chest pain or throat swelling": the denial covers the list. From 0.4 not when the phrase
            # is followed by its own verb ("no facial drooping and slurred speech is getting worse").
            judgement = "negated"
        if judgement is None and not i and list_open and (item := _EN_LIST_ITEM.match(gap)) and _list_item(view):
            judgement = "negated" if item.group(1) in ("or", "nor") else "uncertain"
        if judgement is None and view[start:end] in rule.past_phrases:
            judgement = "past"
        out.append((rule, judgement))
        previous = judgement
    return out


_EN_REPORTING = re.compile(
    r"\b(i|i'm|i've|me|my|is|are|was|were|have|has|had|feel|feels|it's|it|start|starts|started|began|begun|got|get"
    r"|came|come|comes|now|just|today|tonight|still|again|happening|since|actually|getting|worse|worsening)\b"
)


def _list_item(clause: str) -> bool:
    """A bare list item: at most six words, with no subject or verb that would make it a statement of its own."""
    return len(clause.split()) <= 6 and not _EN_REPORTING.search(clause)


def _clauses(text: str) -> list[tuple[str, str]]:
    """(clause, the separator after it). The clauses are exactly `_CLAUSE.split(text)`."""
    out, pos = [], 0
    for m in _CLAUSE.finditer(text):
        out.append((text[pos:m.start()], m.group(0)))
        pos = m.end()
    out.append((text[pos:], ""))
    return out


def _matches(text: str, *, other_is_patient: bool = False,
             level: int = CURRENT_LEVEL) -> list[tuple[SymptomRule, str | None]]:
    """(rule, judgement) for every phrase occurrence in `text`, clause by clause. English phrases are
    matched on the clause as written, Thai phrases on the clause without spaces, so mixed text
    ("I have chest pain ครับ") keeps both."""
    cfg = _LEVELS[level]
    out: list[tuple[SymptomRule, str | None]] = []
    list_open = False
    for clause, separator in _clauses(normalise(text)):
        if not clause or not clause.strip():
            list_open = list_open and separator == ","
            continue
        english = _judge_view(clause, False, other_is_patient, cfg, list_open and cfg.gap_fixes)
        out += english
        if _TH_CHAR.search(clause):
            out += _judge_view(re.sub(r"\s+", "", clause), True, other_is_patient, cfg)
        # 0.4: a clause that denies a phrase ("I don't have any X,") or continues a denied list ("weakness on one
        # side,") keeps the list open across the comma.
        denied = bool(english) and all(j == "negated" for _, j in english)
        denies = bool(_EN_NEGATION.search(clause)) and denied
        continues = list_open and _list_item(clause) and (denied or not english)
        list_open = separator == "," and (denies or continues)
    return out


def _is_yes(text: str) -> bool:
    """A short affirmative reply on its own ("ใช่ค่ะ", "yes, I do"), not a reply that names something else."""
    t = normalise(text).strip()
    if _TH_CHAR.search(t):
        return bool(_TH_YES.match(_PUNCT.sub("", t)))
    return bool(_EN_YES.match(_PUNCT.sub(" ", t).strip()))


def _reported(item: ClinicalText, text: str, cfg: _Level, *, relative: bool = False,
              other_is_patient: bool = False) -> list[Hit]:
    hits = []
    for rule, judgement in _matches(text, other_is_patient=other_is_patient, level=cfg.level):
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


def _asked(text: str, cfg: _Level, *, other_is_patient: bool) -> list[SymptomRule]:
    return [rule for rule, judgement in _matches(text, other_is_patient=other_is_patient, level=cfg.level)
            if judgement not in ("negated", "skip")]


def scan(item: ClinicalText, *, level: int = CURRENT_LEVEL) -> list[Hit]:
    """Every symptom mention in one ClinicalText that should raise an Alert, read by rule set synthetic-0.`level`.

    From level 3 a relative's turn that names the patient by their relation ("คุณพ่อเจ็บหน้าอก") counts,
    and so does a relative's bare "yes" to the agent's question.
    """
    cfg = _LEVELS[level]
    if item.kind is TextKind.CHIEF_COMPLAINT:
        return _reported(item, item.text, cfg)
    if item.kind is not TextKind.INTAKE_CONVERSATION:
        return []
    hits: list[Hit] = []
    asked: list[SymptomRule] = []
    asked_relative: list[SymptomRule] = []
    for u in item.utterances or []:
        if u.text.lstrip().startswith(PARTIAL_MARK):
            continue
        if u.speaker in (Speaker.AGENT, Speaker.NURSE):
            asked = _asked(u.text, cfg, other_is_patient=False)
            asked_relative = _asked(u.text, cfg, other_is_patient=True) if cfg.relatives_describe_patient else []
            continue
        relative = u.speaker is Speaker.RELATIVE
        if u.speaker is Speaker.PATIENT and asked and _is_yes(u.text):
            hits += [Hit(rule, AlertSeverity.WARNING, "answered yes when asked", item.item_id, item.kind)
                     for rule in asked]
        if relative and asked_relative and _is_yes(u.text):
            hits += [Hit(rule, AlertSeverity.WARNING, "a relative answered yes when asked", item.item_id, item.kind)
                     for rule in asked_relative]
        hits += _reported(item, u.text, cfg, relative=relative,
                          other_is_patient=relative and cfg.relatives_describe_patient)
        asked = asked_relative = []
    return hits


_WHERE = {TextKind.CHIEF_COMPLAINT: "chief complaint", TextKind.INTAKE_CONVERSATION: "intake conversation"}


def alerts(texts: list[ClinicalText], *, level: int = CURRENT_LEVEL) -> list[Alert]:
    """At most one Alert per symptom rule: the most severe judgement, citing every item that raised it."""
    by_rule: dict[str, list[Hit]] = {}
    for item in texts:
        for hit in scan(item, level=level):
            by_rule.setdefault(hit.rule.rule_id, []).append(hit)
    out = []
    for rule in _LEVELS[level].rules:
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
