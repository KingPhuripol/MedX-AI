"use client";

import { ClipboardList, Plus, Search, ShieldCheck, Trash2 } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";

import { useEncounter } from "@/components/case-context";
import { api, errorMessage, type Schema, type Translate } from "@/lib/api";

import styles from "./doctor.module.css";

type Medication = Schema<"MedicationEntry">;
type Batch = Schema<"MedicationList">;
type SavedItem = Schema<"ItemCreated">;
type ProductMatches = Schema<"TMTProductMatches">;
type DraftReport = Schema<"FestScreeningReport">;
type Line = { id: number; medication: Medication; dose: string };
type Submission = { itemId: string; entries: Medication[] };

function createLine(id: number, medication: Medication = { name: "" }): Line {
  return { id, medication, dose: medication.dose_value?.toString() ?? "" };
}

function asMedication(line: Line): Medication {
  const { medication, dose } = line;
  return {
    ...medication,
    name: medication.name.trim(),
    dose_value: dose.length ? Number(dose) : null,
    dose_unit: medication.dose_unit?.trim() || null,
    route: medication.route?.trim() || null,
    frequency: medication.frequency?.trim() || null,
  };
}

function medicationDetails(medication: Medication) {
  return [
    medication.label_strength,
    medication.dosage_form,
    medication.dose_value == null ? medication.dose_unit : `${medication.dose_value} ${medication.dose_unit ?? ""}`.trim(),
    medication.route,
    medication.frequency,
  ].filter(Boolean).join(" · ");
}

export function MedicationLines({ entries }: { entries: Medication[] }) {
  return (
    <ul className={styles.medicationLines}>
      {entries.map((medication, index) => (
        <li key={`${medication.code ?? medication.name}-${index}`}>
          <strong>{medication.name}</strong>
          {medicationDetails(medication) && <span className="muted">{medicationDetails(medication)}</span>}
        </li>
      ))}
    </ul>
  );
}

export function RevisionComparison({ before, after, t }: { before: Medication[]; after: Medication[]; t: Translate }) {
  return (
    <div className={styles.comparison}>
      <div><h4>{t("Previous batch", "รายการยาชุดก่อนหน้า")}</h4><MedicationLines entries={before} /></div>
      <div><h4>{t("Replacement batch", "รายการยาชุดทดแทน")}</h4><MedicationLines entries={after} /></div>
    </div>
  );
}

