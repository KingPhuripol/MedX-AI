"""Red-flag synthetic-0.2 to 0.4 (S1-R74): symptom rules on what the patient said, and the shock index."""

from __future__ import annotations

import asyncio
from datetime import datetime

from conftest import SYN, identity, items_t1, snap, vitals
from medx_contracts import examples as ex
from medx_contracts.common import DataPolicy
from medx_contracts.data import ClinicalText, IntakeFields, Speaker, TextKind, Utterance
from medx_contracts.graph import GraphNode
from medx_contracts.model_io import RunContext
from medx_contracts.nodes import NodeKind
from medx_contracts.outputs import AlertSeverity, check_output

from medx_graph import Stage, compile_graph, demo_profile
from medx_graph.nodes import red_flag
from medx_graph.nodes import red_flag_symptoms as sym

AT = datetime(2026, 11, 12, 9, 10, tzinfo=ex.BKK)
C, W, I = AlertSeverity.CRITICAL, AlertSeverity.WARNING, AlertSeverity.INFO


def cc(text: str, item_id: str = "it-cc", **kw) -> ClinicalText:
    return ClinicalText(item_id=item_id, patient_id=ex.PATIENT, encounter_id=ex.ENCOUNTER, available_at=ex.T0,
                        source=SYN, kind=TextKind.CHIEF_COMPLAINT, text=text, **kw)


def convo(*turns: tuple[Speaker, str], item_id: str = "it-conv") -> ClinicalText:
    return ClinicalText(item_id=item_id, patient_id=ex.PATIENT, encounter_id=ex.ENCOUNTER, available_at=ex.T0,
                        source=SYN, kind=TextKind.INTAKE_CONVERSATION, text=" ".join(t for _, t in turns),
                        utterances=[Utterance(speaker=s, text=t) for s, t in turns])


def found(*items: ClinicalText) -> list[tuple[str, AlertSeverity]]:
    return [(a.rule_id, a.severity) for a in sym.alerts(list(items))]


def run(inputs: list):
    node = GraphNode(node_id="red_flag", kind=NodeKind.RED_FLAG, provider=demo_profile().provider(NodeKind.RED_FLAG),
                     input_item_ids=["x"])
    ctx = RunContext(graph_id="g", node_id="red_flag", kind=NodeKind.RED_FLAG, produced_at=AT, id_prefix="o-g-rf")
    (alerts,) = asyncio.run(red_flag.run_red_flag(node, ctx, inputs)).outputs
    return alerts


# ---------------------------------------------------------------- symptom rules


def test_clear_reports_in_thai_and_english_are_critical():
    assert found(cc("เจ็บหน้าอกมา 1 ชั่วโมง")) == [("symptom.chest_pain", C)]
    assert found(cc("I have crushing chest pain")) == [("symptom.chest_pain", C)]
    assert found(cc("หน้าเบี้ยว พูดไม่ชัด")) == [("symptom.stroke_signs", C)]
    assert found(cc("I can't breathe")) == [("symptom.severe_breathing", C)]
    assert found(cc("อยากฆ่าตัวตาย")) == [("symptom.suicidal_intent", C)]
    assert found(cc("ลิ้นบวม ปากบวม หลังกินยา")) == [("symptom.airway_swelling", C)]


def test_a_denial_cancels_only_its_own_clause():
    assert found(cc("ไม่มีอาการเจ็บหน้าอก")) == []
    assert found(cc("no chest pain")) == []
    assert found(cc("denies chest pain, but I can't breathe")) == [("symptom.severe_breathing", C)]
    assert found(cc("ไม่มีอาการเจ็บหน้าอกแต่หายใจไม่ออก")) == [("symptom.severe_breathing", C)]


def test_phrases_that_contain_a_negation_still_fire():
    # หายใจไม่ออก ("can't breathe") and เลือดไหลไม่หยุด ("bleeding won't stop") contain ไม่ themselves.
    assert found(cc("หายใจไม่ออก")) == [("symptom.severe_breathing", C)]
    assert found(cc("เลือดไหลไม่หยุด")) == [("symptom.severe_bleeding", C)]


