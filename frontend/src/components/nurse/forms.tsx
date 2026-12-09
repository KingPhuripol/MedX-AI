"use client";

import { HeartPulse, MessageSquare, Pencil, Plus, Trash2 } from "lucide-react";
import { createContext, useContext, useId, useRef, useState, type FormEvent, type ReactNode } from "react";
import { useEncounter } from "@/components/case-context";
import { displayDate } from "@/components/common";
import { MedicationLookup } from "@/components/medication-lookup";
import { latestEarlyWarning, News2Score } from "@/components/news2";
import { api, ApiError, errorMessage, key, type Schema, type Timeline, type Translate } from "@/lib/api";
import {
  allergenDetail, allergyEvidence, allergyEvidenceLabel, allergySeverityLabel, allergyStatusLabel, homeMedicationUseLabel,
  latestVisitMedicationEvidence, type MedicationEvidence,
} from "@/lib/medication-evidence";
import styles from "./nurse.module.css";

type Status = { kind: "success" | "error"; text: string };
const SavedNoticeContext = createContext<{ activeFormId: string | null; claim: (formId: string) => void } | null>(null);

export function SavedNoticeScope({ children }: { children: ReactNode }) {
  const [activeFormId, setActiveFormId] = useState<string | null>(null);
  return <SavedNoticeContext.Provider value={{ activeFormId, claim: setActiveFormId }}>{children}</SavedNoticeContext.Provider>;
}

function useSave(t: Translate, handleError?: (error: unknown) => boolean) {
  const formId = useId();
  const scope = useContext(SavedNoticeContext);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState<Status>();
  const active = useRef(false);

  async function submit(task: () => Promise<unknown>, success: string) {
    if (active.current) return;
    active.current = true;
    setBusy(true);
    setStatus(undefined);
    try {
      await task();
      scope?.claim(formId);
      setStatus({ kind: "success", text: success });
    } catch (error) {
      if (!handleError?.(error)) setStatus({ kind: "error", text: errorMessage(error, t) });
    } finally {
      active.current = false;
      setBusy(false);
    }
  }

  const visibleStatus = status?.kind === "success" && scope && scope.activeFormId !== formId ? undefined : status;
  const clearSuccess = () => setStatus((current) => current?.kind === "success" ? undefined : current);

  return {
    busy,
    status: visibleStatus,
    submit,
    clear: () => setStatus(undefined),
    clearSuccess,
    fail: (text: string) => setStatus({ kind: "error", text }),
  };
}

function Feedback({ status }: { status?: Status }) {
  return status ? (
    <p className={`notice ${status.kind === "error" ? styles.error : ""}`} role={status.kind === "error" ? "alert" : "status"}>
      {status.text}
    </p>
  ) : null;
}

function useFormPanel(initiallyOpen: boolean, alwaysOpen = false) {
  const [open, setOpen] = useState(initiallyOpen);
  const formId = useId();
  const triggerId = useId();

  return {
    open: alwaysOpen || open,
    formId,
    triggerId,
    show() {
      setOpen(true);
      requestAnimationFrame(() => document.getElementById(formId)?.querySelector<HTMLElement>("input, textarea, select")?.focus());
    },
    hide() {
      if (alwaysOpen) return;
      setOpen(false);
      requestAnimationFrame(() => document.getElementById(triggerId)?.focus());
    },
  };
}

function DraftChanged({ t }: { t: Translate }) {
  return <p className="notice notice-error" role="alert">{t(
    "A newer record is available. Cancel this edit and open the latest record before saving.",
    "มีข้อมูลใหม่กว่า ยกเลิกการแก้ไขและเปิดข้อมูลล่าสุดก่อนบันทึก",
  )}</p>;
}

