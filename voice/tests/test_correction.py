"""ASR correction (correction.py): the model proposes fixes for misheard medicine names, and only fixes the rules
accept reach extraction. A correction never touches numbers, negation or hedges, never maps an ordinary word to a
drug, never picks a near neighbour, never changes the saved transcript (Red-flag reads it), and any model problem
leaves extraction reading the transcript as heard."""

from __future__ import annotations

import asyncio
import json

import pytest
from conftest import OWN, FakeModel, make_gateway, make_session
from medx_contracts.common import DataPolicy
from medx_contracts.data import IntakeFields, Speaker
from test_intake import ANSWERS, GOOD, convo, posted_item

from medx_voice import session as session_module
from medx_voice.correction import SYSTEM, TERMS, Fix, apply, check, correct
from medx_voice.intake import Said, Slot
from medx_voice.session import Outcome
from medx_voice.terms import normalize_terms

MEDS = Slot.MEDICATIONS
ALLERGY = Slot.ALLERGIES


def turns(*texts: str, slot: Slot = MEDS) -> list[Said]:
    return [s for s in convo(*((slot, t) for t in texts)) if s.speaker is Speaker.PATIENT]


def fix(turn: int, heard: str, term: str) -> Fix:
    return Fix(turn=turn, heard=heard, term=term)


def patient(said: list[Said]) -> list[str]:
    return [s.text for s in said if s.speaker is Speaker.PATIENT]


# ---------------------------------------------------------------- the rules


def test_misheard_names_are_corrected_in_a_copy():
    said = convo((MEDS, "I take med foreman five hundred milligrams"), (ALLERGY, "แพ้เพนนิซินลินค่ะ"),
                 (MEDS, "I take i view prophin"), (MEDS, "Met Foreman จำขนาดไม่ได้ค่ะ"))
    before = list(said)
    out, kept = apply(said, [fix(1, "med foreman", "metformin"), fix(2, "เพนนิซินลิน", "penicillin"),
                             fix(3, "i view prophin", "ibuprofen"), fix(4, "met foreman", "metformin")])
    assert patient(out) == ["I take metformin five hundred milligrams", "แพ้ penicillin ค่ะ", "I take ibuprofen",
                            "metformin จำขนาดไม่ได้ค่ะ"]
    assert [(c.turn, c.heard, c.term) for c in kept] == [
        (1, "med foreman", "metformin"), (2, "เพนนิซินลิน", "penicillin"), (3, "i view prophin", "ibuprofen"),
        (4, "Met Foreman", "metformin")]  # heard as the ASR wrote it
    assert said == before  # the transcript as heard is not changed


def test_numbers_negation_and_hedges_are_never_part_of_a_correction():
    t = turns("ไม่แพ้ asprin ค่ะ", "I take metfomin 500", "I take metfomin five", "I am not allergic asprin",
              "คิดว่าแพ้ asprin", "I can't take asprin", "หยุด asprin แล้ว")
    for f in [fix(1, "ไม่แพ้ asprin", "aspirin"), fix(2, "metfomin 500", "metformin"),
              fix(3, "metfomin five", "metformin"), fix(4, "not allergic asprin", "aspirin"),
              fix(5, "คิดว่าแพ้ asprin", "aspirin"), fix(6, "can't take asprin", "aspirin"),
              fix(7, "หยุด asprin", "aspirin")]:
        assert check(f, t) is None, f
    # The name alone, next to the negation, is fine: the negation stays where it was.
    out, _ = apply(t, [fix(1, "asprin", "aspirin")])
    assert out[0].text == "ไม่แพ้ aspirin ค่ะ"
    # A Thai negation right before the name is still there, spaced off.
    out, _ = apply(turns("ไม่แพ้เพนนิซินลินค่ะ"), [fix(1, "เพนนิซินลิน", "penicillin")])
    assert out[0].text == "ไม่แพ้ penicillin ค่ะ"


def test_ordinary_words_are_not_mapped_to_drugs():
    t = turns("ปวดหัวมาสองวัน", "I take something for my headache", "เป็นความดันค่ะ", "I take it every morning",
              "my blood is normal")
    for f in [fix(1, "ปวดหัว", "paracetamol"), fix(2, "headache", "paracetamol"), fix(2, "something", "simvastatin"),
              fix(3, "ความดัน", "amlodipine"), fix(4, "morning", "morphine"), fix(5, "normal", "tramadol")]:
        assert check(f, t) is None, f
    # English words that sound like a drug (found in review): never mapped, by the word list or the spelling floor.
    t = turns("my kidney hurts", "I did it myself", "I take a painkiller", "it hurts on both sides",
              "I need extra time", "I have insurance", "the colours keep morphing", "I had an operation",
              "my ketone level")
    for f in [fix(1, "kidney", "codeine"), fix(2, "myself", "sulfa"), fix(3, "painkiller", "penicillin"),
              fix(4, "sides", "NSAIDs"), fix(5, "extra", "X-ray"), fix(6, "insurance", "insulin"),
              fix(7, "morphing", "morphine"), fix(8, "operation", "domperidone"), fix(9, "ketone", "codeine")]:
        assert check(f, t) is None, f


