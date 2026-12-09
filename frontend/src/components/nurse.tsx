"use client";

import { ChevronDown, CircleAlert, ClipboardCheck, Hospital, RefreshCw } from "lucide-react";
import { useRef, useState, type FormEvent } from "react";
import { useEncounter } from "@/components/case-context";
import { ReviewForm } from "@/components/review-form";
import { useStaffName } from "@/components/staff-names";
import { ApiError, errorMessage, type Schema } from "@/lib/api";
import { DEPARTMENT_OPTIONS, departmentLabel } from "@/lib/department";
import { AllergiesForm, ComplaintForm, HomeMedsForm, IntakeDetails, SavedNoticeScope, VitalsForm } from "./nurse/forms";
import styles from "./nurse/nurse.module.css";
import { VoiceIntake } from "./nurse/voice-intake";

function ManualReferral({ option, hasSuggestion, reviewHeading, onRecorded }: {
  option?: Schema<"WorkflowCommandOption">;
  hasSuggestion: boolean;
  reviewHeading: { current: HTMLHeadingElement | null };
  onRecorded: (action: Schema<"EncounterActionView">) => void;
}) {
  const { runCommand, t } = useEncounter();
  const dialog = useRef<HTMLDialogElement>(null);
  const opener = useRef<HTMLButtonElement>(null);
  const submitting = useRef(false);
  const recorded = useRef(false);
  const [target, setTarget] = useState<Schema<"WorkflowCommandOption">>();
  const [department, setDepartment] = useState<(typeof DEPARTMENT_OPTIONS)[number] | "">("");
  const [rationale, setRationale] = useState("");
  const [saving, setSaving] = useState(false);
  const [rejected, setRejected] = useState(false);
  const [error, setError] = useState("");
  const currentTarget = !!target && !rejected && option?.work_item_id === target.work_item_id
    && option.expected_revision === target.expected_revision;

  function open() {
    if (!option || !dialog.current) return;
    recorded.current = false;
    setTarget(option);
    setDepartment("");
    setRationale("");
    setRejected(false);
    setError("");
    dialog.current.showModal();
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!department || !target || !currentTarget || submitting.current) return;
    submitting.current = true;
    setSaving(true);
    setError("");
    try {
      const action = await runCommand("refer_to_department", {
        work_item_id: target.work_item_id, expected_revision: target.expected_revision,
        department, rationale: rationale.trim() || null,
      });
      recorded.current = true;
      onRecorded(action);
      dialog.current?.close();
      setTarget(undefined);
      setDepartment("");
      setRationale("");
    } catch (problem) {
      if (problem instanceof ApiError && problem.status === 409) setRejected(true);
      else setError(errorMessage(problem, t));
    } finally {
      submitting.current = false;
      setSaving(false);
    }
  }

  return <>
    {option && <button ref={opener} className={`btn ${hasSuggestion ? "btn-secondary" : "btn-primary"}`} type="button" onClick={open} aria-haspopup="dialog">
      {t("Choose a department", "เลือกแผนก")}
    </button>}
    <dialog ref={dialog} aria-labelledby="manual-referral-title" className="panel"
      style={{ margin: "auto", width: "min(32rem, calc(100% - 2rem))", maxHeight: "calc(100dvh - 2rem)", overflow: "auto" }}
      onClose={() => (recorded.current ? reviewHeading.current : opener.current ?? reviewHeading.current)?.focus({ preventScroll: true })}
      onCancel={(event) => { if (submitting.current) event.preventDefault(); }}>
      <form className="stack" onSubmit={submit}>
        <h3 id="manual-referral-title">{t("Choose a department", "เลือกแผนก")}</h3>
        <label className="field">
          <span>{t("Department", "แผนก")}</span>
          <select value={department} disabled={saving} required autoFocus
            onChange={(event) => setDepartment(event.target.value as typeof department)}>
            <option value="">{t("Select a department", "เลือกแผนกที่จะส่งต่อ")}</option>
            {DEPARTMENT_OPTIONS.map((value) => <option key={value} value={value}>{departmentLabel(value, t)}</option>)}
          </select>
        </label>
        <label className="field">
          <span>{t("Reason for referral (optional)", "เหตุผลในการส่งต่อ (ไม่บังคับ)")}</span>
          <textarea value={rationale} rows={3} maxLength={4000} disabled={saving} onChange={(event) => setRationale(event.target.value)} />
        </label>
        {target && !currentTarget && <p className="notice notice-error" role="alert">{t(
          "The intake changed. Close and reopen the department choice after reviewing the latest case.",
          "ข้อมูลการคัดกรองเปลี่ยนแปลง ตรวจสอบเคสล่าสุดแล้วปิดและเปิดการเลือกแผนกใหม่",
        )}</p>}
        {error && <p className="notice notice-error" role="alert">{error}</p>}
        <div className={`inline ${styles.formActions}`}>
          <button type="button" className="btn btn-secondary" disabled={saving} onClick={() => dialog.current?.close()}>{t("Cancel", "ยกเลิก")}</button>
          <button type="submit" className="btn btn-primary" disabled={!department || !currentTarget || saving}>
            {saving ? t("Recording…", "กำลังบันทึก…") : t("Refer to department", "บันทึกการส่งต่อแผนก")}
          </button>
        </div>
      </form>
    </dialog>
  </>;
}