export function ComplaintForm({ latest, editable }: { latest?: Schema<"ClinicalText">; editable: boolean }) {
  const { t, saveItem } = useEncounter();
  const manual = latest?.kind === "chief_complaint" ? latest : undefined;
  const panel = useFormPanel(!latest);
  const [text, setText] = useState("");
  const [language, setLanguage] = useState(t("en", "th"));
  const [baseId, setBaseId] = useState(latest?.item_id);
  const write = useSave(t);
  const changed = !write.busy && baseId !== latest?.item_id;
  const showForm = editable && panel.open;

  function edit() {
    setBaseId(latest?.item_id);
    setText(manual?.text ?? "");
    setLanguage(manual?.language ?? t("en", "th"));
    write.clear();
    panel.show();
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (changed) return;
    const statement = text.trim();
    if (!statement) {
      write.fail(t("Enter the patient's chief complaint.", "ระบุอาการสำคัญของผู้ป่วย"));
      return;
    }
    void write.submit(async () => {
      await saveItem({ data_type: "ClinicalText", kind: "chief_complaint", language, text: statement });
      panel.hide();
    }, t("Chief complaint saved.", "บันทึกอาการสำคัญแล้ว"));
  }

  return (
    <section className="panel stack" aria-labelledby="complaint-title">
      <div className={`${styles.heading} ${styles.editHeading}`}>
        <MessageSquare size={19} aria-hidden="true" /><h2 id="complaint-title" tabIndex={-1}>{t("Chief complaint", "อาการสำคัญ")}</h2>
        {editable && !showForm && <button id={panel.triggerId} type="button" className="btn btn-secondary" onClick={edit}>
          <Pencil size={15} aria-hidden="true" />{manual ? t("Edit chief complaint", "แก้ไขอาการสำคัญ") : t("Record patient’s own words", "บันทึกคำบอกเล่าของผู้ป่วย")}
        </button>}
      </div>
      {manual ? <div className={styles.statement}>
        <strong>{t("Patient’s own words", "คำบอกเล่าของผู้ป่วย")}</strong>
        <p className={styles.evidence} lang={manual.language}>{manual.text}</p>
      </div> : latest?.extracted?.chief_complaint ? <div className={styles.statement}>
        <strong>{t("Extracted chief complaint", "อาการสำคัญที่สรุปจากบทสนทนา")}</strong>
        <p className={styles.evidence} lang={latest.language}>{latest.extracted.chief_complaint}</p>
      </div> : latest?.kind === "intake_conversation" ? <p><a className="text-link" href="#voice-transcript-title">
        {t("Review the recorded transcript", "ดูบทสนทนาที่บันทึกไว้")}
      </a></p> : !showForm && <p className="muted">{t("No chief complaint recorded.", "ยังไม่ได้บันทึกอาการสำคัญ")}</p>}
      {showForm ? (
        <form id={panel.formId} className="stack" onSubmit={submit} onChange={write.clearSuccess}>
          <label className="field">
            <span>{t("Patient’s own words", "คำบอกเล่าของผู้ป่วย")}</span>
            <textarea value={text} onChange={(event) => setText(event.target.value)} rows={4} required
              placeholder={t("Main symptom and when it started", "อาการหลักและเวลาที่เริ่มมีอาการ")} />
          </label>
          <label className="field">
            <span>{t("Statement language", "ภาษาของคำบอกเล่า")}</span>
            <select value={language} onChange={(event) => setLanguage(event.target.value)}>
              <option value="th">ไทย</option><option value="en">English</option>
              {manual?.language && !["th", "en"].includes(manual.language) && <option value={manual.language}>{manual.language}</option>}
            </select>
          </label>
          {changed && <DraftChanged t={t} />}
          <Feedback status={write.status?.kind === "error" ? write.status : undefined} />
          <div className={styles.formActions}>
            {latest && <button className="btn btn-secondary" disabled={write.busy} type="button" onClick={() => { write.clear(); panel.hide(); }}>{t("Cancel", "ยกเลิก")}</button>}
            <button className="btn btn-primary" disabled={write.busy || changed} type="submit">{write.busy ? t("Saving…", "กำลังบันทึก…") : t("Save chief complaint", "บันทึกอาการสำคัญ")}</button>
          </div>
        </form>
      ) : null}
      {!showForm && <Feedback status={write.status} />}
    </section>
  );
}

export function IntakeDetails({ transcript }: { transcript?: Schema<"ClinicalText"> }) {
  const { t } = useEncounter();
  if (!transcript?.extracted) return null;
  const extracted = transcript.extracted;
  const details = [
    { label: t("Onset", "เวลาที่เริ่มมีอาการ"), value: extracted.onset },
    { label: t("Symptoms", "อาการ"), value: extracted.symptoms?.join(", ") },
    { label: t("Reported allergies", "ประวัติแพ้ยาที่ผู้ป่วยแจ้ง"), value: extracted.allergies?.join(", ") },
    { label: t("Reported medications", "ยาที่ผู้ป่วยแจ้ง"), value: extracted.medications?.map((item) => item.name).join(", ") },
    { label: t("Past history", "ประวัติสุขภาพ"), value: extracted.past_history?.join(", ") },
  ].filter(({ value }) => value);
  const corrections = extracted.asr_corrections ?? [];
  if (!details.length && !extracted.missing_fields?.length && !corrections.length) return null;

  return <section className="panel stack" aria-labelledby="intake-details-title">
    <div className={styles.heading}><h2 id="intake-details-title">{t("Details extracted from the transcript", "ข้อมูลที่สรุปจากบทสนทนา")}</h2></div>
    {!!details.length && <dl className={styles.measurements}>
      {details.map(({ label, value }) => <div key={label}><dt>{label}</dt><dd lang={transcript.language}>{value}</dd></div>)}
    </dl>}
    {!!corrections.length && <div className="notice" role="note">
      <p>{t("Names corrected from speech recognition. Confirm with the patient:", "ชื่อยาที่ระบบแก้จากการถอดเสียง โปรดยืนยันกับผู้ป่วย:")}</p>
      <ul>{corrections.map((c, i) => <li key={`${c.turn}-${i}`}>
        <span lang={transcript.language}>“{c.heard}”</span> → <strong>{c.term}</strong>
      </li>)}</ul>
    </div>}
    {!!extracted.missing_fields?.length && <p className="muted">{t("Missing information", "ข้อมูลที่ยังขาด")} · {extracted.missing_fields.join(", ")}</p>}
  </section>;
}