function MedicineEditor({ line, index, change, remove, t }: {
  line: Line;
  index: number;
  change: (line: Line) => void;
  remove?: () => void;
  t: Translate;
}) {
  const [results, setResults] = useState<ProductMatches | null>(null);
  const [searchError, setSearchError] = useState("");
  const [searching, setSearching] = useState(false);
  const searchVersion = useRef(0);
  const { medication } = line;

  function changeName(name: string) {
    searchVersion.current += 1;
    setSearching(false);
    setResults(null);
    setSearchError("");
    change({
      ...line,
      medication: {
        ...medication,
        name,
        code: null,
        code_system: null,
        tmt_release: null,
        generic_name: null,
        label_strength: null,
        dosage_form: null,
      },
    });
  }

  async function lookup() {
    const name = medication.name.trim();
    if (!name) return;
    const version = ++searchVersion.current;
    setSearching(true);
    setSearchError("");
    setResults(null);
    try {
      const data = await api.get<ProductMatches>(`/medications/catalogue?q=${encodeURIComponent(name)}`);
      if (version === searchVersion.current) setResults(data);
    } catch {
      if (version === searchVersion.current) {
        setSearchError(t(
          "The catalogue could not be searched. You can retry or keep the documented name as written.",
          "ไม่สามารถค้นหาบัญชียาได้ ลองค้นหาอีกครั้งหรือใช้ชื่อยาตามที่บันทึกไว้",
        ));
      }
    } finally {
      if (version === searchVersion.current) setSearching(false);
    }
  }

  return (
    <section className={styles.medicineEditor} aria-label={`${t("Medication", "ยา")} ${index + 1}`}>
      <div className={styles.sectionHeading}>
        <h4>{t("Medication", "ยา")} {index + 1}</h4>
        {remove && <button type="button" className="btn btn-secondary" aria-label={`${t("Remove medication", "ลบยา")} ${index + 1}`} onClick={remove}><Trash2 size={15} aria-hidden />{t("Remove", "ลบ")}</button>}
      </div>
      <div className={styles.searchRow}>
        <label className="field">
          <span>{t("Medication name", "ชื่อยา")}</span>
          <input required maxLength={120} value={medication.name} onChange={(event) => changeName(event.target.value)} />
        </label>
        <button type="button" className="btn btn-secondary" disabled={!medication.name.trim() || searching} onClick={lookup}>
          <Search size={16} aria-hidden />{searching ? t("Searching…", "กำลังค้นหา…") : t("Search TMT", "ค้นหา TMT")}
        </button>
      </div>
      {searchError && <p className="notice" role="status">{searchError}</p>}
      {results?.products.length === 0 && <p className="muted" role="status">{t("No matching products. Try a generic name or TPU code.", "ไม่พบรายการที่ตรงกัน ลองใช้ชื่อสามัญหรือรหัส TPU")}</p>}
      {results && results.products.length > 0 && (
        <ul className={styles.productResults} aria-label={t("Matching TMT products", "รายการยาที่พบใน TMT")}>
          {results.products.map((product) => (
            <li key={product.tpu}>
              <button type="button" className={styles.productButton} onClick={() => {
                change({ ...line, medication: {
                  ...medication,
                  name: product.label,
                  generic_name: product.generic_name || null,
                  code: product.tpu,
                  code_system: "tmt",
                  tmt_release: results.tmt_release,
                  label_strength: product.strength || null,
                  dosage_form: product.form || null,
                } });
                setResults(null);
              }}>
                <strong>{product.label}</strong>
                <span className="muted">{[product.tpu, product.strength, product.form].filter(Boolean).join(" · ")}</span>
              </button>
            </li>
          ))}
        </ul>
      )}
      {medication.code_system === "tmt" && medication.code && (
        <p className={styles.catalogueTag}><span className="badge">TMT {medication.code}</span>{medication.label_strength}<span>{medication.dosage_form}</span></p>
      )}
      <div className={styles.medicationFields}>
        <label className="field"><span>{t("Dose", "ขนาดยา")}</span><input type="number" step="any" min="0" value={line.dose} onChange={(event) => change({ ...line, dose: event.target.value })} /></label>
        <label className="field"><span>{t("Dose unit", "หน่วยขนาดยา")}</span><input value={medication.dose_unit ?? ""} onChange={(event) => change({ ...line, medication: { ...medication, dose_unit: event.target.value } })} /></label>
        <label className="field"><span>{t("Route", "วิธีให้ยา")}</span><input value={medication.route ?? ""} onChange={(event) => change({ ...line, medication: { ...medication, route: event.target.value } })} /></label>
        <label className="field"><span>{t("Frequency", "ความถี่")}</span><input value={medication.frequency ?? ""} onChange={(event) => change({ ...line, medication: { ...medication, frequency: event.target.value } })} /></label>
      </div>
    </section>
  );
}

function ScreeningPreview({ report, t }: { report: DraftReport; t: Translate }) {
  const names = new Map(report.rows.map((row) => [row.row_id, row.medication.name]));
  const statusLabel = {
    potential: t("Potential concern", "อาจมีข้อกังวล"),
    lookup_complete: t("Lookup complete within covered sources", "ค้นหาครบภายในแหล่งข้อมูลที่ครอบคลุม"),
    partial: t("Partial coverage", "ครอบคลุมบางส่วน"),
    unassessed: t("Unassessed", "ยังไม่ได้ประเมิน"),
  };

  return (
    <section className={styles.screening} aria-label={t("Draft screening result", "ผลคัดกรองฉบับร่าง")}>
      <h4>{t("Draft screening results", "ผลคัดกรองฉบับร่าง")}</h4>
      {report.unavailable_reason && <p className="notice">{report.unavailable_reason}</p>}
      {report.pairs.length === 0 && !report.unavailable_reason && <p className="muted">{t("No medication pairs were assessed.", "ไม่มีคู่ยาที่ได้รับการประเมิน")}</p>}
      <ul className={styles.medicationLines}>
        {report.pairs.map((pair) => (
          <li key={pair.row_ids.join(":")}>
            <strong>{pair.row_ids.map((id) => names.get(id) ?? id).join(" / ")}</strong>
            <span className="muted">{statusLabel[pair.status]}</span>
            {pair.reasons.map((reason, index) => <span key={index}>{reason}</span>)}
            {pair.interactions.map((finding, index) => (
              <span key={`${finding.rule_id}-${index}`}>FEST {[finding.relevance, finding.consequence, finding.condition].filter(Boolean).join(" · ")}</span>
            ))}
            {pair.ddinter?.interactions.map((finding, index) => (
              <span key={`${finding.drug_ids.join("-")}-${index}`}>DDInter {finding.drug_names.join(" / ")} · {finding.severity}</span>
            ))}
          </li>
        ))}
      </ul>
    </section>
  );
}

