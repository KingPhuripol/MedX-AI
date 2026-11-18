"""Intake dialogue and extraction: a Thai synthetic transcript fills IntakeFields, every value needs its own
evidence (R24 B4), hedged / negated / partial / unrelated evidence stays uncertain, numbers and units must be in
the patient's words, and malformed extraction falls back to the transcript with every field flagged."""

from __future__ import annotations

import json

from conftest import EXTERNAL, PATIENT_ID, SESSION_ID, FakeModel, make_gateway, make_session, session_info
from medx_contracts.common import DataPolicy
from medx_contracts.data import ClinicalText, Speaker

from medx_voice.intake import (
    EXTRACTION_FAILED,
    QUESTIONS,
    REASK,
    Dialogue,
    Extraction,
    Said,
    Slot,
    grounded,
    numbers,
    to_intake,
    transcript_for_model,
)
from medx_voice.session import Heard, Outcome
from medx_voice.terms import normalize_keeping_original, normalize_terms

# Synthetic role-play answers, in the order the rules ask (onset is covered by the first answer).
ANSWERS = [
    "ปวดท้องด้านขวาล่างมา 2 วันค่ะ",                          # P1 chief complaint
    "ประมาณ 7 เต็ม 10 ค่ะ",                                    # P2 severity
    "มีไข้ต่ำ ๆ แล้วก็คลื่นไส้ค่ะ",                              # P3 symptoms
    "แพ้เพนิซิลลินค่ะ ขึ้นผื่น",                                 # P4 allergies
    "กินยาพาราเวลาปวดค่ะ แล้วก็เมตฟอร์มินวันละสองครั้ง",          # P5 medications
    "เป็นเบาหวานค่ะ",                                          # P6 past history
]


def ev(turn: int, quote: str) -> dict:
    return {"turn": turn, "quote": quote}


def text_field(status: str, value=None, evidence=None) -> dict:
    return {"status": status, "value": value, "evidence": evidence}


def list_field(status: str, items=(), evidence=None) -> dict:
    return {"status": status, "items": list(items), "evidence": evidence}


def item(value: str, evidence: dict) -> dict:
    return {"value": value, "evidence": evidence}


GOOD = {
    "chief_complaint": text_field("stated", "ปวดท้องด้านขวาล่าง", ev(1, "ปวดท้องด้านขวาล่าง")),
    "onset": text_field("stated", "2 วัน", ev(1, "มา 2 วัน")),
    "severity": text_field("stated", "7/10", ev(2, "7 เต็ม 10")),
    "symptoms": list_field("stated", [item("ไข้ต่ำ ๆ", ev(3, "มีไข้ต่ำ ๆ")), item("คลื่นไส้", ev(3, "คลื่นไส้"))]),
    "allergies": list_field("stated", [item("penicillin (ผื่น)", ev(4, "แพ้ penicillin ค่ะ ขึ้นผื่น"))]),
    "medications": list_field("stated", [
        {"name": "paracetamol", "frequency": "เวลาปวด", "evidence": ev(5, "ยา paracetamol เวลาปวด")},
        {"name": "metformin", "frequency": "วันละ 2 ครั้ง", "evidence": ev(5, "metformin วันละสองครั้ง")},
    ]),
    "past_history": list_field("stated", [item("เบาหวาน", ev(6, "เป็นเบาหวาน"))]),
}


def missing_all() -> dict:
    return {k: (text_field("missing") if k in ("chief_complaint", "onset", "severity") else list_field("missing"))
            for k in GOOD}


def reply(**fields) -> Extraction:
    body = missing_all()
    body.update(fields)
    return Extraction.model_validate(body)


def convo(*turns: tuple[Slot | None, str] | tuple[Slot | None, str, bool]) -> list[Said]:
    """Agent question + patient answer per (slot, answer[, partial]); the answer is normalised like the session."""
    out: list[Said] = []
    for t in turns:
        slot, answer, partial = (t + (False,))[:3]
        if slot is not None:
            out.append(Said(Speaker.AGENT, QUESTIONS[slot].text))
        text, original = normalize_keeping_original(answer)
        out.append(Said(Speaker.PATIENT, text, asr_text=original, slot=slot, partial=partial))
    return out