def test_other_people_and_hypotheticals_are_skipped():
    assert found(cc("my mother has chest pain")) == []
    assert found(cc("แม่เจ็บหน้าอก")) == []
    assert found(cc("if I get chest pain what should I do")) == []
    assert found(cc("ถ้าเจ็บหน้าอกต้องทำอย่างไร")) == []
    assert found(cc("อย่าเจ็บหน้าอกอีกเลย")) == [("symptom.chest_pain", C)]  # อย่า is not ย่า (grandmother)


def test_uncertain_and_past_mentions_are_warnings():
    assert found(cc("maybe chest pain")) == [("symptom.chest_pain", W)]
    assert found(cc("ไม่แน่ใจว่าเจ็บหน้าอก")) == [("symptom.chest_pain", W)]
    assert found(cc("had a seizure years ago")) == [("symptom.seizure", W)]  # past marker after the phrase
    assert found(cc("เจ็บหน้าอกเมื่อปีที่แล้ว")) == [("symptom.chest_pain", W)]
    assert found(cc("used to have seizures")) == [("symptom.seizure", W)]
    assert found(cc("เคยชักเกร็ง")) == [("symptom.seizure", W)]


def test_conversation_reads_patient_turns_and_yes_answers():
    conv = convo((Speaker.AGENT, "มีอาการเจ็บหน้าอกไหมคะ"), (Speaker.PATIENT, "ใช่"),
                 (Speaker.AGENT, "Do you have trouble breathing, can't breathe?"), (Speaker.PATIENT, "no"))
    assert found(conv) == [("symptom.chest_pain", W)]  # a bare yes is a WARNING, a no is nothing
    assert sym.alerts([conv])[0].evidence == ["it-conv"]


def test_agent_questions_alone_raise_nothing():
    conv = convo((Speaker.AGENT, "Any chest pain or seizure?"), (Speaker.PATIENT, "I have a cough and fever"))
    assert found(conv) == []


def test_partial_turns_are_skipped_and_relatives_raise_warnings():
    conv = convo((Speaker.PATIENT, "[partial] chest pain"), (Speaker.RELATIVE, "เขาหมดสติไปเมื่อเช้า"))
    assert found(conv) == [("symptom.altered_consciousness", W)]


def test_the_most_severe_mention_wins_and_every_item_is_cited():
    alerts = sym.alerts([cc("maybe chest pain", item_id="a"), cc("เจ็บหน้าอก", item_id="b")])
    assert [(a.rule_id, a.severity, a.evidence) for a in alerts] == [("symptom.chest_pain", C, ["a", "b"])]


def test_model_extraction_is_ignored():
    item = cc("ไอ มีไข้", extracted=IntakeFields(symptoms=["chest pain", "seizure"]))
    assert found(item) == []


def test_demo_intake_raises_no_symptom_alert():
    intake = next(i for i in ex.demo_items() if i.item_id == "it-intake")
    assert sym.usable(intake)
    assert found(intake) == []


# ---------------------------------------------------------------- run_red_flag with text


def test_red_flag_cites_text_and_keeps_its_policy():
    text = cc("chest pain", data_policy=DataPolicy.LOCAL_ONLY)
    alerts = run([vitals(heart_rate=80, sbp=120), text])
    assert [(a.rule_id, a.severity) for a in alerts.alerts if "news2" not in a.rule_id] == [("symptom.chest_pain", C)]
    assert alerts.data_policy is DataPolicy.LOCAL_ONLY
    assert "it-cc" in alerts.cites
    assert check_output(alerts, [vitals(heart_rate=80, sbp=120), text]) == []


def test_unlabelled_conversation_is_flagged_as_unreadable():
    plain = ClinicalText(item_id="it-plain", patient_id=ex.PATIENT, encounter_id=ex.ENCOUNTER, available_at=ex.T0,
                         source=SYN, kind=TextKind.INTAKE_CONVERSATION, text="chest pain")
    alerts = run([vitals(heart_rate=80, sbp=120), plain])
    assert [(a.rule_id, a.severity) for a in alerts.alerts if "news2" not in a.rule_id] == [
        ("coverage.no_usable_patient_text", I)]


