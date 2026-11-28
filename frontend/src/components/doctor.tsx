"use client";

import { ArrowUpRight, ClipboardCheck, FileHeart, HeartPulse, History, Pill, RotateCcw, Stethoscope } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useId, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";

import { useEncounter } from "@/components/case-context";
import { BlockedLabel, LabFlagLabel, labFlagTone } from "@/components/common";
import { DiagnosisPanel } from "@/components/diagnosis";
import { ClinicalEntry } from "@/components/doctor/clinical-entry";
import { MedicationLines, PrescriptionForm, RevisionComparison } from "@/components/doctor/prescriptions";
import { MedicationEvidenceEditor, VitalSignsCards } from "@/components/nurse/forms";
import { ReviewForm } from "@/components/review-form";
import { useStaffName } from "@/components/staff-names";
import { api, ApiError, errorMessage, key, type Schema, type Translate } from "@/lib/api";
import { citedSources } from "@/lib/graph-labels";
import { departmentLabel } from "@/lib/department";
import { allergyEvidence, allergyEvidenceLabel, homeMedicationUseLabel, isActiveClinicalVisit, latestVisitMedicationEvidence } from "@/lib/medication-evidence";

import styles from "@/components/doctor/doctor.module.css";

type Batch = Schema<"MedicationList">;
type Action = Schema<"EncounterActionView">;
type Receipt = { item: Schema<"ItemCreated">; replaces?: string };

function timeLabel(value: string, t: Translate) {
  return new Intl.DateTimeFormat(t("en-GB", "th-TH"), { dateStyle: "medium", timeStyle: "short" }).format(new Date(value));
}

function CaseLink({ href, children }: { href: string; children: ReactNode }) {
  return <Link href={href} className={`btn btn-secondary ${styles.caseLink}`}>{children}<ArrowUpRight size={15} aria-hidden /></Link>;
}

export function VisitVitals() {
  const headingId = useId();
  const { timeline, workflow, t } = useEncounter();
  const items = timeline.filter((item) => item.encounter_id === workflow.encounter.encounter_id);
  const vitals = items.findLast((item) => item.data_type === "Vitals");
  return <section className={`panel stack ${styles.vitals}`} aria-labelledby={headingId}>
    <div className={styles.clinicalHeading}>
      <h2 id={headingId}><HeartPulse size={18} aria-hidden />{t("Vital signs", "สัญญาณชีพ")}</h2>
    </div>
    <VitalSignsCards vitals={vitals} />
  </section>;
}

export function MedicationContext() {
  const { workflow, timeline, t } = useEncounter();
  const encounterId = workflow.encounter.encounter_id;
  const { latest, carried } = allergyEvidence(timeline);
  const allergies = [...latest, ...carried];
  const homeMedications = latestVisitMedicationEvidence(timeline, encounterId, "HomeMedicationReview");
  const medicationsLabel = homeMedications?.entries.length
    ? homeMedications.entries.map(({ medication, current_use }) => `${medication.name} (${homeMedicationUseLabel(t, current_use)})`).join(", ")
    : homeMedications ? t("None reported", "ไม่พบรายการยาที่ผู้ป่วยแจ้ง") : t("Not recorded", "ยังไม่ได้บันทึก");

  return <dl className={styles.medicationContext} aria-label={t("Medication context", "ข้อมูลเกี่ยวกับยา")}>
    <div>
      <dt>{t("Medication allergies", "ประวัติแพ้ยา")}</dt>
      <dd className={styles.allergySummary}>
        {allergies.length ? allergies.map((assessment) => <span key={assessment.item_id}
          className={assessment.status === "present" ? "badge badge-danger" : ""}>
          {allergyEvidenceLabel(assessment, encounterId, t)}
        </span>) : t("Not recorded", "ยังไม่ได้บันทึก")}
      </dd>
    </div>
    <div>
      <dt>{t("Home medications reviewed", "ยาที่ใช้ก่อนมารับบริการ")}</dt>
      <dd>{medicationsLabel}</dd>
    </div>
  </dl>;
}