def posted_item(backend) -> ClinicalText:
    (body,) = backend.items.values()
    return ClinicalText.model_validate(body)


# ---------------------------------------------------------------- end to end


async def test_thai_transcript_fills_intake_fields():
    model = FakeModel([json.dumps(GOOD, ensure_ascii=False)])
    session, transport, backend = make_session(list(ANSWERS), gateway=make_gateway(model))

    assert await session.run() is Outcome.COMPLETED

    # Rules asked every slot but onset (covered by "มา 2 วัน"), then said goodbye and closed the room.
    assert transport.said() == ["greeting", "ask_chief_complaint", "ask_severity", "ask_symptoms", "ask_allergies",
                                "ask_medications", "ask_past_history", "closing"]
    assert transport.room.closed == 1
    assert backend.statuses() == ["extracting", "completed"]
    assert backend.changes[0]["usage"]["audio_seconds"] == 12.5
    assert backend.changes[1]["usage"]["llm_tokens_in"] == 120

    item = posted_item(backend)
    assert item.item_id == f"{SESSION_ID}-intake" == backend.result_item_id
    assert item.patient_id == PATIENT_ID
    assert item.source.kind == "voice_agent" and item.source.record_id == SESSION_ID
    assert item.data_policy is DataPolicy.LOCAL_ONLY
    assert item.kind == "intake_conversation" and item.language == "th"
    patient = [u.text for u in item.utterances if u.speaker is Speaker.PATIENT]
    assert patient[3] == "แพ้ penicillin ค่ะ ขึ้นผื่น"  # Thai-script English normalised
    assert "patient: ปวดท้องด้านขวาล่างมา 2 วันค่ะ" in item.text

    f = item.extracted
    assert f.chief_complaint == "ปวดท้องด้านขวาล่าง"
    assert f.onset == "2 วัน"
    assert f.symptoms == ["ไข้ต่ำ ๆ", "คลื่นไส้", "severity: 7/10"]
    assert f.allergies == ["penicillin (ผื่น)"]
    assert [(m.name, m.frequency, m.dose_value) for m in f.medications] == [
        ("paracetamol", "เวลาปวด", None), ("metformin", "วันละ 2 ครั้ง", None)]
    assert f.medications[1].raw_text == "metformin วันละสองครั้ง"  # the patient's words, not the model's
    assert f.past_history == ["เบาหวาน"]
    assert f.missing_fields == []

    # One call, to the own model (local_only may only go there), with numbered, normalised patient turns.
    (request,) = model.requests
    assert request.url.host == "vllm.test"
    sent = json.loads(request.content)["messages"][1]["content"]
    assert "[P4] ผู้ป่วย: แพ้ penicillin" in sent


async def test_original_asr_text_is_kept_next_to_the_normalised_text():
    model = FakeModel([json.dumps(GOOD, ensure_ascii=False)])
    session, _, backend = make_session(list(ANSWERS), gateway=make_gateway(model))
    assert await session.run() is Outcome.COMPLETED
    lines = posted_item(backend).text.splitlines()
    assert "patient: แพ้ penicillin ค่ะ ขึ้นผื่น [ASR: แพ้เพนิซิลลินค่ะ ขึ้นผื่น]" in lines
    assert "patient: เป็นเบาหวานค่ะ" in lines  # nothing substituted: no ASR note
    assert normalize_keeping_original("ตรวจอีซีจี") == ("ตรวจ ECG", "ตรวจอีซีจี")
    assert normalize_keeping_original("ปวดหัว") == ("ปวดหัว", None)