/** "Send to doctor now" from the Figma "Urgent Sent -- Nurse" frame: an emergency referral before the intake is complete. */
function UrgentReferral({ option, onRecorded }: {
  option: Schema<"WorkflowCommandOption">;
  onRecorded: (action: Schema<"EncounterActionView">) => void;
}) {
  const { runCommand, t } = useEncounter();
  const dialog = useRef<HTMLDialogElement>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  async function confirm() {
    if (saving) return;
    setSaving(true);
    setError("");
    try {
      onRecorded(await runCommand("refer_to_department", {
        work_item_id: option.work_item_id, expected_revision: option.expected_revision, department: "emergency",
        rationale: t("Urgent: sent to a doctor before the intake assessment was complete.", "ด่วน: ส่งต่อแพทย์ทันทีก่อนบันทึกการประเมินครบ"),
      }));
      dialog.current?.close();
    } catch (problem) {
      setError(errorMessage(problem, t));
    } finally {
      setSaving(false);
    }
  }

  return <>
    <button className="btn btn-danger" type="button" aria-haspopup="dialog" onClick={() => { setError(""); dialog.current?.showModal(); }}>
      {t("Send to doctor now", "ส่งต่อแพทย์ทันที")}
    </button>
    <dialog ref={dialog} className="alert-dialog" aria-labelledby="urgent-title" aria-describedby="urgent-body"
      onCancel={(event) => { if (saving) event.preventDefault(); }}>
      <div className="alert-dialog-icon" aria-hidden><CircleAlert size={34}/></div>
      <h2 id="urgent-title">{t("Send to a doctor now?", "ยืนยันการส่งต่อแพทย์ทันที?")}</h2>
      <p id="urgent-body">{t(
        "The patient goes to the emergency department without waiting for the assessment to be complete. Anything not yet saved is not filled in for you.",
        "การส่งต่อจะดำเนินการโดยไม่ต้องรอให้บันทึกข้อมูลการประเมินครบถ้วน และข้อมูลที่ยังไม่ได้บันทึกจะไม่ถูกเติมให้อัตโนมัติ",
      )}</p>
      {error && <p className="notice notice-error" role="alert">{error}</p>}
      <div className="alert-dialog-actions">
        <button type="button" className="btn btn-secondary" disabled={saving} onClick={() => dialog.current?.close()}>{t("Cancel", "ยกเลิก")}</button>
        <button type="button" className="btn btn-danger-solid" disabled={saving} onClick={() => void confirm()}>
          {saving ? t("Sending…", "กำลังส่งต่อ…") : t("Confirm and send", "ยืนยันส่งต่อ")}
        </button>
      </div>
    </dialog>
  </>;
}