function PatientSummary() {
  const { workflow, timeline, t } = useEncounter();
  const staffName = useStaffName();
  const encounterId = workflow.encounter.encounter_id;
  const casePath = `/encounters/${encodeURIComponent(encounterId)}`;
  const items = timeline.filter((item) => item.encounter_id === encounterId);
  const currentHandoffId = workflow.current_handoff_action_id;
  const currentHandoff = workflow.actions.find((action) => action.kind === "nurse_handoff" && action.action_id === currentHandoffId);
  const handoff = currentHandoff ?? workflow.actions.findLast((action) => action.kind === "nurse_handoff");
  const earlierHandoff = handoff && (currentHandoffId === undefined
    ? workflow.reviews?.some((review) => review.stage === "t1" && review.graph_id !== handoff.graph_id)
    : handoff.action_id !== currentHandoffId);
  const evidence = items.filter((item) => item.data_type === "ClinicalText" || item.data_type === "LabSeries" || item.data_type === "CXRImage");
  const statements = items.filter((item): item is Schema<"ClinicalText"> => item.data_type === "ClinicalText" && (item.kind === "chief_complaint" || item.kind === "intake_conversation"));
  const latestStatement = statements.at(-1);
  const confirmedHandoff = items.find((item) => item.data_type === "ConfirmedResult" && item.item_id === handoff?.confirmation_item_id);
  const referral = confirmedHandoff?.data_type === "ConfirmedResult" ? confirmedHandoff.reviews.flatMap((item) => {
    const output = item.final_output;
    return output?.output_type === "DepartmentSuggestion" ? [output] : [];
  })[0] : null;
  const department = handoff?.department ?? referral?.department;
  const rationale = handoff?.reason ?? referral?.rationale;

  return (
    <div className={styles.column}>
      <section className="panel stack" aria-labelledby="doctor-patient-summary">
        <div className={styles.clinicalHeading}><h2 id="doctor-patient-summary"><FileHeart size={18} aria-hidden />{t("Patient summary", "สรุปข้อมูลผู้ป่วย")}</h2></div>
        {handoff ? (
          <div className={styles.handoff}>
            <div><span className="badge">{earlierHandoff ? t("Previous nurse handoff", "การส่งต่อโดยพยาบาลก่อนหน้า")
              : t("Nurse handoff recorded", "พยาบาลส่งต่อแล้ว")}</span><p className="muted">{staffName(handoff.actor_id)} · {timeLabel(handoff.created_at, t)}</p></div>
            {(department || rationale) && <div>{department && <strong>{departmentLabel(department, t)}</strong>}{rationale && <p>{rationale}</p>}</div>}
            {handoff.handoff_source === "manual" && <p className="muted">{t("Department selected by the nurse", "แผนกที่พยาบาลเลือก")}</p>}
          </div>
        ) : <p className="muted">{t("The nurse must record a handoff before prescribing or closing the visit.", "พยาบาลต้องบันทึกการส่งต่อก่อนสั่งยาหรือปิดการตรวจ")}</p>}
        {latestStatement && <dl className={styles.patientFacts}>
          <div>
            <dt>{t("Chief complaint", "อาการสำคัญ")}</dt>
            <dd className={styles.evidenceExcerpt} lang={latestStatement.language}>{latestStatement.extracted?.chief_complaint || latestStatement.text}</dd>
          </div>
        </dl>}
        {statements.length > 0 && (
          <details className={styles.details}>
            <summary>{t("Original patient statement", "คำบอกเล่าของผู้ป่วย")}</summary>
            <div className="stack">
              {statements.map((item) => (
                <div key={item.item_id}><p className="muted">{timeLabel(item.available_at, t)} · {item.language}</p><p className={styles.originalText} lang={item.language}>{item.text}</p></div>
              ))}
            </div>
          </details>
        )}
        <div className={styles.sourceLinks}>
          <CaseLink href={`${casePath}?view=evidence`}>{t("Clinical evidence", "ข้อมูลทางคลินิก")}</CaseLink>
          <CaseLink href={`${casePath}?view=history`}>{t("Visit history", "ประวัติการตรวจ")}</CaseLink>
        </div>
      </section>
      {!!evidence.length && <section className="panel stack" aria-labelledby="doctor-recorded-evidence">
        <div className="panel-header"><h3 id="doctor-recorded-evidence">{t("Recent clinical evidence", "ข้อมูลทางคลินิกล่าสุด")}</h3><FileHeart size={19} aria-hidden /></div>
        <ul className={styles.medicationLines}>
          {evidence.slice(-5).reverse().map((item) => (
            <li key={item.item_id}>
              <strong>{item.data_type === "LabSeries" ? item.results.map((result) => result.name).join(", ")
                : item.data_type === "CXRImage" ? t("Chest X-ray", "เอกซเรย์ทรวงอก") : t("Clinical text", "ข้อความทางคลินิก")}</strong>
              <span className="muted">{timeLabel(item.available_at, t)}</span>
              {item.data_type === "ClinicalText" && <span className={styles.evidenceExcerpt} lang={item.language}>{item.text}</span>}
              {item.data_type === "LabSeries" && <div className="inline">{item.results.map((result, index) => (
                <span key={`${result.name}-${index}`} className="inline">
                  {item.results.length > 1 && <span>{result.name}</span>}
                  <span>{[result.value ?? result.value_text, result.unit].filter((part) => part != null && part !== "").join(" ")}</span>
                  {result.flag && <span className={`badge ${labFlagTone(result.flag)}`}>{LabFlagLabel(result.flag, t)}</span>}
                </span>
              ))}</div>}
              {item.data_type === "CXRImage" && <span className="muted">{[item.view, item.format.toUpperCase()].filter(Boolean).join(" · ")}</span>}
            </li>
          ))}
        </ul>
      </section>}
    </div>
  );
}