# ---------------------------------------------------------------- shock index


def test_shock_index_fires_at_one_in_the_same_item():
    assert [a.rule_id for a in red_flag.check_shock_index(vitals(heart_rate=100, sbp=100))] == \
        [red_flag.SHOCK_INDEX_RULE]
    assert red_flag.check_shock_index(vitals(heart_rate=99, sbp=100)) == []
    assert red_flag.check_shock_index(vitals(heart_rate=120, sbp=0)) == []  # SBP 0 is the sbp_lt_90 rule's job


def test_shock_index_needs_both_values_in_one_item():
    alerts = run([vitals("it-hr", heart_rate=120), vitals("it-bp", sbp=100), cc("ไอ")])
    ids = [a.rule_id for a in alerts.alerts]
    assert red_flag.SHOCK_INDEX_RULE not in ids and "coverage.no_shock_index_pair" in ids


# ---------------------------------------------------------------- Compiler


def test_compiler_feeds_red_flag_only_this_encounters_intake_kinds():
    note = ClinicalText(item_id="it-note", patient_id=ex.PATIENT, encounter_id=ex.ENCOUNTER, available_at=ex.T0,
                        source=SYN, kind=TextKind.CLINICAL_NOTE, text="chest pain")
    old = cc("chest pain", item_id="it-old-cc").model_copy(update={"encounter_id": "e-old"})
    graph = compile_graph(snap([*items_t1(), note, old, cc("ไอ")], ex.T1_TIME), Stage.T1, demo_profile(),
                          identity(at=ex.T1_TIME))
    assert graph.node("red_flag").input_item_ids == ["it-cc", "it-vitals", "it-intake"]  # no note, no old visit


def test_codex_review_cases():
    """Codex review, 25 Nov 2026: denials, list negation, the patient as subject, repeated and timed mentions."""
    assert found(cc("ไม่ได้คิดฆ่าตัวตาย")) == []  # "not thinking about suicide"
    assert found(cc("No fever and chest pain started today")) == [("symptom.chest_pain", W)]  # negation may be a list
    assert found(cc("ไม่มีไข้และเจ็บหน้าอก")) == [("symptom.chest_pain", W)]
    assert found(cc("พ่อพาผมมาเพราะผมเจ็บหน้าอก")) == [("symptom.chest_pain", C)]  # dad brought me, I have it
    assert found(cc("my mother brought me because I have chest pain")) == [("symptom.chest_pain", C)]
    assert found(cc("ไม่เจ็บหน้าอกตอนเช้าตอนนี้เจ็บหน้าอก")) == [("symptom.chest_pain", C)]  # every occurrence
    assert found(cc("I had a seizure years ago and I just had another seizure")) == [("symptom.seizure", C)]
    assert found(cc("not having chest pain")) == []


def test_codex_second_round_cases():
    assert found(cc("No chest pain or throat swelling")) == []  # one denial covers the list
    assert found(cc("ไม่มีอาการเจ็บหน้าอกหรือหายใจไม่ออก")) == []
    assert found(cc("ไม่เจ็บแน่นหน้าอก")) == []  # the nested แน่นหน้าอก is not judged on its own
    assert found(cc("I have chest pain ครับ")) == [("symptom.chest_pain", C)]  # mixed Thai and English
    assert found(cc("I can't breathe ครับ")) == [("symptom.severe_breathing", C)]
    assert found(cc("My mother told me she has chest pain")) == []  # "me" is an object
    assert found(cc("แม่ผมเจ็บหน้าอก")) == []  # "my mother"
    assert found(cc("chest pain and I can't breathe")) == [("symptom.chest_pain", C), ("symptom.severe_breathing", C)]