async def test_uncertain_fields_stay_uncertain():
    answers = ["ปวดหัวมาตั้งแต่เมื่อวานค่ะ", None, None, "ไม่มีค่ะ", "แพ้ยาค่ะ แต่ไม่แน่ใจว่าตัวไหน",
               "แพ้ยาค่ะ แต่ไม่แน่ใจว่าตัวไหน", "จำไม่ได้ค่ะ", "จำไม่ได้ค่ะ", "ไม่ทราบค่ะ", "ไม่ทราบค่ะ"]
    # P1 cc, P2 symptoms "ไม่มีค่ะ", P3/P4 allergies unsure, P5/P6 meds unsure, P7/P8 past history unsure
    body = {
        "chief_complaint": text_field("stated", "ปวดหัว", ev(1, "ปวดหัว")),
        "onset": text_field("stated", "ตั้งแต่เมื่อวาน", ev(1, "ตั้งแต่เมื่อวาน")),
        "severity": text_field("missing"),
        "symptoms": list_field("none", evidence=ev(2, "ไม่มีค่ะ")),
        # Not in the patient's words: invented, so it must not survive.
        "allergies": list_field("stated", [item("aspirin", ev(3, "แพ้ aspirin"))]),
        # The patient said they didn't remember, twice; the model still claims a value.
        "medications": list_field("stated", [{"name": "amlodipine", "evidence": ev(5, "จำไม่ได้")}]),
        "past_history": list_field("uncertain"),
    }
    model = FakeModel([json.dumps(body, ensure_ascii=False)])
    session, transport, backend = make_session(answers, gateway=make_gateway(model))

    assert await session.run() is Outcome.COMPLETED
    f = posted_item(backend).extracted
    assert (f.allergies, f.medications, f.past_history, f.symptoms) == ([], [], [], [])
    assert set(f.missing_fields) == {"allergies:uncertain", "medications:uncertain", "past_history:uncertain",
                                     "severity"}
    assert (f.chief_complaint, f.onset) == ("ปวดหัว", "ตั้งแต่เมื่อวาน")  # stated and grounded: kept
    assert transport.said().count("reask") == 4


async def test_malformed_extraction_saves_transcript_with_fields_flagged():
    model = FakeModel(["not json at all", '{"chief_complaint": "ปวดท้อง"}'])  # bad, then bad after the repair
    session, _, backend = make_session(list(ANSWERS), gateway=make_gateway(model))

    assert await session.run() is Outcome.COMPLETED
    assert len(model.requests) == 2  # one call and the Gateway's one repair
    item = posted_item(backend)
    assert item.text and len(item.utterances) > len(ANSWERS)
    f = item.extracted
    assert (f.chief_complaint, f.onset, f.symptoms, f.allergies, f.medications, f.past_history) == \
        (None, None, [], [], [], [])
    assert EXTRACTION_FAILED in f.missing_fields
    assert {s.value for s in Slot} <= set(f.missing_fields)
    assert backend.statuses() == ["extracting", "completed"]


async def test_local_only_extraction_never_reaches_an_external_provider():
    model = FakeModel([json.dumps(GOOD, ensure_ascii=False)])
    session, _, backend = make_session(list(ANSWERS), gateway=make_gateway(model), extraction_provider=EXTERNAL,
                                       info=session_info(policy=DataPolicy.LOCAL_ONLY))

    assert await session.run() is Outcome.COMPLETED
    assert model.requests == []  # the Gateway refused before sending anything
    assert EXTRACTION_FAILED in posted_item(backend).extracted.missing_fields


async def test_external_allowed_session_may_use_the_external_provider():
    model = FakeModel([json.dumps(GOOD, ensure_ascii=False)])
    session, _, backend = make_session(list(ANSWERS), gateway=make_gateway(model), extraction_provider=EXTERNAL,
                                       info=session_info(policy=DataPolicy.EXTERNAL_ALLOWED))
    assert await session.run() is Outcome.COMPLETED
    assert [r.url.host for r in model.requests] == ["external.test"]
    assert posted_item(backend).data_policy is DataPolicy.EXTERNAL_ALLOWED


# ---------------------------------------------------------------- B4: evidence per value


def test_one_quote_does_not_authorize_a_whole_list():
    said = convo((Slot.ALLERGIES, "แพ้เพนิซิลลินค่ะ"))
    quote = ev(1, "แพ้ penicillin")
    fields, statuses = to_intake(reply(allergies=list_field("stated", [item("penicillin", quote),
                                                                          item("aspirin", quote),
                                                                          item("sulfa", ev(2, "แพ้ sulfa"))])),
                                 said, set())
    assert fields.allergies == ["penicillin"]  # aspirin isn't in the quote; turn 2 doesn't exist
    assert "allergies:uncertain" in fields.missing_fields and statuses["allergies"] == "partly_stated"