function Consultation() {
  const { workflow, timeline, checkpoints, decide, runCommand, t } = useEncounter();
  const staffName = useStaffName();
  const encounterId = workflow.encounter.encounter_id;
  const casePath = `/encounters/${encodeURIComponent(encounterId)}`;
  const latestT2 = workflow.reviews?.find((review) => review.stage === "t2");
  const t2Work = workflow.work_items.find((work) => work.kind === "t2_review" && ["open", "blocked"].includes(work.status));
  const checkpoint = t2Work?.status === "open" && checkpoints.find((review) => review.reviewer_role === "doctor"
    && review.graph_id === t2Work.graph_id && review.node_id === t2Work.checkpoint_node_id);
  const priorGraph = latestT2?.last_usable_graph_id !== latestT2?.graph_id ? latestT2?.last_usable_graph_id : null;
  const noMedication = workflow.actions.find((action) => action.kind === "completed_no_medication");
  const terminal = !!noMedication || workflow.actions.some((action) => action.kind === "pharmacy_review_recorded");
  const closeOption = workflow.available_commands?.find((command) => command.kind === "complete_no_medication");
  const canRetry = !!t2Work && workflow.available_commands?.some((command) => command.kind === "retry_stage" && command.work_item_id === t2Work.work_item_id);
  const items = timeline.filter((item) => item.encounter_id === encounterId);
  const signed = items.find((item) => item.data_type === "ConfirmedResult" && item.graph_id === latestT2?.graph_id
    && item.checkpoint_node_id === latestT2?.checkpoint_node_id);
  const [closeTarget, setCloseTarget] = useState<Schema<"WorkflowCommandOption"> | null>(null);
  const [closeRejected, setCloseRejected] = useState(false);
  const [closeNote, setCloseNote] = useState("");
  const [busy, setBusy] = useState<"close" | "retry" | null>(null);
  const [error, setError] = useState("");
  const [savedClose, setSavedClose] = useState<Action | null>(null);
  const lock = useRef(false);
  const closeReceipt = noMedication ?? savedClose;
  const closeIsCurrent = closeTarget !== null && !closeRejected && closeOption?.work_item_id === closeTarget.work_item_id
    && closeOption.expected_revision === closeTarget.expected_revision;

  async function command(kind: "complete_no_medication" | "retry_stage") {
    if (lock.current || (kind === "complete_no_medication" && (!closeTarget || !closeIsCurrent))) return;
    lock.current = true;
    setError("");
    setBusy(kind === "retry_stage" ? "retry" : "close");
    try {
      const receipt = await runCommand(kind, kind === "complete_no_medication" && closeTarget ? {
        work_item_id: closeTarget.work_item_id, expected_revision: closeTarget.expected_revision, note: closeNote.trim() || null,
      } : { work_item_id: t2Work?.work_item_id });
      if (kind === "complete_no_medication") {
        setSavedClose(receipt);
        setCloseTarget(null);
      }
    } catch (problem) {
      if (kind === "complete_no_medication" && problem instanceof ApiError && problem.status === 409) setCloseRejected(true);
      else setError(errorMessage(problem, t));
    } finally {
      lock.current = false;
      setBusy(null);
    }
  }

  function close(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (closeIsCurrent) void command("complete_no_medication");
  }

  return (
    <div className="stack">
      {(!terminal || t2Work) && <nav className={styles.sectionNav} aria-label={t("Consultation sections", "ส่วนต่าง ๆ ของการตรวจรักษา")}>
        {t2Work && <a href="#doctor-care-review">{t("Care review", "ทบทวนการดูแลรักษา")}</a>}
        <a href="#doctor-diagnosis">{t("Diagnosis", "การวินิจฉัย")}</a>
        {!terminal && <a href="#doctor-clinical-entry">{t("Record clinical evidence", "บันทึกข้อมูลทางคลินิก")}</a>}
        {closeOption && <a href="#doctor-close">{t("Visit completion", "สรุปการตรวจรักษา")}</a>}
      </nav>}
      <section className="panel stack" aria-labelledby="doctor-care-review">
        <div className="panel-header"><h3 id="doctor-care-review">{t("Care review", "ทบทวนการดูแลรักษา")}</h3><ClipboardCheck size={19} aria-hidden /></div>
        {checkpoint ? (
          <ReviewForm key={checkpoint.checkpoint_id} checkpoint={checkpoint} submitLabel={t("Record care review", "บันทึกการทบทวน")}
            onSubmit={async (body) => { await decide(checkpoint, body); }} />
        ) : signed?.data_type === "ConfirmedResult" ? (
          <div className="stack">
            <p className={styles.success} role="status">{t("Care review recorded", "บันทึกการทบทวนแล้ว")} · {timeLabel(signed.available_at, t)}</p>
            {signed.reviews.flatMap((review) => {
              const output = review.final_output;
              return output?.output_type === "CareSuggestion" ? [
                <div key={output.output_id} className={styles.careSummary}>
                  <p>{output.rationale}</p>
                  {!!output.initial_care?.length && <ul>{output.initial_care.map((value, index) => <li key={index}>{value}</li>)}</ul>}
                  {!!output.missing_data?.length && <p className="muted">{t("Missing evidence", "ข้อมูลที่ยังขาด")} · {output.missing_data.join(", ")}</p>}
                  {!!output.cites?.length && <CareSources graphId={signed.graph_id} cites={output.cites} t={t}/>}
                </div>,
              ] : [];
            })}
            <div className="inline"><CaseLink href={`${casePath}/graph/${encodeURIComponent(signed.graph_id)}`}>{t("Review evidence in the case graph", "ดูข้อมูลในการทบทวนจากกราฟเคส")}</CaseLink></div>
          </div>
        ) : latestT2?.failure_code ? (
          <p className="notice" role="status">{t("Care review could not be prepared.", "ไม่สามารถจัดเตรียมการทบทวนได้")} <span className="muted">{BlockedLabel(latestT2.failure_code, t)}</span></p>
        ) : latestT2 ? (
          <p className="muted" role="status">{t("Care review is processing.", "กำลังประมวลผลเพื่อทบทวนการรักษา")}</p>
        ) : (
          <p className="muted">{t("No tests have been recorded. Add a result or chest X-ray to start a care review if needed.", "ยังไม่มีผลตรวจ เพิ่มผลตรวจหรือภาพเอกซเรย์เพื่อเริ่มทบทวนการรักษาเมื่อจำเป็น")}</p>
        )}
        {(canRetry || priorGraph) && <div className="inline">
          {canRetry && <button type="button" className="btn btn-secondary" disabled={!!busy} onClick={() => void command("retry_stage")}>
            <RotateCcw size={16} aria-hidden />{busy === "retry" ? t("Retrying…", "กำลังลองใหม่…") : t("Retry care review", "ลองทบทวนการรักษาใหม่")}
          </button>}
          {priorGraph && <CaseLink href={`${casePath}/graph/${encodeURIComponent(priorGraph)}`}>{t("View earlier review", "ดูการทบทวนก่อนหน้า")}</CaseLink>}
        </div>}
      </section>

      <DiagnosisPanel editable={isActiveClinicalVisit(workflow)} />

      {!terminal && !closeReceipt && <ClinicalEntry />}

      {(closeOption || closeReceipt || closeTarget) && <section className="panel stack" aria-labelledby="doctor-close">
        <div className="panel-header"><h3 id="doctor-close">{t("Visit completion", "สรุปการตรวจรักษา")}</h3></div>
        {closeReceipt ? <div className={styles.success} role="status">
          <strong>{t("Visit completed without medication", "ปิดการตรวจโดยไม่สั่งยาแล้ว")}</strong>
          <p>{staffName(closeReceipt.actor_id)} · {timeLabel(closeReceipt.created_at, t)}</p>
          {closeReceipt.reason && <p>{closeReceipt.reason}</p>}
        </div> : closeTarget ? (
          <form className={styles.confirmation} onSubmit={close}>
            <h4>{t("Confirm completion without medication", "ยืนยันการปิดการตรวจโดยไม่สั่งยา")}</h4>
            <p>{t("This records the visit outcome in the patient’s history.", "ระบบจะบันทึกผลการตรวจในประวัติของผู้ป่วย")}</p>
            {!closeIsCurrent && <p className="notice notice-error" role="alert">{t("The visit changed. Review the latest case, then reopen completion.", "ข้อมูลการตรวจเปลี่ยนแปลง ตรวจสอบเคสล่าสุดแล้วเปิดแบบปิดการตรวจใหม่")}</p>}
            <label className="field"><span>{t("Closing note (optional)", "หมายเหตุปิดการตรวจ (ไม่บังคับ)")}</span><textarea value={closeNote} disabled={!!busy} maxLength={4000} rows={3} onChange={(event) => setCloseNote(event.target.value)} /></label>
            <div className="inline">
              <button type="button" className="btn btn-secondary" disabled={!!busy} onClick={() => { setCloseTarget(null); setError(""); }}>{t("Cancel", "ยกเลิก")}</button>
              <button type="submit" className="btn btn-primary" disabled={!closeIsCurrent || !!busy}>{busy === "close" ? t("Completing…", "กำลังปิดการตรวจ…") : t("Confirm completion", "ยืนยันปิดการตรวจ")}</button>
            </div>
          </form>
        ) : closeOption && <button type="button" className={`btn btn-secondary ${styles.start}`} onClick={() => {
          setCloseRejected(false);
          setCloseTarget(closeOption);
        }}>{t("Complete without medication", "ปิดการตรวจโดยไม่สั่งยา")}</button>}
      </section>}
      {error && <p className="notice" role="alert">{error}</p>}
    </div>
  );
}

