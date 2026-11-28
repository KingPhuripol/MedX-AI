"use client";

import { ClipboardCheck, Hospital, RefreshCw } from "lucide-react";
import { useState } from "react";
import { useEncounter } from "@/components/case-context";
import { ReviewForm } from "@/components/review-form";
import { errorMessage } from "@/lib/api";
import { departmentLabel } from "@/lib/department";
import { AllergiesForm, ComplaintForm, HomeMedsForm, VitalsForm } from "./nurse/forms";
import styles from "./nurse/nurse.module.css";
import { VoiceIntake } from "./nurse/voice-intake";

function ReferralReview() {
  const { workflow, timeline, checkpoints, t, decide, runCommand } = useEncounter();
  const [retrying, setRetrying] = useState(false);
  const [message, setMessage] = useState<{ error: boolean; text: string }>();
  const actions = workflow.actions ?? [];
  const handoff = actions.findLast((action) => action.kind === "nurse_handoff");
  const priorDecision = timeline.find((item) => item.item_id === handoff?.confirmation_item_id);
  const confirmation = priorDecision?.data_type === "ConfirmedResult" ? priorDecision : undefined;
  const department = confirmation?.reviews.find((review) => review.final_output?.output_type === "DepartmentSuggestion")?.final_output;
  const task = workflow.work_items.find((item) => item.kind === "t1_review" && (item.status === "open" || item.status === "blocked"));
  const checkpoint = task?.status === "open" && task.graph_id && task.checkpoint_node_id
    ? checkpoints.find((entry) => entry.graph_id === task.graph_id && entry.node_id === task.checkpoint_node_id &&
        entry.reviewer_role === "nurse" && entry.status === "waiting") : undefined;
  const suggestion = checkpoint?.outputs.find((output) => output.output_type === "DepartmentSuggestion");
  const isPriorHandoff = handoff && workflow.reviews?.some((review) => review.stage === "t1" && review.graph_id !== handoff.graph_id);
  const retry = workflow.available_commands?.find((command) => command.kind === "retry_stage" && command.work_item_id === task?.work_item_id);

  async function submitRetry() {
    setMessage(undefined);
    setRetrying(true);
    try {
      await runCommand("retry_stage", { work_item_id: retry?.work_item_id });
      setMessage({ error: false, text: t("A fresh intake review was requested.", "ส่งคำขอประมวลผลการคัดกรองใหม่แล้ว") });
    } catch (error) {
      setMessage({ error: true, text: errorMessage(error, t) });
    } finally {
      setRetrying(false);
    }
  }

  function blockedDescription(reason: string | null | undefined) {
    switch (reason) {
      case "reader_failed": return t("The clinical Reader did not finish. Request a fresh review.", "Clinical Reader ทำงานไม่สำเร็จ โปรดส่งคำขอประมวลผลใหม่");
      case "compile_failed": return t("The Case Graph could not be compiled.", "ไม่สามารถสร้าง Case Graph ได้");
      case "graph_failed": return t("The Case Graph run failed.", "การประมวลผล Case Graph ไม่สำเร็จ");
      case "review_output_missing": return t("The run did not return a usable intake review.", "การประมวลผลไม่ส่งผลการคัดกรองที่ใช้ได้");
      default: return t("The intake review is processing. Saved results will appear here.", "กำลังประมวลผลการคัดกรอง ผลที่บันทึกจะแสดงที่นี่");
    }
  }

  return (
    <section className="panel stack" aria-labelledby="referral-title">
      <div className={styles.heading}><Hospital size={20} aria-hidden="true" /><h2 id="referral-title" tabIndex={-1}>{t("Department referral", "ส่งต่อแผนก")}</h2></div>
      {handoff ? (
        <div className={`${styles.receipt} stack`} aria-label={t("Recorded handoff", "รายการส่งต่อที่บันทึกไว้")}>
          <div className="inline"><ClipboardCheck size={19} aria-hidden="true" /><strong>{isPriorHandoff
            ? t("Previous handoff on this visit", "การส่งต่อก่อนหน้าของการมารับบริการครั้งนี้")
            : t("Handoff recorded", "บันทึกการส่งต่อแล้ว")}</strong></div>
          {department?.output_type === "DepartmentSuggestion" ? <p><strong>{t("Department", "แผนก")}</strong> {departmentLabel(department.department, t)}</p> : null}
          {confirmation?.comment ? <p className={styles.evidence}>{confirmation.comment}</p> : null}
          <p className="muted">{handoff.actor_id} · <time dateTime={handoff.created_at}>
            {new Intl.DateTimeFormat(t("en-GB", "th-TH"), { dateStyle: "medium", timeStyle: "short" }).format(new Date(handoff.created_at))}
          </time></p>
        </div>
      ) : null}
      {checkpoint ? (
        <>
          {suggestion ? (
            <p className="muted">{t("Confirm the suggested department or choose Edit and confirm to record a different department.", "ยืนยันแผนกที่แนะนำ หรือเลือกแก้ไขและยืนยันเพื่อบันทึกแผนกอื่น")}</p>
          ) : (
            <p className="notice">{t("There is no department suggestion for this review. Saving it leaves intake with the nurse.", "การทบทวนครั้งนี้ยังไม่มีคำแนะนำแผนก เมื่อบันทึกแล้วเคสจะยังอยู่ในการคัดกรองของพยาบาล")}</p>
          )}
          <ReviewForm checkpoint={checkpoint} onSubmit={async (body) => { await decide(checkpoint, body); }}
            submitLabel={t("Record intake decision", "บันทึกผลการคัดกรอง")} />
        </>
      ) : task?.status === "blocked" ? (
        <div className="stack">
          <p className="notice" role="status">{blockedDescription(task.blocked_reason)}</p>
          {retry ? <div><button className="btn btn-secondary" type="button" disabled={retrying} onClick={() => void submitRetry()}>
            <RefreshCw size={16} aria-hidden="true" /> {retrying ? t("Requesting…", "กำลังส่งคำขอ…") : t("Retry intake review", "ประมวลผลการคัดกรองใหม่")}
          </button></div> : null}
        </div>
      ) : task?.status === "open" ? (
        <p className="muted" role="status">{t("Loading the current intake results…", "กำลังโหลดผลการคัดกรองล่าสุด…")}</p>
      ) : !handoff ? (
        <p className="muted">{t("Record the patient’s chief complaint and vital signs to start the intake review.", "บันทึกอาการสำคัญและสัญญาณชีพเพื่อเริ่มทบทวนผลการคัดกรอง")}</p>
      ) : null}
      {message ? <p className={`notice ${message.error ? styles.error : ""}`} role={message.error ? "alert" : "status"}>{message.text}</p> : null}
    </section>
  );
}