def test_only_a_bare_yes_confirms_the_question():
    asked = (Speaker.AGENT, "มีอาการเจ็บหน้าอกไหมคะ")
    assert found(convo(asked, (Speaker.PATIENT, "มีไข้ค่ะ"))) == []  # names something else
    assert found(convo(asked, (Speaker.PATIENT, "มีค่ะ"))) == [("symptom.chest_pain", W)]
    assert found(convo((Speaker.AGENT, "Any chest pain?"), (Speaker.PATIENT, "Yes, I do."))) == [("symptom.chest_pain", W)]


def test_graphs_pinned_to_synthetic_0_1_still_run_unchanged():
    old = demo_profile().provider(NodeKind.RED_FLAG).model_copy(update={"model_version": "synthetic-0.1"})
    node = GraphNode(node_id="red_flag", kind=NodeKind.RED_FLAG, provider=old, input_item_ids=["x"])
    ctx = RunContext(graph_id="g", node_id="red_flag", kind=NodeKind.RED_FLAG, produced_at=AT, id_prefix="o-g-rf")
    (alerts,) = asyncio.run(red_flag.run_red_flag(node, ctx, [vitals(heart_rate=100, sbp=100), cc("chest pain")])).outputs
    assert alerts.rule_set_version == "synthetic-0.1" and alerts.alerts == [] and alerts.cites == ["it-v2"]
    newer = old.model_copy(update={"model_version": "synthetic-9"})
    node = node.model_copy(update={"provider": newer})
    assert isinstance(asyncio.run(red_flag.run_red_flag(node, ctx, [])), red_flag.NodeFailure)


def test_the_demo_provider_is_pinned_to_synthetic_0_5():
    ref = demo_profile().provider(NodeKind.RED_FLAG)
    assert (ref.name, ref.model_version) == (red_flag.PROVIDER_NAME, "synthetic-0.6")


# ---------------------------------------------------------------- synthetic-0.3: a relative describes the patient


def test_a_relative_naming_the_patient_by_relation_raises_a_warning():
    # Missed by 0.2 in the card-first synthetic set (outputs/medx-synthetic-gen-20261126, e.g. rf-32, rf-33).
    asked = (Speaker.AGENT, "ตอนนี้คนไข้มีอาการอะไรคะ")
    assert found(convo(asked, (Speaker.RELATIVE, "คุณพ่อเจ็บหน้าอกอยู่ตอนนี้ค่ะ"))) == [("symptom.chest_pain", W)]
    assert found(convo(asked, (Speaker.RELATIVE, "แม่ผมเจ็บหน้าอกอยู่ตอนนี้ครับ"))) == [("symptom.chest_pain", W)]
    assert found(convo(asked, (Speaker.RELATIVE, "ตอนนี้แม่ปากเบี้ยว แล้วก็พูดไม่ชัดค่ะ"))) == [("symptom.stroke_signs", W)]
    assert found(convo((Speaker.RELATIVE, "My mother can't breathe right now"))) == [("symptom.severe_breathing", W)]


def test_a_relative_still_denies_and_asks_hypotheticals():
    assert found(convo((Speaker.RELATIVE, "คุณพ่อไม่ได้เจ็บหน้าอกค่ะ"))) == []
    assert found(convo((Speaker.RELATIVE, "ถ้าคุณแม่เจ็บหน้าอกอีกต้องทำยังไงคะ"))) == []
    assert found(convo((Speaker.RELATIVE, "my father has no chest pain"))) == []


def test_relation_words_still_mean_someone_else_outside_a_relative_turn():
    assert found(cc("แม่เจ็บหน้าอก")) == []
    assert found(convo((Speaker.PATIENT, "แม่ผมเจ็บหน้าอกเมื่อปีที่แล้ว ผมแค่ปวดหัว"))) == []


def test_a_relative_yes_to_a_question_about_the_patient_raises_a_warning():
    asked = (Speaker.AGENT, "คุณพ่อเจ็บหน้าอกไหมคะ")
    assert found(convo(asked, (Speaker.RELATIVE, "ใช่ค่ะ"))) == [("symptom.chest_pain", W)]
    assert found(convo(asked, (Speaker.PATIENT, "ใช่ค่ะ"))) == []  # the patient's yes about their father
    assert found(convo((Speaker.AGENT, "Is your mother having chest pain now?"), (Speaker.RELATIVE, "Yes"))) == [
        ("symptom.chest_pain", W)]