function Prescriptions({ onBeginDraft }: { onBeginDraft: () => void }) {
  const { workflow, timeline, user, t } = useEncounter();
  const staffName = useStaffName();
  const encounterId = workflow.encounter.encounter_id;
  const casePath = `/encounters/${encodeURIComponent(encounterId)}`;
  const [draft, setDraft] = useState<string | null>(null);
  const [receipt, setReceipt] = useState<Receipt | null>(null);
  function beginDraft(id: string) {
    onBeginDraft();
    setDraft(id);
  }
  const activeOrders = new Set(workflow.active_order_ids ?? []);
  const orders = timeline.filter((item): item is Batch => item.encounter_id === encounterId && item.data_type === "MedicationList" && item.list_kind === "new_order");
  const activeBatches = orders.filter((batch) => activeOrders.has(batch.item_id));
  const byId = new Map(orders.map((batch) => [batch.item_id, batch]));
  const replacements = workflow.actions.filter((action) => action.kind === "order_revised");
  const releasedHolds = new Set(replacements.map((action) => action.related_action_id));
  const holds = workflow.actions.filter((action) => action.kind === "hold_prescription" && !releasedHolds.has(action.action_id));
  const canRevise = (itemId: string | null | undefined) => workflow.work_items.some((task) => task.kind === "order_revision"
    && task.order_item_id === itemId && task.status === "open" && task.assignee_id === user.user_id);
  const latestT1 = workflow.reviews?.find((review) => review.stage === "t1");
  const currentHandoff = workflow.current_handoff_action_id !== undefined ? !!workflow.current_handoff_action_id
    : !!latestT1 && workflow.actions.some((action) => action.kind === "nurse_handoff" && action.graph_id === latestT1.graph_id);
  const requiredReview = workflow.work_items.some((task) => (task.kind === "t1_review" || task.kind === "t2_review") && (task.status === "open" || task.status === "blocked"));
  const disposition = workflow.actions.some((action) => action.kind === "completed_no_medication" || action.kind === "pharmacy_review_recorded");
  const canPrescribe = user.role === "doctor" && currentHandoff && !requiredReview && !disposition;
  const latestT3 = workflow.reviews?.find((review) => review.stage === "t3");
  const currentPharmacyReceipt = latestT3 ? workflow.actions.find((action) => action.kind === "pharmacy_review_recorded" && action.graph_id === latestT3.graph_id) : undefined;
  const activeT3Review = workflow.work_items.find((task) => task.kind === "pharmacy_review" && (task.status === "open" || task.status === "blocked"));
  const replacedReceipt = receipt && replacements.some((action) => action.order_item_id === receipt.item.item_id);

  function saveReceipt(item: Schema<"ItemCreated">, replaces?: string) {
    setReceipt({ item, replaces });
    setDraft(null);
  }

  return (
    <div className="stack">
      {receipt && <section className="panel stack" aria-label={t("Saved prescription receipt", "ใบยืนยันการบันทึกใบสั่งยา")}>
        <div className={styles.success} role="status">
          <strong>{receipt.replaces ? t("Replacement batch saved", "บันทึกรายการยาทดแทนแล้ว") : t("Prescription saved", "บันทึกใบสั่งยาแล้ว")}</strong>
          {receipt.replaces && byId.get(receipt.replaces) && <p>{t("Replaces the batch from", "ทดแทนรายการยาเมื่อ")} {timeLabel(byId.get(receipt.replaces)!.available_at, t)}</p>}
          <p>{replacedReceipt ? t("A later batch replaces this prescription.", "รายการยาชุดถัดไปทดแทนใบสั่งยานี้แล้ว")
            : holds.some((hold) => hold.order_item_id === receipt.item.item_id) ? t("Pharmacy placed this batch on hold.", "เภสัชกรพักรายการยาชุดนี้")
              : currentPharmacyReceipt?.reviewed_order_ids?.includes(receipt.item.item_id) ? t("Pharmacy review is recorded.", "บันทึกการตรวจสอบโดยเภสัชกรแล้ว")
                : latestT3?.failure_code ? t("The current screening attempt failed. The prescription remains saved.", "การคัดกรองครั้งล่าสุดไม่สำเร็จ ใบสั่งยายังคงบันทึกไว้")
                  : activeT3Review?.blocked_reason === "active_hold" ? t("Pharmacy review is on hold.", "เภสัชกรพักการตรวจสอบ")
                    : activeT3Review?.status === "open" ? t("Awaiting pharmacy review.", "รอเภสัชกรตรวจสอบ")
                      : t("Screening is in progress.", "กำลังคัดกรองยา")}</p>
        </div>
        <div className="inline"><CaseLink href={`${casePath}?view=history`}>{t("View saved activity", "ดูประวัติที่บันทึก")}</CaseLink></div>
      </section>}

      {holds.map((hold) => {
        const batch = hold.order_item_id && byId.get(hold.order_item_id);
        const isDraft = draft === hold.order_item_id && !!batch;
        return (
          <section key={hold.action_id} className="panel stack" aria-label={t("Prescription returned by pharmacy", "เภสัชกรส่งใบสั่งยากลับ") }>
            <div className="panel-header">
              <h3>{isDraft ? t("Revise returned prescription", "แก้ไขใบสั่งยาที่ส่งกลับ") : t("Prescription on hold", "ใบสั่งยาถูกพัก")}</h3>
              <span className="badge">{t("Pharmacy hold", "เภสัชกรพักรายการ")}</span>
            </div>
            <div className={styles.hold}>
              <strong>{hold.reason || t("No reason recorded", "ไม่ได้บันทึกเหตุผล")}</strong>
              <p className="muted">{t("Returned by", "ส่งกลับโดย")} {staffName(hold.actor_id)} · {timeLabel(hold.created_at, t)}</p>
            </div>
            {batch && <p className="muted">{t("Affected batch", "รายการยาที่ได้รับผล")} · {timeLabel(batch.available_at, t)}</p>}
            {batch && !isDraft && <MedicationLines entries={batch.entries ?? []} />}
            {batch && !isDraft && canRevise(hold.order_item_id) && (
              <button type="button" className={`btn btn-primary ${styles.start}`} disabled={draft !== null} onClick={() => beginDraft(batch.item_id)}>{t("Revise prescription", "แก้ไขใบสั่งยา")}</button>
            )}
            {batch && isDraft && <PrescriptionForm key={batch.item_id} original={batch} disabled={!canRevise(hold.order_item_id)} onSaved={saveReceipt} onCancel={() => setDraft(null)} />}
          </section>
        );
      })}

      {(draft !== "new" || orders.length > 0) && <section className="panel stack" aria-labelledby="doctor-orders">
        <div className="panel-header"><h3 id="doctor-orders">{t("Prescription batches", "รายการใบสั่งยา")}</h3><Pill size={19} aria-hidden /></div>
        {orders.length === 0 && <p className="muted">{t("No prescription batches have been saved for this visit.", "ยังไม่มีรายการใบสั่งยาที่บันทึกสำหรับการตรวจนี้")}</p>}
        {activeBatches.map((batch) => (
          <details key={batch.item_id} className={styles.details} open={activeBatches.length === 1}>
            <summary>{t("Active batch", "รายการยาที่ใช้งาน")} · {timeLabel(batch.available_at, t)}</summary>
            <p className="muted" title={batch.item_id}>{t("Prescriber", "ผู้สั่งยา")} · {staffName(batch.ordered_by, t("Prescriber not recorded", "ไม่ได้ระบุผู้สั่งยา"))}</p>
            <MedicationLines entries={batch.entries ?? []} />
          </details>
        ))}
        {currentPharmacyReceipt && (
          <div className={styles.success}><strong>{t("Pharmacy review recorded", "บันทึกการตรวจสอบโดยเภสัชกรแล้ว")}</strong>
            <p>{staffName(currentPharmacyReceipt.actor_id)} · {timeLabel(currentPharmacyReceipt.created_at, t)}</p>
          </div>
        )}
        {!currentPharmacyReceipt && !!activeOrders.size && latestT3 && <p className="muted" role="status">
          {latestT3.failure_code ? t("Screening failed", "การคัดกรองไม่สำเร็จ")
            : activeT3Review?.blocked_reason === "active_hold" ? t("Pharmacy review is on hold", "เภสัชกรพักการตรวจสอบ")
              : activeT3Review?.status === "open" ? t("Awaiting pharmacy review", "รอเภสัชกรตรวจสอบ")
                : t("Screening in progress", "กำลังคัดกรองยา")}
        </p>}
        <div className="inline"><CaseLink href={`${casePath}?view=history`}>{t("Order and review history", "ประวัติใบสั่งยาและการตรวจสอบ")}</CaseLink></div>
        {canPrescribe && draft === null && <button type="button" className={`btn btn-primary ${styles.start}`} onClick={() => beginDraft("new")}>{t("New prescription", "สร้างใบสั่งยา")}</button>}
        {!canPrescribe && !disposition && !currentHandoff && <p className="muted">{t("A current nurse handoff is required before prescribing.", "ต้องมีการส่งต่อจากพยาบาลล่าสุดก่อนสั่งยา")}</p>}
        {!canPrescribe && !disposition && currentHandoff && requiredReview && <p className="muted">{t("Complete the pending clinical review before starting a new prescription.", "ทบทวนข้อมูลทางคลินิกที่ค้างอยู่ก่อนเริ่มใบสั่งยาใหม่")}</p>}
      </section>}

      {draft === "new" && (
        <section className="panel stack" aria-labelledby="doctor-order-draft">
          <div className="panel-header"><h3 id="doctor-order-draft">{t("New prescription", "ใบสั่งยาใหม่")}</h3><Pill size={19} aria-hidden /></div>
          <PrescriptionForm disabled={!canPrescribe} onSaved={saveReceipt} onCancel={() => setDraft(null)} />
        </section>
      )}

      {replacements.length > 0 && (
        <section className="panel stack" aria-labelledby="doctor-revision-history">
          <div className="panel-header"><h3 id="doctor-revision-history">{t("Revision history", "ประวัติการแก้ไขใบสั่งยา")}</h3><History size={18} aria-hidden /></div>
          {[...replacements].reverse().map((action) => {
            const earlier = action.order_item_id && byId.get(action.order_item_id);
            const replacement = action.replacement_item_id && byId.get(action.replacement_item_id);
            return <details key={action.action_id} className={styles.details}>
              <summary>{t("Replacement recorded", "บันทึกรายการทดแทน")} · {timeLabel(action.created_at, t)}</summary>
              <p className="muted">{staffName(action.actor_id)}{earlier && replacement && <> · {timeLabel(earlier.available_at, t)} → {timeLabel(replacement.available_at, t)}</>}</p>
              {earlier && replacement && <RevisionComparison before={earlier.entries ?? []} after={replacement.entries ?? []} t={t} />}
            </details>;
          })}
        </section>
      )}
    </div>
  );
}