def test_evidence_must_be_in_the_turn_it_names():
    said = convo((Slot.CHIEF_COMPLAINT, "ปวดหัวค่ะ"), (Slot.SYMPTOMS, "มีไข้ค่ะ"))
    fields, statuses = to_intake(reply(symptoms=list_field("stated", [item("ไข้", ev(1, "มีไข้"))])), said, set())
    assert fields.symptoms == [] and statuses["symptoms"] == "uncertain"
    fields, _ = to_intake(reply(symptoms=list_field("stated", [item("ไข้", ev(2, "มีไข้"))])), said, set())
    assert fields.symptoms == ["ไข้"]


def test_a_value_the_quote_does_not_say_is_not_kept():
    said = convo((Slot.CHIEF_COMPLAINT, "ปวดท้องค่ะ"))
    fields, statuses = to_intake(reply(chief_complaint=text_field("stated", "ปวดหัว", ev(1, "ปวดท้อง"))), said, set())
    assert fields.chief_complaint is None and statuses["chief_complaint"] == "uncertain"


def test_unrelated_evidence_does_not_authorize_none():
    said = convo((Slot.SYMPTOMS, "ไม่มีค่ะ"), (Slot.ALLERGIES, "ไม่แพ้อะไรค่ะ"), (Slot.MEDICATIONS, "กินยาความดันค่ะ"))
    # "ไม่มีค่ะ" answered the symptoms question, not the medicines one.
    fields, statuses = to_intake(reply(symptoms=list_field("none", evidence=ev(1, "ไม่มีค่ะ")),
                                       allergies=list_field("none", evidence=ev(2, "ไม่แพ้อะไร")),
                                       medications=list_field("none", evidence=ev(1, "ไม่มีค่ะ")),
                                       past_history=list_field("none", evidence=ev(3, "กินยาความดัน"))),
                                 said, set())
    assert statuses["symptoms"] == "none" and statuses["allergies"] == "none"
    assert statuses["medications"] == "uncertain"           # evidence from another question's answer
    assert statuses["past_history"] == "uncertain"          # evidence that isn't a "no" at all
    assert {"medications:uncertain", "past_history:uncertain"} <= set(fields.missing_fields)
    assert "symptoms" not in " ".join(fields.missing_fields)


def test_numbers_and_units_must_be_in_the_evidence():
    said = convo((Slot.SEVERITY, "เจ็ดเต็มสิบค่ะ"), (Slot.MEDICATIONS, "กินเมตฟอร์มินค่ะ แล้วก็ยาความดันห้าร้อยมิลลิกรัม"))
    meds = list_field("stated", [
        # "I take metformin": the model adds a dose the patient never said.
        {"name": "metformin", "dose_value": 500, "dose_unit": "mg", "frequency": "วันละ 2 ครั้ง",
         "evidence": ev(2, "กิน metformin")},
        {"name": "ยาความดัน", "dose_value": 500, "dose_unit": "mg", "evidence": ev(2, "ยาความดันห้าร้อยมิลลิกรัม")},
    ])
    fields, statuses = to_intake(reply(severity=text_field("stated", "8/10", ev(1, "เจ็ดเต็มสิบ")), medications=meds),
                                 said, set())
    metformin, other = fields.medications
    assert (metformin.name, metformin.dose_value, metformin.dose_unit, metformin.frequency) == \
        ("metformin", None, None, None)
    assert (other.dose_value, other.dose_unit) == (500, "mg")  # ห้าร้อย มิลลิกรัม: said, so kept
    assert statuses["medications"] == "partly_stated" and "medications:uncertain" in fields.missing_fields
    assert statuses["severity"] == "uncertain"  # 8 is not in "เจ็ดเต็มสิบ"
    fields, _ = to_intake(reply(severity=text_field("stated", "7/10", ev(1, "เจ็ดเต็มสิบ"))), said, set())
    assert fields.symptoms == ["severity: 7/10"]


