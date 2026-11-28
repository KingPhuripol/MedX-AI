"use client";

import { HeartPulse, MessageSquare, Plus, Trash2 } from "lucide-react";
import { useId, useRef, useState, type FormEvent } from "react";
import { useEncounter } from "@/components/case-context";
import { MedicationLookup } from "@/components/medication-lookup";
import { api, ApiError, errorMessage, key, type Schema, type Timeline, type Translate } from "@/lib/api";
import {
  allergyEvidence, allergyEvidenceLabel, allergyStatusLabel, homeMedicationUseLabel, latestVisitMedicationEvidence, type MedicationEvidence,
} from "@/lib/medication-evidence";
import styles from "./nurse.module.css";

type Status = { kind: "success" | "error"; text: string };

function useSave(t: Translate, handleError?: (error: unknown) => boolean) {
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
      setStatus({ kind: "success", text: success });
    } catch (error) {
      if (!handleError?.(error)) setStatus({ kind: "error", text: errorMessage(error, t) });
    } finally {
      active.current = false;
      setBusy(false);
    }
  }

  return { busy, status, submit, clear: () => setStatus(undefined), fail: (text: string) => setStatus({ kind: "error", text }) };
}

function Feedback({ status }: { status?: Status }) {
  return status ? (
    <p className={`notice ${status.kind === "error" ? styles.error : ""}`} role={status.kind === "error" ? "alert" : "status"}>
      {status.text}
    </p>
  ) : null;
}

export function ComplaintForm({ latest, editable }: { latest?: Schema<"ClinicalText">; editable: boolean }) {
  const { t, saveItem } = useEncounter();
  const [text, setText] = useState("");
  const [language, setLanguage] = useState(t("en", "th"));
  const write = useSave(t);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const statement = text.trim();
    if (!statement) {
      write.fail(t("Enter the patient's chief complaint.", "ระบุอาการสำคัญของผู้ป่วย"));
      return;
    }
    void write.submit(async () => {
      await saveItem({ data_type: "ClinicalText", kind: "chief_complaint", language, text: statement });
      setText("");
    }, t("Chief complaint saved.", "บันทึกอาการสำคัญแล้ว"));
  }

  return (
    <section className="panel stack" aria-labelledby="complaint-title">
      <div className={styles.heading}><MessageSquare size={19} aria-hidden="true" /><h2 id="complaint-title" tabIndex={-1}>{t("Chief complaint", "อาการสำคัญ")}</h2></div>
      {latest ? (
        <div className="stack">
          <strong>{latest.extracted?.chief_complaint ? t("Extracted chief complaint", "อาการสำคัญที่สรุปจากบทสนทนา") : t("Latest saved statement", "คำบอกเล่าที่บันทึกล่าสุด")}</strong>
          <p className={styles.evidence} lang={latest.language}>{latest.extracted?.chief_complaint || latest.text}</p>
        </div>
      ) : !editable && <p className="muted">{t("No chief complaint recorded.", "ยังไม่ได้บันทึกอาการสำคัญ")}</p>}
      {editable ? (
        <form className="stack" onSubmit={submit}>
          <label className="field">
            <span>{t("Patient’s own words", "คำบอกเล่าของผู้ป่วย")}</span>
            <textarea value={text} onChange={(event) => setText(event.target.value)} rows={4} required
              placeholder={t("Main symptom and when it started", "อาการหลักและเวลาที่เริ่มมีอาการ")} />
          </label>
          <label className="field">
            <span>{t("Statement language", "ภาษาของคำบอกเล่า")}</span>
            <select value={language} onChange={(event) => setLanguage(event.target.value)}>
              <option value="th">ไทย</option><option value="en">English</option>
            </select>
          </label>
          <Feedback status={write.status} />
          <div className={styles.formActions}><button className="btn btn-primary" disabled={write.busy} type="submit">{write.busy ? t("Saving…", "กำลังบันทึก…") : t("Save chief complaint", "บันทึกอาการสำคัญ")}</button></div>
        </form>
      ) : null}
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
  if (!details.length && !extracted.missing_fields?.length) return null;

  return <section className="panel stack" aria-labelledby="intake-details-title">
    <div className={styles.heading}><h2 id="intake-details-title">{t("Details extracted from the transcript", "ข้อมูลที่สรุปจากบทสนทนา")}</h2></div>
    {!!details.length && <dl className={styles.measurements}>
      {details.map(({ label, value }) => <div key={label}><dt>{label}</dt><dd lang={transcript.language}>{value}</dd></div>)}
    </dl>}
    {!!extracted.missing_fields?.length && <p className="muted">{t("Missing information", "ข้อมูลที่ยังขาด")} · {extracted.missing_fields.join(", ")}</p>}
  </section>;
}