function NurseWorkspace() {
  const { patient, workflow, timeline, user, t } = useEncounter();
  const encounter = workflow.encounter;
  const editable = user.role === "nurse" && !encounter.retired_at && patient.encounter_id === encounter.encounter_id;
  const visitItems = timeline.filter((item) => item.encounter_id === encounter.encounter_id);
  const complaint = visitItems.findLast((item) => item.data_type === "ClinicalText" && ["chief_complaint", "intake_conversation"].includes(item.kind));
  const voice = visitItems.filter((item) => item.data_type === "ClinicalText" && item.kind === "intake_conversation");
  const vitals = visitItems.findLast((item) => item.data_type === "Vitals");
  const allergies = visitItems.findLast((item) => item.data_type === "AllergyHistory");
  const medications = visitItems.findLast((item) => item.data_type === "HomeMedicationReview");
  const showReferral = workflow.work_items.some((item) => item.kind === "t1_review" && ["open", "blocked"].includes(item.status))
    || workflow.actions.some((action) => action.kind === "nurse_handoff");

  return (
    <div className="stack">
      <nav className={styles.sectionNav} aria-label={t("Intake sections", "ส่วนต่าง ๆ ของการคัดกรอง")}>
        <a href="#complaint-title">{t("Chief complaint", "อาการสำคัญ")}</a>
        <a href="#vitals-title">{t("Vital signs", "สัญญาณชีพ")}</a>
        <a href="#allergy-title">{t("Medication allergies", "ประวัติแพ้ยา")}</a>
        {showReferral && <a href="#referral-title">{t("Department referral", "ส่งต่อแผนก")}</a>}
      </nav>
      <div className={styles.intakeGrid}>
        <ComplaintForm latest={complaint?.data_type === "ClinicalText" ? complaint : undefined} editable={editable} />
        <VoiceIntake editable={editable} saved={voice.filter((item) => item.data_type === "ClinicalText")} />
      </div>
      <VitalsForm latest={vitals} editable={editable} />
      <div className={styles.intakeGrid}>
        <AllergiesForm latest={allergies} editable={editable} />
        <HomeMedsForm latest={medications} editable={editable} />
      </div>
      <ReferralReview />
    </div>
  );
}

export function NursePanel() {
  const { workflow } = useEncounter();
  return <NurseWorkspace key={workflow.encounter.encounter_id} />;
}
