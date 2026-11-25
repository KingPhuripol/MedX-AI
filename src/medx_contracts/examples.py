"""A small synthetic patient journey (T1 nurse -> T2 doctor -> T3 pharmacist).

T1 also has example node outputs and the nurse's decision, which T2 then reads.

Used by the tests and exported as JSON so the frontend and backend can mock against
the same shapes. Entirely synthetic; no MIMIC content.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .common import DataPolicy, FileRef, ImageFormat, MedicationEntry, Source, SourceKind, StaffRole, TypeName
from .data import (
    ClinicalText,
    ConfirmedResult,
    CXRImage,
    Decision,
    IntakeFields,
    LabResult,
    LabSeries,
    MedicationList,
    MedicationListKind,
    OutputReview,
    Speaker,
    TextKind,
    Utterance,
    Vitals,
)
from .graph import CaseGraph, Edge, GraphNode, ProviderRef
from .nodes import NodeKind, ProviderKind, ReasoningTask
from .outputs import Alert, Alerts, AlertSeverity, CaseSummary, DepartmentSuggestion, Finding, Findings
from .snapshot import Snapshot, build_snapshot

BKK = timezone(timedelta(hours=7))
T0 = datetime(2026, 11, 12, 9, 0, tzinfo=BKK)
PATIENT = "p-demo-001"
ENCOUNTER = "e-demo-001"

SYN = Source(kind=SourceKind.SYNTHETIC)


def demo_items() -> list:
    return [
        MedicationList(
            item_id="it-home-meds",
            patient_id=PATIENT,
            available_at=T0 - timedelta(days=30),
            source=SYN,
            list_kind=MedicationListKind.PRIOR,
            entries=[
                MedicationEntry(name="Amlodipine", dose_value=5, dose_unit="mg", frequency="OD", route="PO"),
                MedicationEntry(name="Metformin", dose_value=500, dose_unit="mg", frequency="BID", route="PO"),
            ],
        ),
        ClinicalText(
            item_id="it-intake",
            patient_id=PATIENT,
            encounter_id=ENCOUNTER,
            event_time=T0,
            available_at=T0 + timedelta(minutes=8),
            source=Source(kind=SourceKind.VOICE_AGENT),
            kind=TextKind.INTAKE_CONVERSATION,
            text="ผู้ป่วย: เหนื่อยหอบมา 2 วัน ไอมีเสมหะ มีไข้ แพ้ยาเพนิซิลลิน กินยาความดันกับยาเบาหวานอยู่",
            utterances=[
                Utterance(speaker=Speaker.AGENT, text="วันนี้มีอาการอะไรมาคะ", start_s=0.0, end_s=2.1),
                Utterance(speaker=Speaker.PATIENT, text="เหนื่อยหอบมา 2 วัน ไอมีเสมหะ มีไข้", start_s=2.5, end_s=6.0),
            ],
            extracted=IntakeFields(
                chief_complaint="เหนื่อยหอบ",
                onset="2 วัน",
                symptoms=["dyspnea", "productive cough", "fever"],
                allergies=["penicillin"],
                medications=[
                    MedicationEntry(name="ยาความดัน", raw_text="ยาความดัน"),
                    MedicationEntry(name="ยาเบาหวาน", raw_text="ยาเบาหวาน"),
                ],
            ),
        ),
        Vitals(
            item_id="it-vitals",
            patient_id=PATIENT,
            encounter_id=ENCOUNTER,
            event_time=T0 + timedelta(minutes=3),
            available_at=T0 + timedelta(minutes=4),
            source=Source(kind=SourceKind.STAFF_ENTRY),
            data_policy=DataPolicy.EXTERNAL_ALLOWED,  # synthetic demo entered by staff
            heart_rate=108,
            sbp=132,
            dbp=84,
            resp_rate=26,
            temp_c=38.6,
            spo2=91,
        ),
        LabSeries(
            item_id="it-cbc",
            patient_id=PATIENT,
            encounter_id=ENCOUNTER,
            event_time=T0 + timedelta(minutes=40),
            available_at=T0 + timedelta(minutes=95),
            source=SYN,
            results=[
                LabResult(name="WBC", value=15.2, unit="10^3/uL", ref_low=4.0, ref_high=11.0, flag="high",
                          reported_at=T0 + timedelta(minutes=95)),
            ],
        ),
        CXRImage(
            item_id="it-cxr",
            patient_id=PATIENT,
            encounter_id=ENCOUNTER,
            event_time=T0 + timedelta(minutes=50),
            available_at=T0 + timedelta(minutes=70),
            source=SYN,
            file=FileRef(uri="s3://medx-dev/p-demo-001/cxr-1.png", content_type="image/png", sha256="0" * 64),
            format=ImageFormat.PNG,
            view="PA",
        ),
        MedicationList(
            item_id="it-new-orders",
            patient_id=PATIENT,
            encounter_id=ENCOUNTER,
            available_at=T0 + timedelta(minutes=130),
            source=Source(kind=SourceKind.STAFF_ENTRY),
            data_policy=DataPolicy.EXTERNAL_ALLOWED,  # synthetic demo entered by staff
            list_kind=MedicationListKind.NEW_ORDER,
            ordered_by="dr-demo",
            entries=[
                MedicationEntry(name="Amoxicillin/Clavulanate", dose_value=1, dose_unit="g", frequency="BID"),
                MedicationEntry(name="Amlodipine", dose_value=10, dose_unit="mg", frequency="OD"),
            ],
        ),
    ]


T1_TIME = T0 + timedelta(minutes=10)
T2_TIME = T0 + timedelta(minutes=100)
T3_TIME = T0 + timedelta(minutes=135)

OWN = ProviderRef(kind=ProviderKind.OWN_MODEL, name="base-model-dev", model_version="0")
RULES = ProviderRef(kind=ProviderKind.RULES, name="rules:redflag", model_version="0.1")


def snapshot_at(t: datetime) -> Snapshot:
    return build_snapshot(demo_items(), PATIENT, t, ENCOUNTER)


def demo_t1_graph() -> tuple[CaseGraph, Snapshot]:
    """Figure 3.2, T1: Reader Text + Reader Vitals -> Red-flag -> Reasoning -> nurse checkpoint."""
    snap = snapshot_at(T1_TIME)
    graph = CaseGraph(
        graph_id="g-demo-t1",
        patient_id=PATIENT,
        encounter_id=ENCOUNTER,
        version=1,
        assessment_time=T1_TIME,
        snapshot_hash=snap.content_hash(),
        created_at=T1_TIME,
        nodes=[
            GraphNode(node_id="read_text", kind=NodeKind.READER_TEXT, provider=OWN, input_item_ids=["it-intake"]),
            GraphNode(
                node_id="read_vitals",
                kind=NodeKind.READER_VITALS_LABS,
                provider=ProviderRef(kind=ProviderKind.RULES, name="rules:vitals"),
                input_item_ids=["it-vitals"],
            ),
            GraphNode(node_id="red_flag", kind=NodeKind.RED_FLAG, provider=RULES, input_item_ids=["it-vitals", "it-intake"]),
            GraphNode(node_id="reasoning", kind=NodeKind.REASONING, provider=OWN, task=ReasoningTask.DEPARTMENT),
            GraphNode(
                node_id="nurse_check",
                kind=NodeKind.HUMAN_CHECKPOINT,
                provider=ProviderRef(kind=ProviderKind.HUMAN, name="nurse"),
                reviewer_role=StaffRole.NURSE,
            ),
        ],
        edges=[
            Edge(source="read_text", target="red_flag", type="Findings"),
            Edge(source="read_vitals", target="red_flag", type="Findings"),
            Edge(source="read_text", target="reasoning", type="Findings"),
            Edge(source="read_vitals", target="reasoning", type="Findings"),
            Edge(source="red_flag", target="reasoning", type="Alerts"),
            Edge(source="red_flag", target="nurse_check", type="Alerts"),
            Edge(source="reasoning", target="nurse_check", type="DepartmentSuggestion"),
            Edge(source="reasoning", target="nurse_check", type="Abstention"),
            Edge(source="reasoning", target="nurse_check", type="CaseSummary"),
        ],
    )
    return graph, snap


# ---------------------------------------------------------------- T1 run and nurse decision


def demo_t1_outputs() -> dict[str, object]:
    """What the T1 graph produced (keyed by node_id). Cites point at each node's real inputs."""
    at = T1_TIME + timedelta(minutes=1)
    common = {"graph_id": "g-demo-t1", "produced_at": at, "data_policy": DataPolicy.EXTERNAL_ALLOWED}
    return {
        "read_text": Findings(
            output_id="o-t1-text", node_id="read_text", cites=["it-intake"], read_types=[TypeName.CLINICAL_TEXT],
            summary="Dyspnea 2 days with productive cough and fever. Penicillin allergy.",
            findings=[Finding(label="dyspnea", evidence=["it-intake"]), Finding(label="fever", evidence=["it-intake"])],
            allergies=["penicillin"], **common,
        ),
        "read_vitals": Findings(
            output_id="o-t1-vitals", node_id="read_vitals", cites=["it-vitals"], read_types=[TypeName.VITALS],
            summary="Tachycardic, tachypneic, febrile, SpO2 91%.",
            findings=[Finding(label="low SpO2", detail="91%", evidence=["it-vitals"])], **common,
        ),
        "red_flag": Alerts(
            output_id="o-t1-alerts", node_id="red_flag", cites=["it-vitals", "it-intake", "o-t1-text", "o-t1-vitals"],
            rule_set_version="0.1",
            alerts=[Alert(rule_id="vitals.spo2_lt_92", severity=AlertSeverity.WARNING, message="SpO2 91%",
                          evidence=["it-vitals"])],
            **common,
        ),
        "summary": CaseSummary(
            output_id="o-t1-summary", node_id="reasoning", cites=["o-t1-text", "o-t1-vitals", "o-t1-alerts"],
            summary="Adult with 2-day dyspnea, cough and fever; hypoxic and tachycardic.", **common,
        ),
        "department": DepartmentSuggestion(
            output_id="o-t1-dept", node_id="reasoning", cites=["o-t1-text", "o-t1-vitals", "o-t1-alerts"],
            department="internal_medicine", rationale="Likely lower respiratory infection; no trauma.",
            alternatives=["emergency"], **common,
        ),
    }