def test_graphs_pinned_to_synthetic_0_2_keep_skipping_the_relation():
    old = demo_profile().provider(NodeKind.RED_FLAG).model_copy(update={"model_version": "synthetic-0.2"})
    node = GraphNode(node_id="red_flag", kind=NodeKind.RED_FLAG, provider=old, input_item_ids=["x"])
    ctx = RunContext(graph_id="g", node_id="red_flag", kind=NodeKind.RED_FLAG, produced_at=AT, id_prefix="o-g-rf")
    text = convo((Speaker.AGENT, "คุณพ่อเจ็บหน้าอกไหมคะ"), (Speaker.RELATIVE, "ใช่ค่ะ คุณพ่อเจ็บหน้าอกอยู่ตอนนี้"))
    (alerts,) = asyncio.run(red_flag.run_red_flag(node, ctx, [text, cc("เจ็บหน้าอก", item_id="it-cc2")])).outputs
    assert alerts.rule_set_version == "synthetic-0.2"
    assert [(a.rule_id, a.evidence) for a in alerts.alerts if a.rule_id.startswith("symptom.")] == [
        ("symptom.chest_pain", ["it-cc2"])]
    assert [a.rule_id for a in run([text]).alerts if a.rule_id.startswith("symptom.")] == ["symptom.chest_pain"]


# ---------------------------------------------------------------- synthetic-0.4: gaps from the card-first synthetic set


def test_siblings_are_another_person():
    assert found(cc("พี่ชายฉันปากเบี้ยว พูดไม่ชัดค่ะ ไม่ใช่ฉัน")) == []
    assert found(cc("น้องชายผมชื่อบาสกำลังชักอยู่ครับ")) == []
    assert found(cc("พี่สาวหนูอาเจียนเป็นเลือดค่ะ")) == []
    assert found(cc("พี่ชายพาผมมาเพราะผมเจ็บหน้าอก")) == [("symptom.chest_pain", C)]  # the patient is the subject
    assert found(convo((Speaker.RELATIVE, "พี่ชายผมตอนนี้หายใจลำบากมากครับ"))) == [("symptom.severe_breathing", W)]
    assert found(cc("หนูหายใจได้ปกติค่ะ คนที่หายใจแทบไม่ออกตอนนี้คือพี่ชายหนู")) == []  # "the one who ... is"
    assert found(cc("ตอนนี้พี่เขาหายใจแทบไม่ออก")) == []
    assert found(cc("พี่เจ็บหน้าอกค่ะ")) == [("symptom.chest_pain", C)]  # พี่ alone can be the patient


def test_thai_cues_around_an_english_phrase_count():
    assert found(cc("ตอนนี้ไม่มี chest pain ค่ะ")) == []
    assert found(cc("ไม่ได้มี seizure นะคะ")) == []
    assert found(cc("พี่ชายฉันชื่อพีท ตอนนี้เขามี chest pain ค่ะ")) == []
    assert found(cc("เมื่อวานมี lip swelling ค่ะ")) == [("symptom.airway_swelling", W)]
    assert found(cc("ไม่แน่ใจว่า blackout ไปแป๊บนึงหรือเปล่า")) == [("symptom.altered_consciousness", W)]
    assert found(cc("ตอนนี้มี chest pain ค่ะ")) == [("symptom.chest_pain", C)]