def test_number_reading():
    assert numbers("ปวด 7 เต็ม 10") == {7.0, 10.0}
    assert numbers("วันละสองครั้ง") == {2.0}
    assert numbers("สิบสองวัน") == {12.0}
    assert numbers("ยี่สิบเอ็ดวัน") == {21.0}
    assert numbers("ห้าร้อยมิลลิกรัม") == {500.0}
    assert numbers("๓ วัน") == {3.0}
    assert numbers("two days") == {2.0}


def test_hedged_and_negated_evidence_stays_uncertain():
    said = convo((Slot.ALLERGIES, "คิดว่าแพ้เพนิซิลลินค่ะ"), (Slot.SYMPTOMS, "ไม่มีไข้ค่ะ"),
                 (Slot.PAST_HISTORY, "ไม่ได้เป็นเบาหวานค่ะ"))
    fields, statuses = to_intake(reply(allergies=list_field("stated", [item("penicillin", ev(1, "แพ้ penicillin"))]),
                                       symptoms=list_field("stated", [item("ไข้", ev(2, "ไข้"))]),
                                       past_history=list_field("stated", [item("เบาหวาน", ev(3, "เป็นเบาหวาน"))])),
                                 said, set())
    assert (fields.allergies, fields.symptoms, fields.past_history) == ([], [], [])
    assert statuses["allergies"] == statuses["symptoms"] == statuses["past_history"] == "uncertain"

    english = convo((Slot.ALLERGIES, "I think I'm allergic to penicillin"),
                    (Slot.MEDICATIONS, "I'm not taking aspirin anymore"))
    fields, statuses = to_intake(reply(
        allergies=list_field("stated", [item("penicillin", ev(1, "allergic to penicillin"))]),
        medications=list_field("stated", [{"name": "aspirin", "evidence": ev(2, "aspirin")}])), english, set())
    assert fields.allergies == [] and statuses["allergies"] == "uncertain"
    assert fields.medications == [] and statuses["medications"] == "uncertain"
    # A plain statement is kept; "ไม่สบาย" (unwell) is not a negation.
    plain = convo((Slot.ALLERGIES, "แพ้เพนิซิลลินค่ะ"), (Slot.CHIEF_COMPLAINT, "ไม่สบายค่ะ"))
    fields, _ = to_intake(reply(allergies=list_field("stated", [item("penicillin", ev(1, "แพ้ penicillin"))]),
                                chief_complaint=text_field("stated", "ไม่สบาย", ev(2, "ไม่สบาย"))), plain, set())
    assert fields.allergies == ["penicillin"] and fields.chief_complaint == "ไม่สบาย"


def test_partial_turns_never_count_as_evidence():
    said = convo((Slot.ALLERGIES, "แพ้เพนิซิล", True))
    fields, statuses = to_intake(reply(allergies=list_field("stated", [item("penicillin", ev(1, "แพ้เพนิซิล"))])),
                                 said, set())
    assert fields.allergies == [] and statuses["allergies"] == "uncertain"
    assert "(partial, cut off, unconfirmed)" in transcript_for_model(said)


def test_an_answered_slot_is_not_relabelled_missing():
    said = convo((Slot.PAST_HISTORY, "เคยผ่าตัดไส้ติ่งค่ะ"))
    fields, statuses = to_intake(reply(), said, set())
    assert statuses["past_history"] == "uncertain" and "past_history:uncertain" in fields.missing_fields
    assert statuses["allergies"] == "missing" and "allergies" in fields.missing_fields


async def test_unsure_answer_then_silence_stays_uncertain():
    # chief complaint, then allergies: unsure, then silence on the re-ask. The model says "missing".
    answers = ["ปวดหัวมา 2 วันค่ะ", "7 เต็ม 10 ค่ะ", "ไม่มีค่ะ", "ไม่แน่ใจค่ะ", None, "ไม่มีค่ะ", "ไม่มีค่ะ"]
    body = missing_all()
    body["chief_complaint"] = text_field("stated", "ปวดหัว", ev(1, "ปวดหัว"))
    model = FakeModel([json.dumps(body, ensure_ascii=False)])
    session, _, backend = make_session(answers, gateway=make_gateway(model))
    assert await session.run() is Outcome.COMPLETED
    f = posted_item(backend).extracted
    assert "allergies:uncertain" in f.missing_fields and "allergies" not in f.missing_fields
    assert Slot.ALLERGIES in session.dialogue.unsure_slots()