def demo_t1_confirmation() -> ConfirmedResult:
    """The nurse acknowledges the alert, confirms the summary and changes the department to emergency.

    Saved as a patient data item, so the T2 Reader: Text reads it (DESIGN.md C4).
    """
    out = demo_t1_outputs()
    dept = out["department"]
    edited = dept.model_copy(update={"output_id": "o-t1-dept-edit", "department": "emergency", "alternatives": ["internal_medicine"]})
    at = T0 + timedelta(minutes=15)
    return ConfirmedResult(
        item_id="it-t1-confirm",
        patient_id=PATIENT,
        encounter_id=ENCOUNTER,
        event_time=at,
        available_at=at,
        source=Source(kind=SourceKind.HUMAN_CHECKPOINT),
        data_policy=DataPolicy.EXTERNAL_ALLOWED,  # set by the Backend: most restrictive of the reviewed outputs
        graph_id="g-demo-t1",
        checkpoint_node_id="nurse_check",
        actor_id="nurse-demo",
        actor_role=StaffRole.NURSE,
        reviews=[
            OutputReview(output_id="o-t1-alerts", output_type=TypeName.ALERTS, decision=Decision.CONFIRM,
                         final_output=out["red_flag"]),
            OutputReview(output_id="o-t1-summary", output_type=TypeName.CASE_SUMMARY, decision=Decision.CONFIRM,
                         final_output=out["summary"]),
            OutputReview(output_id="o-t1-dept", output_type=TypeName.DEPARTMENT_SUGGESTION, decision=Decision.EDIT,
                         final_output=edited),
        ],
        comment="SpO2 91%: send to ER, not OPD.",
    )