def test_more_thai_denial_forms():
    assert found(cc("ตอนนี้ไม่ได้มีเลือดออกมาก แล้วก็ไม่ได้อาเจียนเป็นเลือดค่ะ")) == []
    assert found(cc("ตอนนี้ผมไม่ได้คิดอยากฆ่าตัวตายครับ")) == []
    assert found(cc("ไม่มีความคิดอยากฆ่าตัวตายค่ะ")) == []
    assert found(cc("ฉันไม่มีอาการหน้าเบี้ยว แขนขาอ่อนแรงข้างเดียว หรือพูดไม่ชัดค่ะ")) == []
    assert found(cc("ฉันไม่ได้หอบจนหายใจแทบไม่ออกค่ะ")) == []  # the denied cause covers its result
    assert found(cc("ฉันไม่ได้หายใจลำบากจนแทบหายใจไม่ออกค่ะ")) == []
    assert found(cc("ทนไม่ไหวจนหายใจไม่ออก")) == [("symptom.severe_breathing", C)]  # ไม่ไหว is not a denial
    # a qualifier that reports something is not part of the denied list
    assert found(cc("ไม่มีหน้าเบี้ยว ตอนนี้มีพูดไม่ชัด")) == [("symptom.stroke_signs", C)]


def test_an_english_denial_carries_over_a_comma_list():
    no_list = "No, I don't have any facial drooping, weakness on one side, or slurred speech."
    assert found(cc(no_list)) == []
    assert found(cc("I don't have facial drooping, chest pain")) == [("symptom.chest_pain", W)]  # bare item: unsure
    assert found(cc("I don't have fever, chest pain")) == [("symptom.chest_pain", C)]  # no denied phrase: no list
    assert found(cc("I don't have a fever, I have chest pain")) == [("symptom.chest_pain", C)]


def test_doubt_over_a_whole_clause_is_uncertain():
    assert found(cc("I'm not sure if I had a seizure")) == [("symptom.seizure", W)]
    assert found(cc("I can't tell if the left side of my face is drooping")) == [("symptom.stroke_signs", W)]


def test_yesterday_and_last_night_are_past_but_not_since():
    assert found(cc("Last night I could barely breathe")) == [("symptom.severe_breathing", W)]
    assert found(cc("I vomited blood yesterday")) == [("symptom.severe_bleeding", W)]
    assert found(cc("chest pain since yesterday")) == [("symptom.chest_pain", C)]
    assert found(cc("เมื่อวานหายใจลำบากมาก")) == [("symptom.severe_breathing", W)]
    assert found(cc("เจ็บหน้าอกตั้งแต่เมื่อวาน")) == [("symptom.chest_pain", C)]


def test_thai_worry_is_hypothetical_unless_a_cause_or_now_follows():
    assert found(cc("ตอนนี้ไม่มีอาการค่ะ แค่กังวลว่าคืนนี้อาจจะเจ็บหน้าอก")) == []
    assert found(cc("กลัวว่าวันหนึ่งจะปากเบี้ยว")) == []
    assert found(cc("กลัวว่าจะเป็นอะไรร้ายแรงเพราะเจ็บหน้าอกมาก")) == [("symptom.chest_pain", C)]


def test_added_wording_is_matched():
    assert found(cc("ตอนนี้หายใจลำบากมากค่ะ")) == [("symptom.severe_breathing", C)]
    assert found(cc("I'm having severe trouble breathing right now")) == [("symptom.severe_breathing", C)]
    assert found(cc("I'm having thoughts of killing myself")) == [("symptom.suicidal_intent", C)]
    assert found(cc("ตอนนี้มุมปากข้างซ้ายตกค่ะ")) == [("symptom.stroke_signs", C)]
    assert found(cc("He's throwing up blood")) == [("symptom.severe_bleeding", C)]
    assert found(cc("เคยชักเมื่อสองปีก่อน")) == [("symptom.seizure", W)]  # "เคยชัก" is always past
    assert found(cc("ไม่เคยชักค่ะ")) == []
    asked = (Speaker.AGENT, "ตอนนี้หายใจลำบากมากไหมคะ")
    assert found(convo(asked, (Speaker.PATIENT, "ใช่ค่ะ"))) == [("symptom.severe_breathing", W)]