const VITALS = [
  { key: "spo2", en: "Oxygen saturation (SpO₂)", th: "ความอิ่มตัวของออกซิเจน (SpO₂)", unit: "%", min: 0, max: 100 },
  { key: "sbp", en: "Systolic BP", th: "ความดันตัวบน", unit: "mmHg", min: 0, max: 400 },
  { key: "dbp", en: "Diastolic BP", th: "ความดันตัวล่าง", unit: "mmHg", min: 0, max: 300 },
  { key: "heart_rate", en: "Heart rate", th: "อัตราการเต้นหัวใจ", unit: "bpm", min: 0, max: 400 },
  { key: "resp_rate", en: "Respiratory rate", th: "อัตราการหายใจ", unit: "/min", min: 0, max: 100 },
  { key: "temp_c", en: "Temperature", th: "อุณหภูมิ", unit: "°C", min: 20, max: 46 },
  { key: "pain_score", en: "Pain score", th: "คะแนนความปวด", unit: "/10", min: 0, max: 10 },
  { key: "weight_kg", en: "Weight", th: "น้ำหนัก", unit: "kg", min: 0.01, max: 500 },
  { key: "height_cm", en: "Height", th: "ส่วนสูง", unit: "cm", min: 0.01, max: 260 },
] as const;

type Vital = (typeof VITALS)[number]["key"];
const vitalAlertRule: Partial<Record<Vital, string>> = {
  spo2: "vitals.spo2_", sbp: "vitals.sbp_", heart_rate: "vitals.hr_", resp_rate: "vitals.rr_", temp_c: "vitals.temp_",
};
type Consciousness = Schema<"Consciousness">;
const consciousnessLabels: Record<Consciousness, [string, string]> = {
  alert: ["Alert", "รู้สึกตัวดี"], new_confusion: ["New confusion", "สับสนเกิดใหม่"], voice: ["Responds to voice", "ตอบสนองต่อเสียง"],
  pain: ["Responds to pain", "ตอบสนองต่อความเจ็บปวด"], unresponsive: ["Unresponsive", "ไม่ตอบสนอง"],
};
const coreVitals = new Set<Vital>(["spo2", "sbp", "dbp", "heart_rate", "resp_rate", "temp_c"]);

export function VitalSignsCards({ vitals }: { vitals?: Schema<"Vitals"> }) {
  const { t, workflow } = useEncounter();
  if (!vitals) return <p className="muted">{t("No vital signs recorded.", "ยังไม่ได้บันทึกสัญญาณชีพ")}</p>;
  const alerts = (workflow.alerts ?? []).flatMap(output => output.alerts ?? [])
    .filter(alert => alert.evidence?.includes(vitals.item_id) && !alert.rule_id.startsWith("news2."));
  const news2 = latestEarlyWarning(workflow, vitals.item_id);
  const news2Points = new Map((news2?.parameters ?? []).flatMap(part => part.points != null ? [[part.parameter, part.points] as const] : []));
  const flagText = (severity: "critical" | "warning", points?: number) => {
    const base = severity === "critical" ? t("Critical flag", "สัญญาณวิกฤต") : t("Warning flag", "สัญญาณเฝ้าระวัง");
    return points != null && points > 0 ? `${base} · NEWS2 +${points}` : base;
  };
  const oxygenPoints = news2Points.get("supplemental_oxygen");
  const oxygenSeverity: "critical" | "warning" | undefined = oxygenPoints === 3 ? "critical" : oxygenPoints && oxygenPoints > 0 ? "warning" : undefined;
  const consciousnessPoints = news2Points.get("consciousness");
  const consciousnessSeverity: "critical" | "warning" | undefined = vitals.consciousness && vitals.consciousness !== "alert" ? "critical"
    : consciousnessPoints === 3 ? "critical" : consciousnessPoints && consciousnessPoints > 0 ? "warning" : undefined;

  return <div className="stack compact">
    <div className={styles.recordedMeta}>
      <strong>{t("Latest saved measurements", "ค่าวัดที่บันทึกล่าสุด")}</strong>
      <time dateTime={vitals.available_at}>{displayDate(vitals.available_at, t("en", "th"))}</time>
    </div>
    <dl className={`${styles.measurements} ${styles.vitalBoard}`}>
      {VITALS.filter(({ key }) => coreVitals.has(key) || vitals[key] != null).map(({ key, en, th, unit }) => {
        const prefix = vitalAlertRule[key];
        const matches = prefix ? alerts.filter(alert => alert.rule_id.startsWith(prefix)) : [];
        const points = news2Points.get(key as Schema<"News2Parameter">);
        const severity: "critical" | "warning" | undefined = matches.some(alert => alert.severity === "critical") || points === 3 ? "critical"
          : matches.some(alert => alert.severity === "warning") || (points != null && points > 0) ? "warning" : undefined;
        const value = vitals[key];
        return <div key={key} data-severity={severity}>
          <dt>{t(en, th)}</dt>
          <dd>{value == null ? <span className={styles.missingVital}>{t("Not recorded", "ยังไม่ได้บันทึก")}</span>
            : <>{value}<small>{unit}</small></>}</dd>
          {severity && <small className={styles.vitalFlag}>{flagText(severity, points)}</small>}
        </div>;
      })}
      {vitals.supplemental_oxygen != null && <div data-severity={oxygenSeverity}>
        <dt>{t("Air or oxygen", "อากาศหรือออกซิเจน")}</dt>
        <dd className={styles.vitalWord}>{vitals.supplemental_oxygen ? t("On oxygen", "ได้รับออกซิเจน") : t("Room air", "อากาศปกติ")}</dd>
        {oxygenSeverity && <small className={styles.vitalFlag}>{flagText(oxygenSeverity, oxygenPoints)}</small>}
      </div>}
      {vitals.consciousness && <div data-severity={consciousnessSeverity}>
        <dt>{t("Consciousness", "ระดับความรู้สึกตัว")}</dt>
        <dd className={styles.vitalWord}>{t(...consciousnessLabels[vitals.consciousness])}</dd>
        {consciousnessSeverity && <small className={styles.vitalFlag}>{flagText(consciousnessSeverity, consciousnessPoints)}</small>}
      </div>}
    </dl>
    {news2 && <News2Score score={news2} t={t} />}
  </div>;
}

