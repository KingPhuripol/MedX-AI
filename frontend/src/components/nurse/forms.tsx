"use client";

import { HeartPulse, MessageSquare, Plus, Trash2 } from "lucide-react";
import { useRef, useState, type FormEvent } from "react";
import { useEncounter } from "@/components/case-context";
import { errorMessage, type Schema } from "@/lib/api";
import styles from "./nurse.module.css";

type Translate = (en: string, th: string) => string;
type Status = { kind: "success" | "error"; text: string };

function useSave(t: Translate) {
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
      setStatus({ kind: "error", text: errorMessage(error, t) });
    } finally {
      active.current = false;
      setBusy(false);
    }
  }

  return { busy, status, submit, fail: (text: string) => setStatus({ kind: "error", text }) };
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

function allergyLabel(t: Translate, value: Schema<"AllergyStatus">) {
  if (value === "present") return t("Allergies reported", "มีประวัติแพ้ยา");
  if (value === "confirmed_none") return t("Confirmed no known allergies", "ยืนยันว่าไม่มีประวัติแพ้ยาที่ทราบ");
  return t("Unknown", "ไม่ทราบ");
}

export function AllergiesForm({ latest, editable }: { latest?: Schema<"AllergyHistory">; editable: boolean }) {
  const { t, saveItem } = useEncounter();
  const [assessment, setAssessment] = useState<Schema<"AllergyStatus">>(latest?.status ?? "unknown");
  const [names, setNames] = useState(latest?.allergens?.join("\n") ?? "");
  const write = useSave(t);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const allergens = assessment === "present" ? [...new Set(names.split("\n").map((name) => name.trim()).filter(Boolean))] : [];
    if (assessment === "present" && allergens.length === 0) {
      write.fail(t("Enter at least one reported allergen.", "ระบุชื่อยาที่แพ้อย่างน้อยหนึ่งรายการ"));
      return;
    }
    void write.submit(() => saveItem({ data_type: "AllergyHistory", status: assessment, allergens }),
      t("Allergy history saved.", "บันทึกประวัติแพ้ยาแล้ว"));
  }

  return (
    <section className="panel stack" aria-labelledby="allergy-title">
      <div className={styles.heading}><h2 id="allergy-title" tabIndex={-1}>{t("Medication allergies", "ประวัติแพ้ยา")}</h2></div>
      {latest ? <p className={styles.evidence}>{allergyLabel(t, latest.status)}{latest.allergens?.length ? ` (${latest.allergens.join(", ")})` : ""}</p>
        : !editable && <p className="muted">{t("No allergy assessment recorded.", "ยังไม่ได้บันทึกการประเมินประวัติแพ้ยา")}</p>}
      {editable ? (
        <form className="stack" onSubmit={submit}>
          <label className="field">
            <span>{t("Allergy assessment", "ผลการสอบถามประวัติแพ้ยา")}</span>
            <select value={assessment} onChange={(event) => setAssessment(event.target.value as Schema<"AllergyStatus">)}>
              {(["unknown", "confirmed_none", "present"] as const).map((value) => <option value={value} key={value}>{allergyLabel(t, value)}</option>)}
            </select>
          </label>
          {assessment === "present" ? (
            <label className="field"><span>{t("Allergen names (one per line)", "ชื่อยาที่แพ้ (หนึ่งรายการต่อบรรทัด)")}</span>
              <textarea value={names} onChange={(event) => setNames(event.target.value)} rows={3} required />
            </label>
          ) : null}
          <Feedback status={write.status} />
          <div><button className="btn btn-secondary" disabled={write.busy} type="submit">{write.busy ? t("Saving…", "กำลังบันทึก…") : t("Save allergy history", "บันทึกประวัติแพ้ยา")}</button></div>
        </form>
      ) : null}
    </section>
  );
}

type HomeRow = { id: number; medicine: Schema<"MedicationEntry">; use: Schema<"HomeMedicationUse">; expected: boolean };

function homeUseLabel(t: Translate, use: Schema<"HomeMedicationUse">) {
  switch (use) {
    case "taking": return t("Taking", "ใช้อยู่");
    case "on_hold": return t("On hold", "พักการใช้");
    case "stopped": return t("Stopped", "หยุดใช้แล้ว");
    case "unsure": return t("Unsure", "ไม่แน่ใจ");
  }
}

const newRow = (id: number): HomeRow => ({ id, medicine: { name: "" }, use: "unsure", expected: false });

export function HomeMedsForm({ latest, editable }: { latest?: Schema<"HomeMedicationReview">; editable: boolean }) {
  const { t, saveItem } = useEncounter();
  const rowSequence = useRef((latest?.entries.length ?? 0) + 1);
  const [listed, setListed] = useState(!latest || latest.entries.length > 0);
  const [rows, setRows] = useState<HomeRow[]>(() => latest?.entries.length ? latest.entries.map((entry, index) => ({
    id: index, medicine: entry.medication, use: entry.current_use, expected: entry.expected_order ?? false,
  })) : [newRow(0)]);
  const write = useSave(t);

  function update(id: number, change: (row: HomeRow) => HomeRow) {
    setRows((old) => old.map((row) => row.id === id ? change(row) : row));
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (listed && rows.some((row) => !row.medicine.name.trim())) {
      write.fail(t("Enter a medication name in each row.", "ระบุชื่อยาทุกรายการ"));
      return;
    }
    const entries = listed ? rows.map(({ medicine, use, expected }) => ({
      medication: { ...medicine, name: medicine.name.trim() },
      current_use: use,
      expected_order: use === "taking" && expected,
    })) : [];
    void write.submit(() => saveItem({ data_type: "HomeMedicationReview", entries }),
      t("Home medication review saved.", "บันทึกการทบทวนยาที่ใช้อยู่แล้ว"));
  }

  return (
    <section className="panel stack" aria-labelledby="home-meds-title">
      <div className={styles.heading}><h2 id="home-meds-title">{t("Home medications", "ยาที่ใช้ก่อนมารับบริการ")}</h2></div>
      {latest ? (latest.entries.length ? <ul>
        {latest.entries.map(({ medication, current_use }, index) => <li key={`${medication.name}-${index}`}>{medication.name} ({homeUseLabel(t, current_use)})</li>)}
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
              {rows.map(({ id, medicine, use, expected }) => (
                <div key={id} className={`${styles.formRow} stack`}>
                  <label className="field">
                    <span>{t("Medication name", "ชื่อยา")}</span>
                    <input value={medicine.name} required onChange={(event) => update(id, (row) => ({ ...row, medicine: {
                      ...row.medicine, name: event.target.value,
                    } }))} />
                  </label>
                  <label className="field">
                    <span>{t("Current use", "สถานะการใช้ยา")}</span>
                    <select value={use} onChange={(event) => update(id, (row) => ({
                      ...row, use: event.target.value as Schema<"HomeMedicationUse">, expected: event.target.value === "taking" && row.expected,
                    }))}>
                      {(["taking", "on_hold", "stopped", "unsure"] as const).map((value) => <option value={value} key={value}>{homeUseLabel(t, value)}</option>)}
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
          <Feedback status={write.status} />
          <div><button className="btn btn-secondary" disabled={write.busy} type="submit">{write.busy ? t("Saving…", "กำลังบันทึก…") : t("Save home medication review", "บันทึกการทบทวนยาที่ใช้อยู่")}</button></div>
        </form>
      ) : null}
    </section>
  );
}