def test_short_names_need_a_close_spelling():
    # codeine and sulfa have three-letter sound keys, so sound alone is not enough; a close spelling still passes.
    t = turns("I take codein", "แพ้ sulpha ค่ะ", "I take kodeine")
    assert check(fix(1, "codein", "codeine"), t) is not None
    assert check(fix(2, "sulpha", "sulfa"), t) is not None
    assert check(fix(3, "kodeine", "codeine"), t) is not None


def test_correct_names_are_left_alone():
    t = turns("I take penicillin", "I had an insulin shot")
    assert check(fix(1, "penicillin", "amoxicillin"), t) is None
    assert check(fix(2, "insulin shot", "insulin"), t) is None


def test_a_correct_thai_spelling_becomes_the_english_term():
    # terms.py maps only a short list; extraction needs the English term to ground the name.
    t = turns("กินวาร์ฟารินทุกวันค่ะ")
    assert "วาร์ฟาริน" in t[0].text  # not mapped before correction
    out, kept = apply(t, [fix(1, "วาร์ฟาริน", "warfarin")])
    assert out[0].text == "กิน warfarin ทุกวันค่ะ" and len(kept) == 1


def test_thai_amoxicillin_clavulanate_is_one_term():
    assert normalize_terms("กินอะม็อกซี่คลาฟค่ะ") == "กิน amoxicillin-clavulanate ค่ะ"


def test_the_term_must_be_the_closest_by_a_margin():
    t = turns("แพ้ asprin ค่ะ")
    assert check(fix(1, "asprin", "atorvastatin"), t) is None  # a neighbour, not what was heard
    assert check(fix(1, "asprin", "aspirin"), t) is not None


def test_length_must_be_similar():
    t = turns("I take i view prophin and some other things")
    assert check(fix(1, "i view prophin and some other", "ibuprofen"), t) is None


def test_heard_must_be_in_a_finished_turn_on_boundaries():
    t = turns("I take asprin", "กิน med foreman ค่ะ", "แพ้เพนนิซินลินนะ")
    assert check(fix(1, "aspirin tablets", "aspirin"), t) is None  # not in the turn
    assert check(fix(4, "asprin", "aspirin"), t) is None  # no such turn
    assert check(fix(1, "sprin", "aspirin"), t) is None  # inside a word
    assert check(fix(3, "เพนนิซินล", "penicillin"), t) is None  # cuts a Thai vowel sign off (ล|ิ)
    partial = [Said(Speaker.PATIENT, "I take asprin", slot=MEDS, partial=True)]
    assert check(fix(1, "asprin", "aspirin"), partial) is None


def test_onset_and_severity_answers_are_never_corrected():
    assert check(fix(1, "asprin", "aspirin"), turns("asprin", slot=Slot.ONSET)) is None
    assert check(fix(1, "asprin", "aspirin"), turns("asprin", slot=Slot.SEVERITY)) is None


def test_mixed_script_is_refused_and_thai_is_folded():
    assert check(fix(1, "asปิริน", "aspirin"), turns("แพ้ asปิริน")) is None
    # Tone marks and same-sound consonants don't matter: เพณิซิลลิน ~ เพนิซิลลิน.
    assert check(fix(1, "เพณิซิลลิน", "penicillin"), turns("แพ้เพณิซิลลินค่ะ")) is not None


def test_short_acronyms_and_terms_with_digits_stay_with_the_fixed_map():
    assert "CT" not in TERMS and "MRI" not in TERMS and "COVID-19" not in TERMS
    assert check(fix(1, "cat", "CT"), turns("I had a cat scan")) is None


def test_overlapping_corrections_keep_the_first():
    out, kept = apply(turns("I take med foreman"), [fix(1, "med foreman", "metformin"), fix(1, "foreman", "metformin")])
    assert patient(out) == ["I take metformin"] and len(kept) == 1


def test_vocabulary_is_listed_for_the_model():
    assert "metformin" in TERMS and "penicillin" in TERMS
    assert all(term in SYSTEM for term in TERMS)


# ---------------------------------------------------------------- through the Gateway