export function VitalsForm({ latest, editable }: { latest?: Schema<"Vitals">; editable: boolean }) {
  const { t, saveItem } = useEncounter();
  const panel = useFormPanel(!latest);
  const [draft, setDraft] = useState<Partial<Record<Vital, string>>>({});
  const [oxygen, setOxygen] = useState<"" | "air" | "oxygen">("");
  const [consciousness, setConsciousness] = useState<"" | Consciousness>("");
  const [baseId, setBaseId] = useState(latest?.item_id);
  const write = useSave(t);
  const changed = !write.busy && baseId !== latest?.item_id;
  const showForm = editable && panel.open;

  function edit() {
    setBaseId(latest?.item_id);
    const values: Partial<Record<Vital, string>> = {};
    for (const { key } of VITALS) {
      const recorded = latest?.[key];
      if (recorded != null) values[key] = String(recorded);
    }
    setDraft(values);
    setOxygen(latest?.supplemental_oxygen == null ? "" : latest.supplemental_oxygen ? "oxygen" : "air");
    setConsciousness(latest?.consciousness ?? "");
    write.clear();
    panel.show();
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (changed) return;
    const values: Partial<Record<Vital, number>> = {};
    for (const field of VITALS) {
      const raw = draft[field.key];
      if (!raw?.trim()) continue;
      const value = Number(raw);
      if (!Number.isFinite(value) || value < field.min || value > field.max) {
        write.fail(t(`Check the value for ${field.en.toLowerCase()}.`, `ตรวจสอบค่า${field.th}`));
        return;
      }
      values[field.key] = value;
    }
    const observed = {
      ...(oxygen ? { supplemental_oxygen: oxygen === "oxygen" } : {}),
      ...(consciousness ? { consciousness } : {}),
    };
    if (Object.keys(values).length === 0 && Object.keys(observed).length === 0) {
      write.fail(t("Enter at least one measurement.", "กรอกค่าวัดอย่างน้อยหนึ่งค่า"));
      return;
    }
    void write.submit(async () => {
      await saveItem({ data_type: "Vitals", ...values, ...observed });
      panel.hide();
    }, t("Vital signs saved.", "บันทึกสัญญาณชีพแล้ว"));
  }

  return (
    <section className="panel stack" aria-labelledby="vitals-title">
      <div className={`${styles.heading} ${styles.editHeading}`}>
        <HeartPulse size={19} aria-hidden="true" /><h2 id="vitals-title" tabIndex={-1}>{t("Vital signs", "สัญญาณชีพ")}</h2>
        {editable && !showForm && <button id={panel.triggerId} type="button" className="btn btn-secondary" onClick={edit}>
          <Plus size={15} aria-hidden="true" />{t("Record new vital signs", "บันทึกสัญญาณชีพครั้งใหม่")}
        </button>}
      </div>
      {(latest || !showForm) && <VitalSignsCards vitals={latest} />}
      {showForm ? (
        <form id={panel.formId} className="stack" onSubmit={submit} onChange={write.clearSuccess}>
          <div className={styles.vitalsGrid}>
            {VITALS.map(({ key, en, th, unit, min, max }) => (
              <label className="field" key={key}>
                <span>{t(en, th)} <small className="muted">({unit})</small></span>
                <input type="number" step="any" min={min} max={max} inputMode="decimal" value={draft[key] ?? ""}
                  onChange={(event) => setDraft((old) => ({ ...old, [key]: event.target.value }))} />
              </label>
            ))}
            <label className="field">
              <span>{t("Air or oxygen", "อากาศหรือออกซิเจน")}</span>
              <select value={oxygen} onChange={(event) => setOxygen(event.target.value as typeof oxygen)}>
                <option value="">{t("Not recorded", "ยังไม่ได้บันทึก")}</option>
                <option value="air">{t("Room air", "อากาศปกติ")}</option>
                <option value="oxygen">{t("On supplemental oxygen", "ได้รับออกซิเจนเสริม")}</option>
              </select>
            </label>
            <label className="field">
              <span>{t("Consciousness", "ระดับความรู้สึกตัว")} <small className="muted">(ACVPU)</small></span>
              <select value={consciousness} onChange={(event) => setConsciousness(event.target.value as typeof consciousness)}>
                <option value="">{t("Not recorded", "ยังไม่ได้บันทึก")}</option>
                {(Object.keys(consciousnessLabels) as Consciousness[]).map((level) => <option key={level} value={level}>{t(...consciousnessLabels[level])}</option>)}
              </select>
            </label>
          </div>
          {latest && <p className="muted">{t("This saves a new reading. Earlier readings stay in the record, and the Red-flag rules still check them.",
            "ระบบจะบันทึกเป็นค่าวัดครั้งใหม่ ค่าเดิมยังอยู่ในประวัติและยังถูกตรวจโดย Red-flag")}</p>}
          {changed && <DraftChanged t={t} />}
          <Feedback status={write.status?.kind === "error" ? write.status : undefined} />
          <div className={styles.formActions}>
            {latest && <button className="btn btn-secondary" disabled={write.busy} type="button" onClick={() => { write.clear(); panel.hide(); }}>{t("Cancel", "ยกเลิก")}</button>}
            <button className="btn btn-primary" disabled={write.busy || changed} type="submit">{write.busy ? t("Saving…", "กำลังบันทึก…") : t("Save vital signs", "บันทึกสัญญาณชีพ")}</button>
          </div>
        </form>
      ) : null}
      {!showForm && <Feedback status={write.status} />}
    </section>
  );
}