def journey_items() -> list:
    """demo_items() plus the T1 nurse decision. Later snapshots are built from this."""
    return [*demo_items(), demo_t1_confirmation()]


def _human(role: StaffRole) -> ProviderRef:
    return ProviderRef(kind=ProviderKind.HUMAN, name=role.value)


def demo_t2_graph() -> tuple[CaseGraph, Snapshot]:
    """T2 (doctor): CBC and CXR are back. Own-model CXR Reader sends ImageTokens to own-model Reasoning."""
    snap = build_snapshot(journey_items(), PATIENT, T2_TIME, ENCOUNTER)
    graph = CaseGraph(
        graph_id="g-demo-t2",
        patient_id=PATIENT,
        encounter_id=ENCOUNTER,
        version=1,
        assessment_time=T2_TIME,
        snapshot_hash=snap.content_hash(),
        created_at=T2_TIME,
        nodes=[
            GraphNode(node_id="read_text", kind=NodeKind.READER_TEXT, provider=OWN,
                      input_item_ids=["it-intake", "it-t1-confirm"]),
            GraphNode(node_id="read_vitals_labs", kind=NodeKind.READER_VITALS_LABS,
                      provider=ProviderRef(kind=ProviderKind.RULES, name="rules:vitals"),
                      input_item_ids=["it-vitals", "it-cbc"]),
            GraphNode(node_id="read_cxr", kind=NodeKind.READER_CXR, provider=OWN, input_item_ids=["it-cxr"]),
            GraphNode(node_id="red_flag", kind=NodeKind.RED_FLAG, provider=RULES, input_item_ids=["it-vitals", "it-intake"]),
            GraphNode(node_id="reasoning", kind=NodeKind.REASONING, provider=OWN, task=ReasoningTask.CARE),
            GraphNode(node_id="doctor_check", kind=NodeKind.HUMAN_CHECKPOINT, provider=_human(StaffRole.DOCTOR),
                      reviewer_role=StaffRole.DOCTOR),
        ],
        edges=[
            Edge(source="read_text", target="red_flag", type="Findings"),
            Edge(source="read_vitals_labs", target="red_flag", type="Findings"),
            Edge(source="read_text", target="reasoning", type="Findings"),
            Edge(source="read_vitals_labs", target="reasoning", type="Findings"),
            Edge(source="read_cxr", target="reasoning", type="ImageTokens"),
            Edge(source="red_flag", target="reasoning", type="Alerts"),
            Edge(source="red_flag", target="doctor_check", type="Alerts"),
            Edge(source="reasoning", target="doctor_check", type="CaseSummary"),
            Edge(source="reasoning", target="doctor_check", type="CareSuggestion"),
            Edge(source="reasoning", target="doctor_check", type="Abstention"),
        ],
    )
    return graph, snap