def test_graphs_pinned_to_synthetic_0_3_keep_the_0_3_lexicon():
    old = demo_profile().provider(NodeKind.RED_FLAG).model_copy(update={"model_version": "synthetic-0.3"})
    node = GraphNode(node_id="red_flag", kind=NodeKind.RED_FLAG, provider=old, input_item_ids=["x"])
    ctx = RunContext(graph_id="g", node_id="red_flag", kind=NodeKind.RED_FLAG, produced_at=AT, id_prefix="o-g-rf")
    texts = [cc("ตอนนี้ไม่มี chest pain ค่ะ", item_id="a"), cc("ตอนนี้หายใจลำบากมากค่ะ", item_id="b")]
    (alerts,) = asyncio.run(red_flag.run_red_flag(node, ctx, texts)).outputs
    assert alerts.rule_set_version == "synthetic-0.3"
    assert [(a.rule_id, a.severity) for a in alerts.alerts if a.rule_id.startswith("symptom.")] == [
        ("symptom.chest_pain", C)]
    assert [(a.rule_id, a.severity) for a in run(texts).alerts if a.rule_id.startswith("symptom.")] == [
        ("symptom.severe_breathing", C)]


def test_codex_review_of_0_4():
    # each of these was a CRITICAL in 0.3 that an early 0.4 draft dropped
    assert found(cc("ไม่มีหน้าเบี้ยวค่ะ แล้วก็เจ็บหน้าอกมาก")) == [("symptom.chest_pain", C)]
    assert found(cc("ผมไม่มีแรงจนหายใจไม่ออก")) == [("symptom.severe_breathing", C)]
    assert found(cc("คนที่หายใจไม่ออกคือผมครับ คนที่โทรคือพี่ชายผม")) == [("symptom.severe_breathing", C)]
    assert found(cc("พี่ชายพามา I have chest pain")) == [("symptom.chest_pain", C)]
    assert found(cc("กังวลว่าอาจเป็นหัวใจวายจากอาการเจ็บหน้าอกตอนนี้")) == [("symptom.chest_pain", C)]
    assert found(cc("I don't know, it's new, or chest tightness is the best description.")) == [
        ("symptom.chest_pain", C)]


def test_codex_second_review_of_0_4():
    asked = (Speaker.AGENT, "พี่ชายพาคุณมาส่ง ตอนนี้คุณเจ็บหน้าอกไหมครับ")
    assert found(convo(asked, (Speaker.PATIENT, "ใช่ค่ะ"))) == [("symptom.chest_pain", W)]
    assert found(cc("กังวลว่าจะเป็นหัวใจวาย ผมเจ็บหน้าอกมากครับ")) == [("symptom.chest_pain", C)]
    assert found(cc("กลัวว่าผมจะเจ็บหน้าอกอีก")) == []  # still a worry about the future
    assert found(cc("ผมไม่ได้หายใจเต็มปอดจนเจ็บหน้าอก")) == [("symptom.chest_pain", C)]
    assert found(cc("คนที่หายใจไม่ออกเป็นผมครับ คนที่โทรคือพี่ชายผม")) == [("symptom.severe_breathing", C)]
    assert found(cc("ไม่มีหน้าเบี้ยว เอ๊ะหรือเจ็บหน้าอกกันแน่")) == [("symptom.chest_pain", C)]
    assert found(cc("I have no chest pain, or throat swelling started just now")) == [("symptom.airway_swelling", C)]
    assert found(cc("พี่ชายพามาI have chest pain")) == [("symptom.chest_pain", C)]
    assert found(cc("คุณแม่เจ็บหน้าอก")) == []  # คุณ in a relation word is still the other person