function useMedicationDraft<T extends keyof MedicationEvidence>(type: T, latest: MedicationEvidence[T] | undefined,
  reset: (latest: MedicationEvidence[T] | undefined) => void) {
  const { patient, workflow, t, refresh, saveItem } = useEncounter();
  const observed = latest?.item_id ?? null;
  const [base, setBase] = useState<{ id: string | null; previous?: string | null }>({ id: observed });
  const [rejected, setRejected] = useState(false);
  const [reloading, setReloading] = useState(false);
  const write = useSave(t, (error) => {
    if (!(error instanceof ApiError) || error.code !== "stale_medication_evidence") return false;
    setRejected(true);
    return true;
  });
  const conflict = !write.busy && (rejected || (observed !== base.id && observed !== base.previous));

  function start() {
    if (observed === base.id || observed !== base.previous || !base.id) {
      reset(latest);
      setBase({ id: observed });
    }
    setRejected(false);
    write.clear();
  }

  function save(values: { data_type: T; [key: string]: unknown }, success: string, saved: () => void) {
    if (conflict || reloading) return;
    void write.submit(async () => {
      const result = await saveItem(values, { expectedLatestItemId: base.id });
      setBase({ id: result.item_id, previous: observed });
      saved();
    }, success);
  }

  async function reload() {
    if (reloading) return;
    setReloading(true);
    write.clear();
    try {
      const timeline = await api.get<Timeline>(`/patients/${key(patient.patient_id)}/timeline`);
      const record = latestVisitMedicationEvidence(timeline, workflow.encounter.encounter_id, type);
      reset(record);
      setBase({ id: record?.item_id ?? null, previous: observed });
      setRejected(false);
      void refresh();
    } catch (error) {
      write.fail(errorMessage(error, t));
    } finally {
      setReloading(false);
    }
  }

  return { ...write, conflict, reloading, reload, save, start, disabled: write.busy || conflict || reloading };
}

function MedicationConflict({ reloading, reload }: { reloading: boolean; reload: () => void }) {
  const { t } = useEncounter();
  return <div className="notice notice-error">
    <p role="alert">{t("A newer assessment was saved. Load it to replace this draft and review the latest evidence.", "มีการบันทึกการประเมินใหม่ โหลดข้อมูลล่าสุดเพื่อแทนฉบับร่างและตรวจสอบหลักฐาน")}</p>
    <button className="btn btn-secondary" type="button" disabled={reloading} onClick={reload}>
      {reloading ? t("Loading…", "กำลังโหลด…") : t("Load latest assessment", "โหลดการประเมินล่าสุด")}
    </button>
  </div>;
}

type AllergenRow = { id: number; name: string; reaction: string; severity: Schema<"AllergySeverity"> | "" };

const ALLERGY_SEVERITIES = ["mild", "moderate", "severe", "life_threatening", "unknown"] as const satisfies readonly Schema<"AllergySeverity">[];
const newAllergenRow = (id: number): AllergenRow => ({ id, name: "", reaction: "", severity: "" });

function loadAllergenRows(record?: Schema<"AllergyHistory">, startId = 0): AllergenRow[] {
  if (!record?.allergens?.length) return [newAllergenRow(startId)];
  return record.allergens.map((name, index) => {
    const detail = allergenDetail(record, name);
    return { id: startId + index, name, reaction: detail?.reaction ?? "", severity: detail?.severity ?? "" };
  });
}

type MedicationFormProps = { editable: boolean; insideEditor?: boolean };