function ReferralReview({ reviewed }: { reviewed: boolean }) {
  const { workflow, timeline, checkpoints, t, decide, runCommand } = useEncounter();
  const staffName = useStaffName();
  const reviewHeading = useRef<HTMLHeadingElement>(null);
  const [retrying, setRetrying] = useState(false);
  const [message, setMessage] = useState<{ error: boolean; text: string }>();
  const [manualReceipt, setManualReceipt] = useState<Schema<"EncounterActionView">>();
  const actions = workflow.actions ?? [];
  const currentId = workflow.current_handoff_action_id;
  const current = actions.find((action) => action.kind === "nurse_handoff" && action.action_id === currentId);
  const unsyncedReceipt = manualReceipt && !actions.some((action) => action.action_id === manualReceipt.action_id) ? manualReceipt : undefined;
  const handoff = current ?? unsyncedReceipt ?? actions.findLast((action) => action.kind === "nurse_handoff");
  const priorDecision = timeline.find((item) => item.item_id === handoff?.confirmation_item_id);
  const confirmation = priorDecision?.data_type === "ConfirmedResult" ? priorDecision : undefined;
  const output = confirmation?.reviews.find((review) => review.final_output?.output_type === "DepartmentSuggestion")?.final_output;
  const department = handoff?.department ?? (output?.output_type === "DepartmentSuggestion" ? output.department : undefined);
  const task = workflow.work_items.find((item) => item.kind === "t1_review" && (item.status === "open" || item.status === "blocked"));
  const checkpoint = task?.status === "open" && task.graph_id && task.checkpoint_node_id
    ? checkpoints.find((entry) => entry.graph_id === task.graph_id && entry.node_id === task.checkpoint_node_id &&
        entry.reviewer_role === "nurse" && entry.status === "waiting") : undefined;
  const suggestion = checkpoint?.outputs.find((output) => output.output_type === "DepartmentSuggestion");
  const referralCheckpoint = checkpoint && suggestion
    ? { ...checkpoint, outputs: [suggestion, ...checkpoint.outputs.filter((output) => output.output_id !== suggestion.output_id)] }
    : checkpoint;
  const isPriorHandoff = handoff && (currentId === undefined
    ? workflow.reviews?.some((review) => review.stage === "t1" && review.graph_id !== handoff.graph_id)
    : handoff.action_id !== currentId && handoff !== unsyncedReceipt);
  const retry = workflow.available_commands?.find((command) => command.kind === "retry_stage" && command.work_item_id === task?.work_item_id);
  const referral = workflow.available_commands?.find((command) => command.kind === "refer_to_department");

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
    <section className={`panel stack ${styles.referral} ${suggestion ? styles.referralHasSuggestion : ""}`} aria-labelledby="referral-title">
      <div className="panel-header">
        <div className="inline"><Hospital size={20} aria-hidden="true" />
          <h2 ref={reviewHeading} id="referral-title" tabIndex={-1}>{t("Department referral", "ส่งต่อแผนก")}</h2>
        </div>
        <div className="inline">
          {referral && <UrgentReferral option={referral} onRecorded={setManualReceipt} />}
          <ManualReferral option={referral} hasSuggestion={!!suggestion} reviewHeading={reviewHeading} onRecorded={setManualReceipt} />
        </div>
      </div>
      {handoff ? (
        <div className={`${styles.receipt} stack`} aria-label={t("Recorded handoff", "รายการส่งต่อที่บันทึกไว้")}>
          <div className="inline"><ClipboardCheck size={19} aria-hidden="true" /><strong>{isPriorHandoff
            ? t("Previous handoff on this visit", "การส่งต่อก่อนหน้าของการมารับบริการครั้งนี้")
            : t("Handoff recorded", "บันทึกการส่งต่อแล้ว")}</strong></div>
          {department && <p><strong>{t("Department", "แผนก")}</strong> {departmentLabel(department, t)}</p>}
          {handoff.handoff_source === "manual" && <p>{t("Selected by the nurse", "พยาบาลเลือกแผนก")}</p>}
          {(handoff.reason || confirmation?.comment) && <p className={styles.evidence}>{handoff.reason || confirmation?.comment}</p>}
          <p className="muted">{staffName(handoff.actor_id)} · <time dateTime={handoff.created_at}>
            {new Intl.DateTimeFormat(t("en-GB", "th-TH"), { dateStyle: "medium", timeStyle: "short" }).format(new Date(handoff.created_at))}
          </time></p>
        </div>
      ) : null}
      {checkpoint && referralCheckpoint ? (
        <details key={checkpoint.checkpoint_id} className={styles.suggestedReview}>
          <summary>
            {suggestion && <span className={styles.suggestedDepartment}>
              <small className="muted">{t("Department suggestion", "คำแนะนำแผนก")}</small>
              <strong>{departmentLabel(suggestion.department, t)}</strong>
            </span>}
            <span className={styles.reviewToggle}>{t("Review intake results", "ทบทวนผลคัดกรอง")} <ChevronDown size={16} aria-hidden /></span>
          </summary>
          <ReviewForm checkpoint={referralCheckpoint} onSubmit={async (body) => { await decide(checkpoint, body); }}
            submitLabel={t("Record intake decision", "บันทึกผลการคัดกรอง")} />
        </details>
      ) : task?.status === "blocked" ? (
        <div className="stack">
          <p className="notice" role="status">{blockedDescription(task.blocked_reason)}</p>
          {retry ? <div><button className="btn btn-secondary" type="button" disabled={retrying} onClick={() => void submitRetry()}>
            <RefreshCw size={16} aria-hidden="true" /> {retrying ? t("Requesting…", "กำลังส่งคำขอ…") : t("Retry intake review", "ประมวลผลการคัดกรองใหม่")}
          </button></div> : null}
        </div>
      ) : task?.status === "open" ? (
        <p className="muted" role="status">{t("Loading the current intake results…", "กำลังโหลดผลการคัดกรองล่าสุด…")}</p>
      ) : !handoff && reviewed ? (
        <p className="notice" role="status">{t("Intake review recorded. The visit remains with nursing.", "บันทึกผลการคัดกรองแล้ว เคสยังอยู่ในการดูแลของพยาบาล")}</p>
      ) : null}
      {message ? <p className={`notice ${message.error ? styles.error : ""}`} role={message.error ? "alert" : "status"}>{message.text}</p> : null}
    </section>
  );
}