def test_codex_third_review_of_0_4():
    stroke = found(cc("I don't have facial drooping and slurred speech is getting worse"))
    assert stroke == [("symptom.stroke_signs", C)]
    assert found(cc("I don't have facial drooping or slurred speech")) == []
    assert found(cc("ไม่ได้หอบ ไอจนเจ็บหน้าอก")) == [("symptom.chest_pain", C)]
    assert found(cc("ไม่ได้หอบเหนื่อยจนหายใจแทบไม่ออก")) == []
    assert found(cc("กังวลว่าจะเป็นหัวใจวาย เจ็บหน้าอกมาสองชั่วโมงแล้ว")) == [("symptom.chest_pain", C)]
    assert found(cc("พี่ชายพามาส่ง คนที่เจ็บหน้าอกคือผม")) == [("symptom.chest_pain", C)]
    assert found(cc("คนที่เจ็บหน้าอกคือพี่ชายผม")) == []
    assert found(cc("ถ้าถามว่าเป็นอะไร ตอนนี้ I can't breathe")) == [("symptom.severe_breathing", C)]
    assert found(cc("ถ้าเจ็บหน้าอกต้องทำยังไง")) == []


# ---------------------------------------------------------------- synthetic-0.6: thunderclap headache / stiff neck

T = "symptom.thunderclap_headache"


def test_thunderclap_headache_and_stiff_neck_are_critical_in_english_and_thai():
    # The QA case from staging: the stroke rule alone said nothing about the neck.
    assert (T, C) in found(cc("worst headache of my life, sudden onset, neck stiffness"))
    assert found(cc("I had a thunderclap headache")) == [(T, C)]
    assert found(cc("my neck is stiff")) == [(T, C)]
    assert found(cc("ปวดหัวรุนแรงที่สุดในชีวิต")) == [(T, C)]
    assert found(cc("ปวดศีรษะรุนแรงเฉียบพลัน")) == [(T, C)]
    assert found(cc("คอแข็งมากค่ะ")) == [(T, C)]
    assert found(convo((Speaker.PATIENT, "ปวดหัวมาก คอแข็งด้วยครับ"))) == [(T, C)]


def test_thunderclap_rule_shares_phrases_with_stroke_without_changing_it():
    assert found(cc("worst headache of my life")) == [("symptom.stroke_signs", C), (T, C)]
    assert found(cc("ปวดหัวรุนแรงกะทันหัน")) == [("symptom.stroke_signs", C), (T, C)]
    # Levels 2 to 4 run exactly as before: stroke only, no thunderclap rule.
    for level in (2, 3, 4):
        got = [(a.rule_id, a.severity) for a in sym.alerts([cc("worst headache of my life, stiff neck")], level=level)]
        assert got == [("symptom.stroke_signs", C)]
    assert [r.rule_id for r in sym.RULES_04] == [r.rule_id for r in sym.RULES]


def test_thunderclap_rule_handles_negation_and_other_people():
    assert found(cc("no headache, no stiff neck, no neck stiffness")) == []
    assert found(cc("ไม่มีคอแข็ง ไม่ได้ปวดศีรษะรุนแรงเฉียบพลัน")) == []
    assert found(cc("my mother has a stiff neck")) == []
    assert found(cc("if I get a stiff neck what should I do")) == []
    assert found(cc("I had a stiff neck years ago")) == [(T, W)]
    assert found(cc("ปวดหัวธรรมดา คอไม่แข็ง")) == []


def test_the_0_6_node_raises_the_thunderclap_alert_and_0_5_does_not():
    alerts = run([cc("worst headache of my life, sudden onset, neck stiffness")])
    assert alerts.rule_set_version == "synthetic-0.6"
    assert {a.rule_id for a in alerts.alerts if a.rule_id.startswith("symptom.")} == {"symptom.stroke_signs", T}
    old = demo_profile().provider(NodeKind.RED_FLAG).model_copy(update={"model_version": "synthetic-0.5"})
    node = GraphNode(node_id="red_flag", kind=NodeKind.RED_FLAG, provider=old, input_item_ids=["x"])
    ctx = RunContext(graph_id="g", node_id="red_flag", kind=NodeKind.RED_FLAG, produced_at=AT, id_prefix="o-g-rf")
    (legacy,) = asyncio.run(red_flag.run_red_flag(node, ctx, [cc("worst headache of my life, neck stiffness")])).outputs
    assert [a.rule_id for a in legacy.alerts if a.rule_id.startswith("symptom.")] == ["symptom.stroke_signs"]