export function AllergiesForm({ editable, insideEditor }: MedicationFormProps) {
  const titleId = useId();
  const { t, timeline, workflow } = useEncounter();
  const encounterId = workflow.encounter.encounter_id;
  const latest = latestVisitMedicationEvidence(timeline, encounterId, "AllergyHistory");
  const panel = useFormPanel(!latest, insideEditor);
  const showForm = editable && panel.open;
  const longitudinal = allergyEvidence(timeline);
  const extraAssessments = [...longitudinal.latest, ...longitudinal.carried].filter((record) => record.item_id !== latest?.item_id);
  const rowSequence = useRef(Math.max(latest?.allergens?.length ?? 0, 1));
  const [assessment, setAssessment] = useState<Schema<"AllergyStatus">>(latest?.status ?? "unknown");
  const [rows, setRows] = useState<AllergenRow[]>(() => loadAllergenRows(latest));
  const write = useMedicationDraft("AllergyHistory", latest, (record) => {
    const restored = loadAllergenRows(record, rowSequence.current);
    rowSequence.current += restored.length;
    setAssessment(record?.status ?? "unknown");
    setRows(restored);
  });

  function update(id: number, change: Partial<Omit<AllergenRow, "id">>) {
    write.clearSuccess();
    setRows((old) => old.map((row) => row.id === id ? { ...row, ...change } : row));
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const named = assessment === "present" ? rows.map((row) => ({ ...row, name: row.name.trim() })).filter((row) => row.name) : [];
    const unique = named.filter((row, index) => named.findIndex((other) => other.name === row.name) === index);
    if (assessment === "present" && unique.length === 0) {
      write.fail(t("Enter at least one reported allergen.", "ระบุชื่อยาที่แพ้อย่างน้อยหนึ่งรายการ"));
      return;
    }
    const allergy_details = unique.flatMap(({ name, reaction, severity }) => {
      const detail = { allergen: name, reaction: reaction.trim() || null, severity: severity || null };
      return detail.reaction || detail.severity ? [detail] : [];
    });
    write.save({ data_type: "AllergyHistory", status: assessment, allergens: unique.map((row) => row.name), allergy_details },
      t("Allergy history saved.", "บันทึกประวัติแพ้ยาแล้ว"), panel.hide);
  }

  return (
    <section className="panel stack" aria-labelledby={titleId}>
      <div className={`${styles.heading} ${styles.editHeading}`}>
        <h2 id={titleId}>{t("Medication allergies", "ประวัติแพ้ยา")}</h2>
        {editable && !showForm && <button id={panel.triggerId} type="button" className="btn btn-secondary" onClick={() => { write.start(); panel.show(); }}>
          <Pencil size={15} aria-hidden="true" />{t("Edit allergy history", "แก้ไขประวัติแพ้ยา")}
        </button>}
      </div>
      {latest ? <p className={`${styles.evidence} badge${latest.status === "present" ? " badge-danger" : ""}`}>{allergyEvidenceLabel(latest, encounterId, t)}</p>
        : !showForm && <p className="muted">{t("No allergy assessment recorded.", "ยังไม่ได้บันทึกการประเมินประวัติแพ้ยา")}</p>}
      {!!extraAssessments.length && <ul className={styles.allergyEvidence} aria-label={t("Other relevant allergy assessments", "การประเมินประวัติแพ้ยาอื่นที่เกี่ยวข้อง")}>
        {extraAssessments.map((record) => <li key={record.item_id} className={record.status === "present" ? "badge badge-danger" : "badge"}>
          {allergyEvidenceLabel(record, encounterId, t)}
        </li>)}
      </ul>}
      {showForm ? (
        <form id={panel.formId} className="stack" onSubmit={submit} onChange={write.clearSuccess}>
          <label className="field">
            <span>{t("Allergy assessment", "ผลการสอบถามประวัติแพ้ยา")}</span>
            <select value={assessment} onChange={(event) => setAssessment(event.target.value as Schema<"AllergyStatus">)}>
              {(["unknown", "confirmed_none", "present"] as const).map((value) => <option value={value} key={value}>{allergyStatusLabel(t, value)}</option>)}
            </select>
          </label>
          {assessment === "present" ? (
            <>
              {rows.map(({ id, name, reaction, severity }) => (
                <div key={id} className={`${styles.formRow} form-grid`}>
                  <label className="field"><span>{t("Allergen name", "ชื่อยาที่แพ้")}</span>
                    <input value={name} required onChange={(event) => update(id, { name: event.target.value })} />
                  </label>
                  <label className="field"><span>{t("Reaction (optional)", "อาการที่เกิด (ไม่บังคับ)")}</span>
                    <input value={reaction} maxLength={500} placeholder={t("for example rash", "เช่น ผื่น")} onChange={(event) => update(id, { reaction: event.target.value })} />
                  </label>
                  <label className="field"><span>{t("Severity (optional)", "ความรุนแรง (ไม่บังคับ)")}</span>
                    <select value={severity} onChange={(event) => update(id, { severity: event.target.value as AllergenRow["severity"] })}>
                      <option value="">{t("Not recorded", "ไม่ได้บันทึก")}</option>
                      {ALLERGY_SEVERITIES.map((value) => <option value={value} key={value}>{allergySeverityLabel(t, value)}</option>)}
                    </select>
                  </label>
                  {rows.length > 1 && <button type="button" className="btn btn-secondary"
                    onClick={() => { write.clearSuccess(); setRows((old) => old.filter((row) => row.id !== id)); }}>
                    <Trash2 size={15} aria-hidden="true" />{t("Remove allergen", "ลบรายการนี้")}
                  </button>}
                </div>
              ))}
              <div>
                <button type="button" className="btn btn-secondary"
                  onClick={() => { write.clearSuccess(); setRows((old) => [...old, newAllergenRow(rowSequence.current++)]); }}>
                  <Plus size={15} aria-hidden="true" />{t("Add allergen", "เพิ่มรายการแพ้ยา")}
                </button>
              </div>
            </>
          ) : null}
          {write.conflict && <MedicationConflict reloading={write.reloading} reload={() => void write.reload()} />}
          <Feedback status={write.conflict && write.status?.kind === "success" ? undefined : write.status} />
          <div className={styles.formActions}>
            {latest && !insideEditor && <button className="btn btn-secondary" disabled={write.busy || write.reloading} type="button" onClick={() => { write.clear(); panel.hide(); }}>{t("Cancel", "ยกเลิก")}</button>}
            <button className="btn btn-primary" disabled={write.disabled} type="submit">{write.busy ? t("Saving…", "กำลังบันทึก…") : t("Save allergy history", "บันทึกประวัติแพ้ยา")}</button>
          </div>
        </form>
      ) : null}
      {!showForm && <Feedback status={write.status} />}
    </section>
  );
}