export function PrescriptionForm({ original, onSaved, onCancel, disabled = false }: {
  original?: Batch;
  onSaved: (saved: SavedItem, replaces?: string) => void;
  onCancel: () => void;
  disabled?: boolean;
}) {
  const { t, saveItem } = useEncounter();
  const [rows, setRows] = useState<Line[]>(() => original?.entries?.length
    ? original.entries.map((medication, id) => createLine(id, medication))
    : [createLine(0)]);
  const nextRowId = useRef(rows.length);
  const [submission, setSubmission] = useState<Submission | null>(null);
  const [saving, setSaving] = useState(false);
  const submitLock = useRef(false);
  const previousSubmission = useRef<{ draft: string; itemId: string } | null>(null);
  const draftForm = useRef<HTMLFormElement>(null);
  const confirmationHeading = useRef<HTMLHeadingElement>(null);
  const reviewButton = useRef<HTMLButtonElement>(null);
  const restoreDraftFocus = useRef(false);
  const [error, setError] = useState("");
  const errorRef = useRef<HTMLParagraphElement>(null);
  const [screening, setScreening] = useState(false);
  const [screened, setScreened] = useState<{ draft: string; report?: DraftReport; error?: string } | null>(null);
  const prepared = rows.map(asMedication);
  const snapshot = JSON.stringify(prepared);
  const selected = prepared.filter((medication) => medication.code_system === "tmt" && medication.code && medication.tmt_release);
  const usable = prepared.every((medication) => medication.name && (
    medication.dose_value == null || (Number.isFinite(medication.dose_value) && medication.dose_value >= 0)
  ));

  useEffect(() => {
    if (submission) {
      confirmationHeading.current?.focus();
    } else if (restoreDraftFocus.current) {
      restoreDraftFocus.current = false;
      const target = reviewButton.current?.disabled ? draftForm.current?.querySelector<HTMLInputElement>("input:not(:disabled)") : reviewButton.current;
      target?.focus();
    }
  }, [submission]);

  function openConfirmation(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!usable || submission || disabled) return;
    setError("");
    const prior = previousSubmission.current;
    const itemId = prior?.draft === snapshot ? prior.itemId : `order-${crypto.randomUUID()}`;
    previousSubmission.current = { draft: snapshot, itemId };
    setSubmission({ itemId, entries: prepared });
  }

  async function submit() {
    if (!submission || submitLock.current || disabled) return;
    submitLock.current = true;
    setSaving(true);
    setError("");
    try {
      const saved = await saveItem({
        item_id: submission.itemId,
        data_type: "MedicationList",
        list_kind: "new_order",
        entries: submission.entries,
        ...(original ? { supersedes_item_id: original.item_id } : {}),
      });
      onSaved(saved, original?.item_id);
    } catch (problem) {
      setError(errorMessage(problem, t));
      requestAnimationFrame(() => errorRef.current?.focus());
    } finally {
      submitLock.current = false;
      setSaving(false);
    }
  }

  async function screenDraft() {
    if (screening || selected.length < 2 || selected.length > 100) return;
    setScreening(true);
    setScreened(null);
    try {
      const report = await api.post<DraftReport>("/medications/screen", {
        rows: selected.map((medication, index) => ({ row_id: `draft-${index + 1}`, medication })),
      });
      setScreened({ draft: snapshot, report });
    } catch {
      setScreened({ draft: snapshot, error: t("Draft screening is unavailable. No result was recorded.", "ไม่สามารถคัดกรองฉบับร่างได้ ยังไม่มีการบันทึกผล") });
    } finally {
      setScreening(false);
    }
  }

  const report = screened?.draft === snapshot ? screened.report : undefined;
  const screeningError = screened?.draft === snapshot ? screened.error : undefined;

  return (
    <form ref={draftForm} className="stack" onSubmit={openConfirmation}>
      {disabled && <p className="notice" role="status">{t("This draft is paused because the visit changed. Review the current work before submitting.", "พักฉบับร่างนี้ไว้เนื่องจากข้อมูลเปลี่ยนแปลง โปรดตรวจสอบงานปัจจุบันก่อนส่ง")}</p>}
      {submission ? (
        <section className={`${styles.confirmation} ${styles.prescriptionReview}`} aria-label={t("Confirm prescription submission", "ยืนยันการส่งใบสั่งยา")}>
          <div className={styles.sectionHeading}>
            <h4 ref={confirmationHeading} tabIndex={-1}>{original ? t("Confirm replacement", "ยืนยันรายการยาทดแทน") : t("Confirm new prescription", "ยืนยันใบสั่งยาใหม่")}</h4>
            <ClipboardList size={19} aria-hidden />
          </div>
          <p>{t("Saving this batch starts a new screening for pharmacy review.", "การบันทึกรายการยาชุดนี้จะเริ่มการคัดกรองใหม่เพื่อให้เภสัชกรตรวจสอบ")}</p>
          {original ? <RevisionComparison before={original.entries ?? []} after={submission.entries} t={t} /> : <MedicationLines entries={submission.entries} />}
          {error && <p className="notice notice-error" role="alert" ref={errorRef} tabIndex={-1}>{error}</p>}
          <footer className={styles.prescriptionActions}>
            <button type="button" className="btn btn-secondary" disabled={saving} onClick={() => {
              restoreDraftFocus.current = true;
              setSubmission(null);
            }}>{t("Back to draft", "กลับไปแก้ไข")}</button>
            <button type="button" className="btn btn-primary" disabled={saving || disabled} onClick={submit}>
              {saving ? t("Saving…", "กำลังบันทึก…") : original ? t("Save replacement", "บันทึกรายการทดแทน") : t("Save prescription", "บันทึกใบสั่งยา")}
            </button>
          </footer>
        </section>
      ) : (
        <>
          {rows.map((line, index) => (
            <MedicineEditor key={line.id} line={line} index={index} t={t}
              change={(updated) => setRows((current) => current.map((entry) => entry.id === updated.id ? updated : entry))}
              remove={rows.length > 1 ? () => setRows((current) => current.filter((entry) => entry.id !== line.id)) : undefined}
            />
          ))}
          <button type="button" className={`btn btn-secondary ${styles.start}`} onClick={() => {
            const id = nextRowId.current++;
            setRows((current) => [...current, createLine(id)]);
          }}><Plus size={17} aria-hidden />{t("Add medication", "เพิ่มยา")}</button>
          <div className={styles.screening}>
            <div className={styles.sectionHeading}>
              <h4>{t("Optional draft screening", "คัดกรองฉบับร่าง (ทางเลือก)")}</h4>
              <ShieldCheck size={18} aria-hidden />
            </div>
            <p className="muted">{t(
              "Select at least two TMT products to check pairs in this draft. Pharmacy reviews the saved batch with the encounter evidence.",
              "เลือกยาในบัญชี TMT อย่างน้อยสองรายการเพื่อตรวจคู่ยาในฉบับร่าง เภสัชกรจะตรวจสอบรายการที่บันทึกพร้อมข้อมูลการรักษา",
            )}</p>
            <button type="button" className="btn btn-secondary" disabled={selected.length < 2 || selected.length > 100 || screening} onClick={screenDraft}>
              {screening ? t("Checking…", "กำลังตรวจสอบ…") : t("Screen selected products", "คัดกรองยาที่เลือก")}
            </button>
            {selected.length > 100 && <p className="muted">{t("A draft check supports up to 100 selected products.", "คัดกรองฉบับร่างได้สูงสุด 100 รายการ")}</p>}
          </div>
          {screeningError && <p className="notice" role="status">{screeningError}</p>}
          {report && <ScreeningPreview report={report} t={t} />}
          <footer className={styles.prescriptionActions}>
            <button type="button" className="btn btn-secondary" onClick={onCancel}>{t("Cancel draft", "ยกเลิกฉบับร่าง")}</button>
            <button ref={reviewButton} type="submit" className="btn btn-primary" disabled={!usable || disabled}>{t("Review draft", "ตรวจทานฉบับร่าง")}</button>
          </footer>
        </>
      )}
    </form>
  );
}