const VITALS = [
  { key: "sbp", en: "Systolic BP", th: "ความดันตัวบน", unit: "mmHg", min: 0, max: 400 },
  { key: "dbp", en: "Diastolic BP", th: "ความดันตัวล่าง", unit: "mmHg", min: 0, max: 300 },
  { key: "heart_rate", en: "Heart rate", th: "อัตราการเต้นหัวใจ", unit: "bpm", min: 0, max: 400 },
  { key: "resp_rate", en: "Respiratory rate", th: "อัตราการหายใจ", unit: "/min", min: 0, max: 100 },
  { key: "temp_c", en: "Temperature", th: "อุณหภูมิ", unit: "°C", min: 20, max: 46 },
  { key: "spo2", en: "Oxygen saturation", th: "ความอิ่มตัวของออกซิเจน", unit: "%", min: 0, max: 100 },
  { key: "pain_score", en: "Pain score", th: "คะแนนความปวด", unit: "/10", min: 0, max: 10 },
  { key: "weight_kg", en: "Weight", th: "น้ำหนัก", unit: "kg", min: 0.01, max: 500 },
  { key: "height_cm", en: "Height", th: "ส่วนสูง", unit: "cm", min: 0.01, max: 260 },
] as const;

type Vital = (typeof VITALS)[number]["key"];