def demo_t3_graph() -> tuple[CaseGraph, Snapshot]:
    """T3 (pharmacist): new orders arrived. No Reasoning node (DESIGN.md C11).

    Expected issues: Amoxicillin/Clavulanate vs penicillin allergy; Amlodipine 5 mg -> 10 mg.
    """
    snap = build_snapshot(journey_items(), PATIENT, T3_TIME, ENCOUNTER)
    graph = CaseGraph(
        graph_id="g-demo-t3",
        patient_id=PATIENT,
        encounter_id=ENCOUNTER,
        version=1,
        assessment_time=T3_TIME,
        snapshot_hash=snap.content_hash(),
        created_at=T3_TIME,
        nodes=[
            GraphNode(node_id="read_text", kind=NodeKind.READER_TEXT, provider=OWN, input_item_ids=["it-intake"]),
            GraphNode(node_id="red_flag", kind=NodeKind.RED_FLAG, provider=RULES, input_item_ids=["it-vitals", "it-intake"]),
            GraphNode(node_id="pharma", kind=NodeKind.PHARMA_AGENT,
                      provider=ProviderRef(kind=ProviderKind.RULES, name="rules:pharma", model_version="0.1"),
                      input_item_ids=["it-new-orders", "it-home-meds"]),
            GraphNode(node_id="pharmacist_check", kind=NodeKind.HUMAN_CHECKPOINT,
                      provider=_human(StaffRole.PHARMACIST), reviewer_role=StaffRole.PHARMACIST),
        ],
        edges=[
            Edge(source="read_text", target="red_flag", type="Findings"),
            Edge(source="read_text", target="pharma", type="Findings"),
            Edge(source="pharma", target="pharmacist_check", type="MedicationIssues"),
            Edge(source="red_flag", target="pharmacist_check", type="Alerts"),
        ],
    )
    return graph, snap