export function DoctorPanel() {
  const { workflow } = useEncounter();
  return <DoctorWorkspace key={workflow.encounter.encounter_id} />;
}

function DoctorWorkspace() {
  const { workflow, user, t } = useEncounter();
  const [selected, setSelected] = useState<"consultation" | "prescriptions">();
  const revisionWaiting = workflow.work_items.some((task) => task.kind === "order_revision"
    && task.assignee_id === user.user_id && task.status === "open");
  const active = selected ?? (revisionWaiting ? "prescriptions" : "consultation");
  const sections = [
    { id: "consultation" as const, label: t("Consultation", "การตรวจรักษา"), icon: Stethoscope },
    { id: "prescriptions" as const, label: t("Prescriptions", "ใบสั่งยา"), icon: Pill },
  ];

  return (
    <div className={styles.doctor}>
      <MedicationContext />
      {isActiveClinicalVisit(workflow) && <MedicationEvidenceEditor />}
      <VisitVitals />
      <div className={styles.workGrid}>
        <PatientSummary />
        <div className={`panel ${styles.treatment}`}>
          <div className={styles.tabs} role="group" aria-label={t("Doctor workspace", "พื้นที่ทำงานแพทย์")}>
            {sections.map(({ id, label, icon: Icon }) => (
              <button key={id} type="button" className={`${styles.tab} ${active === id ? styles.activeTab : ""}`}
                aria-pressed={active === id} onClick={() => setSelected(id)}><Icon size={16} aria-hidden />{label}</button>
            ))}
          </div>
          <div className={styles.treatmentContent} hidden={active !== "consultation"}><Consultation /></div>
          <div className={styles.treatmentContent} hidden={active !== "prescriptions"}><Prescriptions onBeginDraft={() => setSelected("prescriptions")} /></div>
        </div>
      </div>
    </div>
  );
}

/** The data a care suggestion used, named by the graph node that produced it rather than by output id. */
function CareSources({ graphId, cites, t }: { graphId: string; cites: readonly string[]; t: Translate }) {
  const graph = useQuery({ queryKey: ["graph", graphId], queryFn: () => api.get<Schema<"GraphDetail">>(`/graphs/${key(graphId)}`) });
  const names = graph.data ? citedSources(cites, graph.data, t) : [];
  if (!names.length) return null;
  return <p className="muted">{t("Based on", "อ้างอิงจาก")} · {names.join(", ")}</p>;
}