async def test_model_fixes_go_through_the_rules():
    said = convo((MEDS, "I take med foreman"), (ALLERGY, "ไม่แพ้ asprin"))
    body = {"corrections": [{"turn": 1, "heard": "med foreman", "term": "metformin"},
                            {"turn": 2, "heard": "ไม่แพ้ asprin", "term": "aspirin"}]}  # the second is refused
    model = FakeModel([json.dumps(body, ensure_ascii=False)])
    r = await correct(make_gateway(model), OWN, said, policy=DataPolicy.LOCAL_ONLY, session_id="vs-1")
    assert [(c.heard, c.term) for c in r.corrections] == [("med foreman", "metformin")]
    assert patient(r.said) == ["I take metformin", "ไม่แพ้ asprin"]
    assert r.tokens_in == 120 and len(r.call_ids) == 1
    sent = json.loads(model.requests[0].content)
    content = sent["messages"][1]["content"]
    assert "[P1] ผู้ป่วย: I take med foreman" in content
    assert "ตอนนี้ทานยาอะไรอยู่บ้างคะ" in content  # the question it answered, for context


async def test_a_model_problem_leaves_the_transcript_as_heard():
    said = convo((MEDS, "I take med foreman"))
    model = FakeModel(["not json", json.dumps({"corrections": [{"turn": 1, "heard": "med foreman",
                                                                "term": "metformin"}]})])
    r = await correct(make_gateway(model), OWN, said, policy=DataPolicy.LOCAL_ONLY, session_id="vs-1")
    assert r.said is said and r.corrections == []
    assert len(model.requests) == 1  # one attempt, no repair: extraction needs the time


# ---------------------------------------------------------------- in a session


async def test_session_corrects_for_extraction_only_and_records_it():
    answers = list(ANSWERS)
    answers[4] = "กินยาพาราเวลาปวดค่ะ แล้วก็ med foreman วันละสองครั้ง"  # P5: metformin misheard
    corrections = {"corrections": [{"turn": 5, "heard": "med foreman", "term": "metformin"}]}
    model = FakeModel([json.dumps(corrections), json.dumps(GOOD, ensure_ascii=False)])
    session, _, backend = make_session(answers, gateway=make_gateway(model), asr_correction=True)

    assert await session.run() is Outcome.COMPLETED
    item = posted_item(backend)
    # The saved transcript and utterances are as heard: Red-flag reads them, never a model's output.
    assert "patient: กิน ยา paracetamol เวลาปวดค่ะ แล้วก็ med foreman วันละสองครั้ง" in item.text
    assert "metformin" not in item.text
    assert [u.text for u in item.utterances if u.speaker is Speaker.PATIENT][4].endswith("med foreman วันละสองครั้ง")
    # Extraction read the corrected turn, and the correction is recorded for the nurse.
    sent = json.loads(model.requests[1].content)["messages"][1]["content"]
    assert "metformin วันละสองครั้ง" in sent and "med foreman" not in sent
    assert [(c.turn, c.heard, c.term) for c in item.extracted.asr_corrections] == [(5, "med foreman", "metformin")]
    assert [m.name for m in item.extracted.medications] == ["paracetamol", "metformin"]
    # All three calls (correction, extraction, meaning check) count in the usage.
    assert backend.changes[-1]["usage"]["llm_tokens_in"] == 360


async def test_correction_out_of_time_extracts_from_the_transcript_as_heard(monkeypatch: pytest.MonkeyPatch):
    async def hang(*args, **kwargs):
        await asyncio.sleep(60)
    monkeypatch.setattr(session_module, "correct", hang)
    answers = list(ANSWERS)
    answers[4] = "กินยาพาราเวลาปวดค่ะ แล้วก็ med foreman วันละสองครั้ง"
    model = FakeModel([json.dumps(GOOD, ensure_ascii=False)])
    session, _, backend = make_session(answers, gateway=make_gateway(model), asr_correction=True,
                                       asr_correction_max_s=0.05)
    assert await session.run() is Outcome.COMPLETED
    assert len(model.requests) == 1  # extraction only
    assert "med foreman" in json.loads(model.requests[0].content)["messages"][1]["content"]
    assert posted_item(backend).extracted.asr_corrections == []


async def test_typed_sessions_are_not_corrected():
    model = FakeModel([json.dumps(GOOD, ensure_ascii=False)])
    session, _, backend = make_session(list(ANSWERS), gateway=make_gateway(model), asr_correction=True, stt="text")
    assert await session.run() is Outcome.COMPLETED
    assert len(model.requests) == 1  # extraction only
    assert posted_item(backend).extracted.asr_corrections == []


def test_no_corrections_leave_the_saved_json_unchanged():
    # Left out of the JSON when empty, so items saved before contract 1.13.0 keep their hashes.
    assert "asr_corrections" not in IntakeFields().model_dump(mode="json")