type HomeRow = { id: number; medicine: Schema<"MedicationEntry">; dose: string; use: Schema<"HomeMedicationUse">; expected: boolean };

const newRow = (id: number): HomeRow => ({ id, medicine: { name: "" }, dose: "", use: "unsure", expected: false });

function loadRows(record?: Schema<"HomeMedicationReview">, startId = 0): HomeRow[] {
  return record?.entries.length ? record.entries.map((entry, index) => ({
    id: startId + index, medicine: entry.medication, dose: entry.medication.dose_value?.toString() ?? "",
    use: entry.current_use, expected: entry.expected_order ?? false,
  })) : [newRow(startId)];
}

export function HomeMedsForm({ editable, insideEditor }: MedicationFormProps) {
  const titleId = useId();
  const { t, timeline, workflow } = useEncounter();
  const latest = latestVisitMedicationEvidence(timeline, workflow.encounter.encounter_id, "HomeMedicationReview");
  const panel = useFormPanel(!latest, insideEditor);
  const showForm = editable && panel.open;
  const rowSequence = useRef(Math.max(latest?.entries.length ?? 0, 1));
  const [listed, setListed] = useState(!latest || latest.entries.length > 0);
  const [rows, setRows] = useState<HomeRow[]>(() => loadRows(latest));
  const write = useMedicationDraft("HomeMedicationReview", latest, (record) => {
    const restored = loadRows(record, rowSequence.current);
    rowSequence.current += restored.length;
    setListed(!record || record.entries.length > 0);
    setRows(restored);
  });

  function update(id: number, change: (row: HomeRow) => HomeRow) {
    write.clearSuccess();
    setRows((old) => old.map((row) => row.id === id ? change(row) : row));
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (listed && rows.some((row) => !row.medicine.name.trim())) {
      write.fail(t("Enter a medication name in each row.", "ระบุชื่อยาทุกรายการ"));
      return;
    }
    if (listed && rows.some(({ dose }) => {
      const value = Number(dose);
      return dose.trim() && (!Number.isFinite(value) || value < 0);
    })) {
      write.fail(t("Check the dose in each medication row.", "ตรวจสอบขนาดยาในแต่ละรายการ"));
      return;
    }
    const entries = listed ? rows.map(({ medicine, dose, use, expected }) => ({
      medication: {
        ...medicine, name: medicine.name.trim(), dose_unit: medicine.dose_unit?.trim() || null,
        dose_value: dose.trim() ? Number(dose) : null,
        frequency: medicine.frequency?.trim() || null, route: medicine.route?.trim() || null,
      },
      current_use: use,
      expected_order: use === "taking" && expected,
    })) : [];
    write.save({ data_type: "HomeMedicationReview", entries },
      t("Home medication review saved.", "บันทึกการทบทวนยาที่ใช้อยู่แล้ว"), panel.hide);
  }

  return (
    <section className="panel stack" aria-labelledby={titleId}>
      <div className={`${styles.heading} ${styles.editHeading}`}>
        <h2 id={titleId}>{t("Home medications", "ยาที่ใช้ก่อนมารับบริการ")}</h2>
        {editable && !showForm && <button id={panel.triggerId} type="button" className="btn btn-secondary" onClick={() => { write.start(); panel.show(); }}>
          <Pencil size={15} aria-hidden="true" />{t("Edit home medication review", "แก้ไขรายการยาที่ใช้อยู่")}
        </button>}
      </div>
      {latest ? (latest.entries.length ? <ul className={styles.medicationSummary}>
        {latest.entries.map(({ medication, current_use }, index) => {
          const dose = [medication.dose_value, medication.dose_unit].filter(value => value != null && value !== "").join(" ");
          const details = [dose, medication.route, medication.frequency].filter(Boolean).join(" · ");
          return <li key={`${medication.name}-${index}`}>
            <div><strong>{medication.name}</strong>{details && <p className="muted">{details}</p>}</div>
            <span className="badge">{homeMedicationUseLabel(t, current_use)}</span>
          </li>;
        })}
      </ul> : <p>{t("No home medications reported in the saved review.", "ไม่พบรายการยาที่ใช้อยู่ในการทบทวนที่บันทึกไว้")}</p>)
        : !showForm && <p className="muted">{t("No home medication review recorded.", "ยังไม่ได้บันทึกการทบทวนยาที่ใช้อยู่")}</p>}
      {showForm ? (
        <form id={panel.formId} className="stack" onSubmit={submit} onChange={write.clearSuccess}>
          <label className="field">
            <span>{t("Home medication review", "การทบทวนยาที่ใช้อยู่")}</span>
            <select value={listed ? "listed" : "none"} onChange={(event) => setListed(event.target.value === "listed")}>
              <option value="listed">{t("Record medications", "ระบุรายการยา")}</option>
              <option value="none">{t("No home medications reported", "ผู้ป่วยไม่แจ้งรายการยาที่ใช้อยู่")}</option>
            </select>
          </label>
          {listed ? (
            <>
              {rows.map(({ id, medicine, dose, use, expected }) => (
                <div key={id} className={`${styles.formRow} stack`}>
                  <MedicationLookup medication={medicine}
                    onRename={(name) => update(id, (row) => name.trim() === row.medicine.name.trim()
                      ? { ...row, medicine: { ...row.medicine, name } }
                      : { ...newRow(id), medicine: { name } })}
                    onSelect={(product) => update(id, (row) => product.code === row.medicine.code
                      && product.tmt_release === row.medicine.tmt_release
                      ? { ...row, medicine: { ...row.medicine, ...product } }
                      : { ...newRow(id), medicine: product })} />
                  <div className="form-grid">
                    <label className="field"><span>{t("Dose", "ขนาดยา")}</span>
                      <input type="number" step="any" min="0" value={dose}
                        onChange={(event) => update(id, (row) => ({ ...row, dose: event.target.value }))} />
                    </label>
                    <label className="field"><span>{t("Dose unit", "หน่วยขนาดยา")}</span>
                      <input value={medicine.dose_unit ?? ""} onChange={(event) => update(id, (row) => ({ ...row, medicine: {
                        ...row.medicine, dose_unit: event.target.value,
                      } }))} />
                    </label>
                    <label className="field"><span>{t("Route", "วิธีให้ยา")}</span>
                      <input value={medicine.route ?? ""} onChange={(event) => update(id, (row) => ({ ...row, medicine: {
                        ...row.medicine, route: event.target.value,
                      } }))} />
                    </label>
                    <label className="field"><span>{t("Frequency", "ความถี่")}</span>
                      <input value={medicine.frequency ?? ""} onChange={(event) => update(id, (row) => ({ ...row, medicine: {
                        ...row.medicine, frequency: event.target.value,
                      } }))} />
                    </label>
                  </div>
                  <label className="field">
                    <span>{t("Current use", "สถานะการใช้ยา")}</span>
                    <select value={use} onChange={(event) => update(id, (row) => ({
                      ...row, use: event.target.value as Schema<"HomeMedicationUse">, expected: event.target.value === "taking" && row.expected,
                    }))}>
                      {(["taking", "on_hold", "stopped", "unsure"] as const).map((value) => <option value={value} key={value}>{homeMedicationUseLabel(t, value)}</option>)}
                    </select>
                  </label>
                  {use === "taking" ? (
                    <label className="inline">
                      <input type="checkbox" checked={expected} onChange={(event) => update(id, (row) => ({ ...row, expected: event.target.checked }))} />
                      {t("A medication order is documented for this visit", "มีแผนสั่งยารายการนี้สำหรับการมารับบริการครั้งนี้")}
                    </label>
                  ) : null}
                  {rows.length > 1 ? <div><button className="btn btn-secondary" type="button" onClick={() => { write.clearSuccess(); setRows((old) => old.filter((row) => row.id !== id)); }}>
                    <Trash2 size={15} aria-hidden="true" /> {t("Remove medication", "ลบรายการยา")}
                  </button></div> : null}
                </div>
              ))}
              <div><button className="btn btn-secondary" type="button" disabled={rows.length >= 100} onClick={() => {
                write.clearSuccess();
                const id = rowSequence.current++;
                setRows((old) => [...old, newRow(id)]);
              }}><Plus size={16} aria-hidden="true" /> {t("Add medication", "เพิ่มรายการยา")}</button></div>
            </>
          ) : null}
          {write.conflict && <MedicationConflict reloading={write.reloading} reload={() => void write.reload()} />}
          <Feedback status={write.conflict && write.status?.kind === "success" ? undefined : write.status} />
          <div className={styles.formActions}>
            {latest && !insideEditor && <button className="btn btn-secondary" disabled={write.busy || write.reloading} type="button" onClick={() => { write.clear(); panel.hide(); }}>{t("Cancel", "ยกเลิก")}</button>}
            <button className="btn btn-primary" disabled={write.disabled} type="submit">{write.busy ? t("Saving…", "กำลังบันทึก…") : t("Save home medication review", "บันทึกการทบทวนยาที่ใช้อยู่")}</button>
          </div>
        </form>
      ) : null}
      {!showForm && <Feedback status={write.status} />}
    </section>
  );
}

export function MedicationEvidenceEditor() {
  const { t } = useEncounter();
  return <details className={`panel ${styles.medicationEditor}`}>
    <summary>{t("Update live medication evidence", "อัปเดตข้อมูลการใช้ยาปัจจุบัน")}</summary>
    <SavedNoticeScope>
      <div className={styles.sharedEditors}>
        <AllergiesForm editable insideEditor />
        <HomeMedsForm editable insideEditor />
      </div>
    </SavedNoticeScope>
  </details>;
}