async def test_a_partial_at_the_turn_timeout_is_marked_and_uncertain():
    # The allergy answer was cut off: the ASR only had a partial when the turn timed out (twice).
    cut = Heard(partial="แพ้เพนิซิลลิน")
    answers = ["ปวดหัวมา 2 วันค่ะ", "7 เต็ม 10 ค่ะ", "ไม่มีค่ะ", cut, cut, "ไม่มีค่ะ", "ไม่มีค่ะ"]
    body = missing_all()
    body["allergies"] = list_field("stated", [item("penicillin", ev(4, "แพ้ penicillin"))])
    model = FakeModel([json.dumps(body, ensure_ascii=False)])
    session, transport, backend = make_session(answers, gateway=make_gateway(model))
    assert await session.run() is Outcome.COMPLETED
    item_ = posted_item(backend)
    assert "[partial] แพ้ penicillin" in [u.text for u in item_.utterances]
    assert "patient: [partial] แพ้ penicillin [ASR: แพ้เพนิซิลลิน]" in item_.text.splitlines()
    assert item_.extracted.allergies == [] and "allergies:uncertain" in item_.extracted.missing_fields
    assert transport.said().count("reask") == 1  # a partial is not an answer: re-asked once


# ---------------------------------------------------------------- dialogue and terms


def test_dialogue_rules():
    d = Dialogue(max_turns=20)
    assert d.next_question().key == "ask_chief_complaint"
    d.record("เจ็บคอมา 3 วัน ปวด 5 เต็ม 10")
    assert d.next_question().key == "ask_symptoms"  # onset and severity both covered
    d.record(None)
    assert d.next_question() is REASK
    d.record("ไม่แน่ใจค่ะ")
    assert d.unsure_slots() == {Slot.SYMPTOMS}
    assert d.next_question().key == "ask_allergies"
    # Unsure, then silence: still unsure, not "no answer".
    d.record("ไม่แน่ใจค่ะ")
    assert d.next_question() is REASK
    d.record(None)
    assert Slot.ALLERGIES in d.unsure_slots() and Slot.ALLERGIES not in d.unanswered_slots()
    # A model suggestion is used only if it names a remaining slot.
    assert d.next_question(Slot.PAST_HISTORY).key == "ask_past_history"
    d.record("ไม่มีค่ะ")
    assert d.next_question(Slot.CHIEF_COMPLAINT).key == "ask_medications"
    d.record(None)
    d.next_question()
    d.record(None)
    assert d.unanswered_slots() == {Slot.MEDICATIONS}


def test_dialogue_is_bounded_by_max_turns():
    d = Dialogue(max_turns=3)
    asked = []
    while (line := d.next_question()) is not None:
        asked.append(line.key)
        d.record(None)
    assert asked == ["ask_chief_complaint", "reask", "ask_onset"]


def test_term_list_and_grounding():
    assert normalize_terms("หมอให้ไปทำซีทีกับเอ็กซ์เรย์ แล้วก็เอ็มอาร์ไอ") == "หมอให้ไปทำ CT กับ X-ray แล้วก็ MRI"
    assert normalize_terms("ตรวจอีซีจีแล้ว") == "ตรวจ ECG แล้ว"
    assert normalize_terms("กินยาพาราค่ะ") == "กิน ยา paracetamol ค่ะ"
    assert grounded("ไข้ ต่ำ", "มีไข้ต่ำ ๆ ค่ะ")
    assert not grounded("แพ้ aspirin", "แพ้ penicillin ค่ะ")
    assert not grounded(None, "อะไรก็ได้")


async def test_no_patient_speech_fails_the_session():
    session, _, backend = make_session([], max_turns=2)
    assert await session.run() is Outcome.FAILED
    assert backend.statuses() == ["failed"] and backend.error == "no_patient_speech"
    assert backend.items == {}


async def test_patient_never_joins():
    from conftest import FakeTransport

    session, transport, backend = make_session([], transport=FakeTransport([], joins=False))
    assert await session.run() is Outcome.FAILED
    assert backend.error == "patient_not_joined"
    assert transport.room.closed == 1


# ---------------------------------------------------------------- B4 attribution within one turn