export function VitalsForm({ latest, editable }: { latest?: Schema<"Vitals">; editable: boolean }) {
  const { t, saveItem } = useEncounter();
  const [draft, setDraft] = useState<Partial<Record<Vital, string>>>({});
  const write = useSave(t);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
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
    if (Object.keys(values).length === 0) {
      write.fail(t("Enter at least one measurement.", "กรอกค่าวัดอย่างน้อยหนึ่งค่า"));
      return;
    }
    void write.submit(async () => {
      await saveItem({ data_type: "Vitals", ...values });
      setDraft({});
    }, t("Vital signs saved.", "บันทึกสัญญาณชีพแล้ว"));
  }

  return (
    <section className="panel stack" aria-labelledby="vitals-title">
      <div className={styles.heading}><HeartPulse size={19} aria-hidden="true" /><h2 id="vitals-title" tabIndex={-1}>{t("Vital signs", "สัญญาณชีพ")}</h2></div>
      {latest ? (
        <div className="stack">
          <strong>{t("Latest saved measurements", "ค่าวัดที่บันทึกล่าสุด")}</strong>
          <dl className={styles.measurements}>
            {VITALS.map(({ key, en, th, unit }) => latest[key] == null ? null : <div key={key}><dt>{t(en, th)}</dt><dd>{latest[key]} {unit}</dd></div>)}
          </dl>
        </div>
      ) : !editable && <p className="muted">{t("No vital signs recorded.", "ยังไม่ได้บันทึกสัญญาณชีพ")}</p>}
      {editable ? (
        <form className="stack" onSubmit={submit}>
          <div className={styles.vitalsGrid}>
            {VITALS.map(({ key, en, th, unit, min, max }) => (
              <label className="field" key={key}>
                <span>{t(en, th)} <small className="muted">({unit})</small></span>
                <input type="number" step="any" min={min} max={max} inputMode="decimal" value={draft[key] ?? ""}
                  onChange={(event) => setDraft((old) => ({ ...old, [key]: event.target.value }))} />
              </label>
            ))}
          </div>
          <Feedback status={write.status} />
          <div className={styles.formActions}><button className="btn btn-primary" disabled={write.busy} type="submit">{write.busy ? t("Saving…", "กำลังบันทึก…") : t("Save vital signs", "บันทึกสัญญาณชีพ")}</button></div>
        </form>
      ) : null}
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

  function save(values: { data_type: T; [key: string]: unknown }, success: string) {
    if (conflict || reloading) return;
    void write.submit(async () => {
      const result = await saveItem(values, { expectedLatestItemId: base.id });
      setBase({ id: result.item_id, previous: observed });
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

  return { ...write, conflict, reloading, reload, save, disabled: write.busy || conflict || reloading };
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

export function AllergiesForm({ editable }: { editable: boolean }) {
  const titleId = useId();
  const { t, timeline, workflow } = useEncounter();
  const encounterId = workflow.encounter.encounter_id;
  const latest = latestVisitMedicationEvidence(timeline, encounterId, "AllergyHistory");
  const longitudinal = allergyEvidence(timeline);
  const extraAssessments = [...longitudinal.latest, ...longitudinal.carried].filter((record) => record.item_id !== latest?.item_id);
  const [assessment, setAssessment] = useState<Schema<"AllergyStatus">>(latest?.status ?? "unknown");
  const [names, setNames] = useState(latest?.allergens?.join("\n") ?? "");
  const write = useMedicationDraft("AllergyHistory", latest, (record) => {
    setAssessment(record?.status ?? "unknown");
    setNames(record?.allergens?.join("\n") ?? "");
  });

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const allergens = assessment === "present" ? [...new Set(names.split("\n").map((name) => name.trim()).filter(Boolean))] : [];
    if (assessment === "present" && allergens.length === 0) {
      write.fail(t("Enter at least one reported allergen.", "ระบุชื่อยาที่แพ้อย่างน้อยหนึ่งรายการ"));
      return;
    }
    write.save({ data_type: "AllergyHistory", status: assessment, allergens },
      t("Allergy history saved.", "บันทึกประวัติแพ้ยาแล้ว"));
  }

  return (
    <section className="panel stack" aria-labelledby={titleId}>
      <div className={styles.heading}><h2 id={titleId}>{t("Medication allergies", "ประวัติแพ้ยา")}</h2></div>
      {latest ? <p className={styles.evidence}>{allergyEvidenceLabel(latest, encounterId, t)}</p>
        : !editable && <p className="muted">{t("No allergy assessment recorded.", "ยังไม่ได้บันทึกการประเมินประวัติแพ้ยา")}</p>}
      {!!extraAssessments.length && <ul className={styles.allergyEvidence} aria-label={t("Other relevant allergy assessments", "การประเมินประวัติแพ้ยาอื่นที่เกี่ยวข้อง")}>
        {extraAssessments.map((record) => <li key={record.item_id} className={record.status === "present" ? "badge badge-danger" : "badge"}>
          {allergyEvidenceLabel(record, encounterId, t)}
        </li>)}
      </ul>}
      {editable ? (
        <form className="stack" onSubmit={submit}>
          <label className="field">
            <span>{t("Allergy assessment", "ผลการสอบถามประวัติแพ้ยา")}</span>
            <select value={assessment} onChange={(event) => setAssessment(event.target.value as Schema<"AllergyStatus">)}>
              {(["unknown", "confirmed_none", "present"] as const).map((value) => <option value={value} key={value}>{allergyStatusLabel(t, value)}</option>)}
            </select>
          </label>
          {assessment === "present" ? (
            <label className="field"><span>{t("Allergen names (one per line)", "ชื่อยาที่แพ้ (หนึ่งรายการต่อบรรทัด)")}</span>
              <textarea value={names} onChange={(event) => setNames(event.target.value)} rows={3} required />
            </label>
          ) : null}
          {write.conflict && <MedicationConflict reloading={write.reloading} reload={() => void write.reload()} />}
          <Feedback status={write.conflict && write.status?.kind === "success" ? undefined : write.status} />
          <div><button className="btn btn-secondary" disabled={write.disabled} type="submit">{write.busy ? t("Saving…", "กำลังบันทึก…") : t("Save allergy history", "บันทึกประวัติแพ้ยา")}</button></div>
        </form>
      ) : null}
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

export function HomeMedsForm({ editable }: { editable: boolean }) {
  const titleId = useId();
  const { t, timeline, workflow } = useEncounter();
  const latest = latestVisitMedicationEvidence(timeline, workflow.encounter.encounter_id, "HomeMedicationReview");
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
      t("Home medication review saved.", "บันทึกการทบทวนยาที่ใช้อยู่แล้ว"));
  }

  return (
    <section className="panel stack" aria-labelledby={titleId}>
      <div className={styles.heading}><h2 id={titleId}>{t("Home medications", "ยาที่ใช้ก่อนมารับบริการ")}</h2></div>
      {latest ? (latest.entries.length ? <ul>
        {latest.entries.map(({ medication, current_use }, index) => <li key={`${medication.name}-${index}`}>{medication.name} ({homeMedicationUseLabel(t, current_use)})</li>)}
      </ul> : <p>{t("No home medications reported in the saved review.", "ไม่พบรายการยาที่ใช้อยู่ในการทบทวนที่บันทึกไว้")}</p>)
        : !editable && <p className="muted">{t("No home medication review recorded.", "ยังไม่ได้บันทึกการทบทวนยาที่ใช้อยู่")}</p>}
      {editable ? (
        <form className="stack" onSubmit={submit}>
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
                  {rows.length > 1 ? <div><button className="btn btn-secondary" type="button" onClick={() => setRows((old) => old.filter((row) => row.id !== id))}>
                    <Trash2 size={15} aria-hidden="true" /> {t("Remove medication", "ลบรายการยา")}
                  </button></div> : null}
                </div>
              ))}
              <div><button className="btn btn-secondary" type="button" disabled={rows.length >= 100} onClick={() => {
                const id = rowSequence.current++;
                setRows((old) => [...old, newRow(id)]);
              }}><Plus size={16} aria-hidden="true" /> {t("Add medication", "เพิ่มรายการยา")}</button></div>
            </>
          ) : null}
          {write.conflict && <MedicationConflict reloading={write.reloading} reload={() => void write.reload()} />}
          <Feedback status={write.conflict && write.status?.kind === "success" ? undefined : write.status} />
          <div><button className="btn btn-secondary" disabled={write.disabled} type="submit">{write.busy ? t("Saving…", "กำลังบันทึก…") : t("Save home medication review", "บันทึกการทบทวนยาที่ใช้อยู่")}</button></div>
        </form>
      ) : null}
    </section>
  );
}

export function MedicationEvidenceEditor() {
  const { t } = useEncounter();
  return <details className={`panel ${styles.medicationEditor}`}>
    <summary>{t("Update live medication evidence", "อัปเดตข้อมูลการใช้ยาปัจจุบัน")}</summary>
    <div className={styles.sharedEditors}>
      <AllergiesForm editable />
      <HomeMedsForm editable />
    </div>
  </details>;
}
