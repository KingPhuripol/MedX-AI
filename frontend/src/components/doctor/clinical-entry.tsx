"use client";

import { FileImage, FlaskConical, NotebookPen, Plus, Trash2 } from "lucide-react";
import { useRef, useState } from "react";
import type { FormEvent } from "react";

import { useEncounter } from "@/components/case-context";
import { api, errorMessage, type Schema } from "@/lib/api";

import styles from "./doctor.module.css";

type Entry = "note" | "lab" | "image";
type LabDraft = { id: number; name: string; value: string; unit: string; flag: Schema<"LabFlag"> | "" };
const blankLab = (id: number): LabDraft => ({ id, name: "", value: "", unit: "", flag: "" });

export function ClinicalEntry() {
  const { patient, saveItem, t } = useEncounter();
  const [entry, setEntry] = useState<Entry>("note");
  const [note, setNote] = useState("");
  const [language, setLanguage] = useState<"en" | "th">(() => t("en", "th") === "th" ? "th" : "en");
  const [labs, setLabs] = useState([blankLab(0)]);
  const nextLabId = useRef(1);
  const [reportedAt, setReportedAt] = useState("");
  const lastAutomaticReport = useRef<{ form: string; time: string } | null>(null);
  const [file, setFile] = useState<File | null>(null);
  const [view, setView] = useState<Schema<"CXRView"> | "">("");
  const [fileFieldKey, setFileFieldKey] = useState(0);
  const [phase, setPhase] = useState<"uploading" | "saving" | null>(null);
  const lock = useRef(false);
  const [saved, setSaved] = useState<{ entry: Entry; graph?: string | null } | null>(null);
  const [error, setError] = useState("");
  const errorRef = useRef<HTMLParagraphElement>(null);

  const options = [
    { id: "note" as const, label: t("Clinical note", "บันทึกการตรวจ"), icon: NotebookPen },
    { id: "lab" as const, label: t("Lab result", "ผลตรวจห้องปฏิบัติการ"), icon: FlaskConical },
    { id: "image" as const, label: t("Chest X-ray", "เอกซเรย์ทรวงอก"), icon: FileImage },
  ];
  const flags: [Schema<"LabFlag">, string][] = [
    ["normal", t("Normal", "ปกติ")], ["low", t("Low", "ต่ำ")], ["high", t("High", "สูง")],
    ["critical", t("Critical", "วิกฤต")], ["abnormal", t("Abnormal", "ผิดปกติ")],
  ];

  function selectEntry(tab: Entry) {
    setEntry(tab);
    setError("");
    setSaved(null);
  }

  function editLab(id: number, update: Partial<LabDraft>) {
    setLabs((current) => current.map((row) => row.id === id ? { ...row, ...update } : row));
  }

  function reportError(message: string) {
    setError(message);
    requestAnimationFrame(() => errorRef.current?.focus());
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (lock.current) return;
    lock.current = true;
    setError("");
    setSaved(null);
    setPhase("saving");
    try {
      if (entry === "note" && note.trim()) {
        const result = await saveItem({ data_type: "ClinicalText", kind: "clinical_note", language, text: note.trim() });
        setSaved({ entry, graph: result.graph_id });
        setNote("");
      } else if (entry === "lab" && labs.every((row) => row.name.trim() && row.value.trim())) {
        const snapshot = JSON.stringify(labs);
        const existing = lastAutomaticReport.current;
        const time = reportedAt || (existing?.form === snapshot ? existing.time : new Date().toISOString());
        if (!reportedAt) lastAutomaticReport.current = { form: snapshot, time };
        const reported = new Date(time);
        if (Number.isNaN(reported.getTime()) || reported.getTime() > Date.now()) {
          reportError(t("Enter a report time at or before the current time.", "ระบุเวลารายงานผลที่ไม่เกินเวลาปัจจุบัน"));
          return;
        }
        const result = await saveItem({ data_type: "LabSeries", results: labs.map((row) => {
          const value = Number(row.value);
          return {
            name: row.name.trim(),
            ...(Number.isFinite(value) ? { value } : { value_text: row.value.trim() }),
            unit: row.unit.trim() || null,
            flag: row.flag || null,
            reported_at: reported.toISOString(),
          };
        }) });
        setSaved({ entry, graph: result.graph_id });
        setLabs([blankLab(nextLabId.current++)]);
        setReportedAt("");
        lastAutomaticReport.current = null;
      } else if (entry === "image" && file) {
        if (!["image/png", "image/jpeg"].includes(file.type)) {
          reportError(t("Choose a PNG or JPEG X-ray image.", "เลือกภาพเอกซเรย์ PNG หรือ JPEG"));
          return;
        }
        setPhase("uploading");
        const form = new FormData();
        form.append("file", file);
        const attachment = await api.post<Schema<"FileRef">>(`/patients/${encodeURIComponent(patient.patient_id)}/files`, form);
        setPhase("saving");
        const result = await saveItem({ data_type: "CXRImage", file: attachment, format: file.type === "image/png" ? "png" : "jpeg", view: view || null });
        setSaved({ entry, graph: result.graph_id });
        setFile(null);
        setView("");
        setFileFieldKey((current) => current + 1);
      }
    } catch (problem) {
      reportError(errorMessage(problem, t));
    } finally {
      lock.current = false;
      setPhase(null);
    }
  }

  const enabled = entry === "note" ? !!note.trim()
    : entry === "lab" ? labs.every((row) => row.name.trim() && row.value.trim())
      : !!file;

  return (
    <section className="panel stack" aria-labelledby="doctor-clinical-entry">
      <div className="panel-header"><h3 id="doctor-clinical-entry">{t("Record clinical evidence", "บันทึกข้อมูลการตรวจ")}</h3></div>
      <div className={styles.tabs} role="group" aria-label={t("Evidence type", "ประเภทข้อมูล") }>
        {options.map(({ id, label, icon: Icon }) => (
          <button key={id} type="button" className={`${styles.tab} ${entry === id ? styles.activeTab : ""}`}
            aria-pressed={entry === id} disabled={!!phase} onClick={() => selectEntry(id)}>
            <Icon size={17} aria-hidden />{label}
          </button>
        ))}
      </div>
      <form className="stack" onSubmit={submit}>
        <fieldset disabled={!!phase} className={styles.fieldset}>
          {entry === "note" && (
            <>
              <label className="field"><span>{t("Assessment or clinical note", "การประเมินหรือบันทึกการตรวจ")}</span>
                <textarea required rows={4} value={note} onChange={(event) => setNote(event.target.value)} />
              </label>
              <label className={`field ${styles.compactField}`}><span>{t("Note language", "ภาษาที่ใช้ในบันทึก")}</span>
                <select value={language} onChange={(event) => setLanguage(event.target.value === "en" ? "en" : "th")}>
                  <option value="th">ไทย</option><option value="en">English</option>
                </select>
              </label>
            </>
          )}
          {entry === "lab" && (
            <>
              {labs.map((row, index) => (
                <section key={row.id} className={styles.medicineEditor} aria-label={`${t("Result", "ผลตรวจ")} ${index + 1}`}>
                  <div className={styles.sectionHeading}><h4>{t("Result", "ผลตรวจ")} {index + 1}</h4>
                    {labs.length > 1 && <button type="button" className="btn btn-secondary" aria-label={`${t("Remove result", "ลบผลตรวจ")} ${index + 1}`}
                      onClick={() => setLabs((current) => current.filter((lab) => lab.id !== row.id))}><Trash2 size={15} aria-hidden />{t("Remove", "ลบ")}</button>}
                  </div>
                  <div className="form-grid">
                    <label className="field"><span>{t("Test name", "ชื่อการตรวจ")}</span><input required value={row.name} onChange={(event) => editLab(row.id, { name: event.target.value })} /></label>
                    <label className="field"><span>{t("Result value or text", "ค่าหรือข้อความผลตรวจ")}</span><input required value={row.value} onChange={(event) => editLab(row.id, { value: event.target.value })} /></label>
                    <label className="field"><span>{t("Unit", "หน่วย")}</span><input value={row.unit} onChange={(event) => editLab(row.id, { unit: event.target.value })} /></label>
                    <label className="field"><span>{t("Lab flag", "สถานะผลตรวจ")}</span>
                      <select value={row.flag} onChange={(event) => editLab(row.id, { flag: event.target.value as LabDraft["flag"] })}>
                        <option value="">{t("Not specified", "ไม่ได้ระบุ")}</option>
                        {flags.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                      </select>
                    </label>
                  </div>
                </section>
              ))}
              <button type="button" className={`btn btn-secondary ${styles.start}`} onClick={() => {
                const id = nextLabId.current++;
                setLabs((current) => [...current, blankLab(id)]);
              }}><Plus size={17} aria-hidden />{t("Add result", "เพิ่มผลตรวจ")}</button>
              <label className={`field ${styles.compactField}`}><span>{t("Reported at", "เวลารายงานผล")}</span>
                <input type="datetime-local" value={reportedAt} onChange={(event) => setReportedAt(event.target.value)} />
                <span className="muted">{t("Leave blank to use the current time.", "เว้นว่างเพื่อใช้เวลาปัจจุบัน")}</span>
              </label>
            </>
          )}
          {entry === "image" && (
            <div className="form-grid">
              <label className="field"><span>{t("Chest X-ray image", "ภาพเอกซเรย์ทรวงอก")}</span>
                <input key={fileFieldKey} type="file" accept="image/png,image/jpeg" onChange={(event) => setFile(event.target.files?.[0] ?? null)} />
                <span className="muted">{file?.name ?? "PNG / JPEG"}</span>
              </label>
              <label className="field"><span>{t("Projection", "ท่าถ่ายภาพ")}</span>
                <select value={view} onChange={(event) => setView(event.target.value as typeof view)}>
                  <option value="">{t("Not specified", "ไม่ได้ระบุ")}</option>
                  <option value="PA">PA</option><option value="AP">AP</option>
                  <option value="LATERAL">{t("Lateral", "ด้านข้าง")}</option>
                  <option value="OTHER">{t("Other", "อื่น ๆ")}</option>
                </select>
              </label>
            </div>
          )}
        </fieldset>
        {error && <p className="notice notice-error" role="alert" ref={errorRef} tabIndex={-1}>{error}</p>}
        {saved && (
          <p className={styles.success} role="status">
            {saved.entry === "note" ? t("Clinical note saved.", "บันทึกข้อมูลการตรวจแล้ว")
              : saved.entry === "lab" ? t("Lab results saved.", "บันทึกผลตรวจแล้ว") : t("Chest X-ray attached.", "แนบภาพเอกซเรย์แล้ว")}
            {saved.graph && <> {t("Review processing has started.", "เริ่มประมวลผลเพื่อการตรวจทานแล้ว")}</>}
          </p>
        )}
        {phase && <p className="muted" role="status">{phase === "uploading" ? t("Uploading X-ray image…", "กำลังอัปโหลดภาพเอกซเรย์…") : t("Saving clinical evidence…", "กำลังบันทึกข้อมูลการตรวจ…")}</p>}
        <button type="submit" className={`btn btn-primary ${styles.start}`} disabled={!enabled || !!phase}>
          {entry === "note" ? t("Save clinical note", "บันทึกการตรวจ")
            : entry === "lab" ? t("Save lab results", "บันทึกผลตรวจ") : t("Attach chest X-ray", "แนบภาพเอกซเรย์")}
        </button>
      </form>
    </section>
  );
}