def med(name: str, quote: str, turn: int = 1, value=None, unit=None, frequency=None) -> dict:
    return {"name": name, "dose_value": value, "dose_unit": unit, "frequency": frequency, "evidence": ev(turn, quote)}


def doses(fields) -> list[tuple]:
    return [(m.name, m.dose_value, m.dose_unit) for m in fields.medications]


def test_each_dose_belongs_to_its_own_medicine_english():
    said = convo((Slot.MEDICATIONS, "Metformin 250 mg and amoxicillin 500 mg"))
    q = "Metformin 250 mg and amoxicillin 500 mg"
    # The model swaps metformin's dose for amoxicillin's: metformin keeps its name only, flagged.
    fields, statuses = to_intake(reply(medications=list_field("stated", [
        med("metformin", q, value=500, unit="mg"), med("amoxicillin", q, value=500, unit="mg")])), said, set())
    assert doses(fields) == [("metformin", None, None), ("amoxicillin", 500, "mg")]
    assert statuses["medications"] == "partly_stated" and "medications:uncertain" in fields.missing_fields
    # The right attribution is kept in full.
    fields, statuses = to_intake(reply(medications=list_field("stated", [
        med("metformin", q, value=250, unit="mg"), med("amoxicillin", q, value=500, unit="mg")])), said, set())
    assert doses(fields) == [("metformin", 250, "mg"), ("amoxicillin", 500, "mg")]
    assert statuses["medications"] == "stated"
    # Only metformin listed: "and" still ends its dose, so amoxicillin's 500 mg can't be borrowed.
    fields, _ = to_intake(reply(medications=list_field("stated", [med("metformin", q, value=500, unit="mg")])),
                          said, set())
    assert doses(fields) == [("metformin", None, None)]
    # No separator at all: the dose is the first amount after the name.
    run_on = convo((Slot.MEDICATIONS, "metformin 250 mg amoxicillin 500 mg"))
    fields, _ = to_intake(reply(medications=list_field("stated", [
        med("metformin", "metformin 250 mg amoxicillin 500 mg", value=500, unit="mg")])), run_on, set())
    assert doses(fields) == [("metformin", None, None)]
    # A dose before the name, or a unit not right after the number, is not this medicine's dose.
    other = convo((Slot.MEDICATIONS, "500 mg of something, then metformin twice a day"))
    fields, _ = to_intake(reply(medications=list_field("stated", [
        med("metformin", "500 mg of something, then metformin twice a day", value=500, unit="mg")])), other, set())
    assert doses(fields) == [("metformin", None, None)]


def test_each_dose_belongs_to_its_own_medicine_thai():
    said = convo((Slot.MEDICATIONS, "กินเมตฟอร์มิน 250 มิลลิกรัม กับอะม็อกซีซิลลิน 500 มิลลิกรัมค่ะ"))
    (turn,) = [s for s in said if s.speaker is Speaker.PATIENT]
    q = turn.text  # normalised: "กิน metformin 250 มิลลิกรัม กับ amoxicillin 500 มิลลิกรัมค่ะ"
    fields, statuses = to_intake(reply(medications=list_field("stated", [
        med("metformin", q, value=500, unit="mg"), med("amoxicillin", q, value=500, unit="mg")])), said, set())
    assert doses(fields) == [("metformin", None, None), ("amoxicillin", 500, "mg")]
    assert statuses["medications"] == "partly_stated"
    fields, statuses = to_intake(reply(medications=list_field("stated", [
        med("metformin", q, value=250, unit="mg"), med("amoxicillin", q, value=500, unit="mg")])), said, set())
    assert doses(fields) == [("metformin", 250, "mg"), ("amoxicillin", 500, "mg")]
    # Thai number words and no spaces: "สองร้อยห้าสิบ" (250) is metformin's, "ห้าร้อย" (500) amoxicillin's.
    words = convo((Slot.MEDICATIONS, "เมตฟอร์มินสองร้อยห้าสิบมิลลิกรัมและอะม็อกซีซิลลินห้าร้อยมิลลิกรัม"))
    (turn,) = [s for s in words if s.speaker is Speaker.PATIENT]
    fields, _ = to_intake(reply(medications=list_field("stated", [
        med("metformin", turn.text, value=500, unit="mg"), med("amoxicillin", turn.text, value=500, unit="mg")])),
        words, set())
    assert doses(fields) == [("metformin", None, None), ("amoxicillin", 500, "mg")]
    fields, _ = to_intake(reply(medications=list_field("stated", [
        med("metformin", turn.text, value=250, unit="mg")])), words, set())
    assert doses(fields) == [("metformin", 250, "mg")]