function NurseWorkspace() {
  const { patient, workflow, timeline, user } = useEncounter();
  const encounter = workflow.encounter;
  const currentIntake = !encounter.retired_at && patient.encounter_id === encounter.encounter_id;
  const pendingIntake = workflow.work_items.some((item) => (item.kind === "intake" || item.kind === "t1_review")
    && (item.status === "open" || item.status === "blocked"));
  const editable = user.role === "nurse" && (currentIntake || pendingIntake);
  const visitItems = timeline.filter((item) => item.encounter_id === encounter.encounter_id);
  const complaint = visitItems.findLast((item) => item.data_type === "ClinicalText" && ["chief_complaint", "intake_conversation"].includes(item.kind));
  const voice = visitItems.filter((item): item is Schema<"ClinicalText"> => item.data_type === "ClinicalText" && item.kind === "intake_conversation");
  const vitals = visitItems.findLast((item) => item.data_type === "Vitals");
  const currentReview = workflow.reviews?.find((review) => review.stage === "t1");
  const reviewed = !!currentReview && visitItems.some((item) => item.data_type === "ConfirmedResult"
    && item.graph_id === currentReview.graph_id && item.checkpoint_node_id === currentReview.checkpoint_node_id);
  const showReferral = workflow.available_commands?.some((command) => command.kind === "refer_to_department")
    || workflow.work_items.some((item) => item.kind === "t1_review" && ["open", "blocked"].includes(item.status))
    || reviewed || workflow.actions.some((action) => action.kind === "nurse_handoff");

  return (
    <SavedNoticeScope>
      <div className={styles.workspace}>
        {showReferral && <ReferralReview reviewed={reviewed} />}
        <VitalsForm latest={vitals} editable={editable} />
        <div className={styles.intakeGrid}>
          <div className={styles.complaint}>
            <ComplaintForm latest={complaint?.data_type === "ClinicalText" ? complaint : undefined} editable={editable} />
          </div>
          <div className={styles.voice}>
            <VoiceIntake editable={editable && currentIntake} saved={voice} />
          </div>
          <div className={`${styles.intakeMain} ${styles.medicalHistory}`}>
            <IntakeDetails transcript={voice.at(-1)} />
            <AllergiesForm editable={editable} />
            <HomeMedsForm editable={editable} />
          </div>
        </div>
      </div>
    </SavedNoticeScope>
  );
}

export function NursePanel() {
  const { workflow } = useEncounter();
  return <NurseWorkspace key={workflow.encounter.encounter_id} />;
}