def test_frequency_belongs_to_its_own_medicine():
    q = "metformin 500 mg, twice a day, and aspirin once a day"
    said = convo((Slot.MEDICATIONS, q))
    fields, _ = to_intake(reply(medications=list_field("stated", [
        med("metformin", q, value=500, unit="mg", frequency="twice a day"),
        med("aspirin", q, frequency="twice a day")])), said, set())
    assert [(m.name, m.dose_value, m.frequency) for m in fields.medications] == [
        ("metformin", 500, "twice a day"), ("aspirin", None, None)]


def test_none_needs_a_field_wide_denial_english():
    said = convo((Slot.ALLERGIES, "No penicillin allergy, but I'm allergic to amoxicillin"),
                 (Slot.MEDICATIONS, "I don't take aspirin"))
    fields, statuses = to_intake(reply(allergies=list_field("none", evidence=ev(1, "No penicillin allergy")),
                                       medications=list_field("none", evidence=ev(2, "I don't take aspirin"))),
                                 said, set())
    assert statuses["allergies"] == "uncertain" and statuses["medications"] == "uncertain"
    assert {"allergies:uncertain", "medications:uncertain"} <= set(fields.missing_fields)
    fields, statuses = to_intake(reply(allergies=list_field("stated", [
        item("amoxicillin", ev(1, "allergic to amoxicillin"))])), said, set())
    assert fields.allergies == ["amoxicillin"] and statuses["allergies"] == "stated"
    plain = convo((Slot.ALLERGIES, "No, I don't have any allergies."), (Slot.MEDICATIONS, "I don't take any medicines"))
    fields, statuses = to_intake(reply(allergies=list_field("none", evidence=ev(1, "No")),
                                       medications=list_field("none", evidence=ev(2, "I don't take any medicines"))),
                                 plain, set())
    assert statuses["allergies"] == "none" and statuses["medications"] == "none"


def test_none_needs_a_field_wide_denial_thai():
    said = convo((Slot.ALLERGIES, "ไม่แพ้เพนิซิลลินค่ะ แต่แพ้อะม็อกซีซิลลิน"), (Slot.MEDICATIONS, "ไม่ได้กินแอสไพรินแล้วค่ะ"))
    fields, statuses = to_intake(reply(allergies=list_field("none", evidence=ev(1, "ไม่แพ้ penicillin")),
                                       medications=list_field("none", evidence=ev(2, "ไม่ได้กิน"))), said, set())
    assert statuses["allergies"] == "uncertain" and statuses["medications"] == "uncertain"
    fields, statuses = to_intake(reply(allergies=list_field("stated", [
        item("amoxicillin", ev(1, "แพ้ amoxicillin"))])), said, set())
    assert fields.allergies == ["amoxicillin"] and statuses["allergies"] == "stated"
    plain = convo((Slot.ALLERGIES, "ไม่แพ้อะไรค่ะ"), (Slot.MEDICATIONS, "ไม่ได้ทานยาอะไรค่ะ"),
                  (Slot.SYMPTOMS, "ไม่มีค่ะ"), (Slot.PAST_HISTORY, "ไม่มีไข้ค่ะ"))
    fields, statuses = to_intake(reply(allergies=list_field("none", evidence=ev(1, "ไม่แพ้อะไร")),
                                       medications=list_field("none", evidence=ev(2, "ไม่ได้ทานยา")),
                                       symptoms=list_field("none", evidence=ev(3, "ไม่มี")),
                                       past_history=list_field("none", evidence=ev(4, "ไม่มีไข้"))), plain, set())
    assert statuses["allergies"] == statuses["medications"] == statuses["symptoms"] == "none"
    assert statuses["past_history"] == "uncertain"  # "no fever" denies one thing, not the whole field
