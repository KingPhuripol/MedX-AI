"use client";

import { ClipboardList, Plus, ShieldCheck, TriangleAlert, Trash2 } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import type { FormEvent } from "react";

import { useEncounter } from "@/components/case-context";
import { MedicationLookup } from "@/components/medication-lookup";
import { useLocale } from "@/components/providers";
import { api, errorMessage, type Schema, type Translate } from "@/lib/api";
import { festRelevance } from "@/lib/fest";
import { allergenDetail, allergyEvidence, allergySeverityLabel, latestVisitMedicationEvidence, medicationLineDetails } from "@/lib/medication-evidence";

import styles from "./doctor.module.css";

type Medication = Schema<"MedicationEntry">;
type Batch = Schema<"MedicationList">;
type SavedItem = Schema<"ItemCreated">;
type DraftReport = Schema<"FestScreeningReport">;
type AllergyIssue = Schema<"MedicationIssue">;
type Pair = Schema<"ScreenedMedicationPair">;
type RecordedAllergy = { name: string; detail?: string };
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
    dose_value: dose.trim() ? Number(dose) : null,
    dose_unit: medication.dose_unit?.trim() || null,
    route: medication.route?.trim() || null,
    frequency: medication.frequency?.trim() || null,
  };
}

export function MedicationLines({ entries }: { entries: Medication[] }) {
  const { t } = useLocale();
  return (
    <ul className={styles.medicationLines}>
      {entries.map((medication, index) => {
        const details = medicationLineDetails(medication, t);
        return (
          <li key={`${medication.code ?? medication.name}-${index}`}>
            <strong>{medication.name}</strong>
            {details && <span className="muted">{details}</span>}
          </li>
        );
      })}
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
  const { medication } = line;

  return (
    <section className={styles.medicineEditor} aria-label={`${t("Medication", "ยา")} ${index + 1}`}>
      <div className={styles.sectionHeading}>
        <h4>{t("Medication", "ยา")} {index + 1}</h4>
        {remove && <button type="button" className="btn btn-secondary" aria-label={`${t("Remove medication", "ลบยา")} ${index + 1}`} onClick={remove}><Trash2 size={15} aria-hidden />{t("Remove", "ลบ")}</button>}
      </div>
      <MedicationLookup medication={medication} onRename={(name) => {
        change({ ...line, medication: {
          ...medication, name, code: null, code_system: null, tmt_release: null,
          generic_name: null, label_strength: null, dosage_form: null,
        } });
      }} onSelect={(product) => change(product.code === medication.code ? { ...line, medication: { ...medication, ...product } }
        // A different product: the old dose belonged to the old drug, so clear it rather than carry it over.
        : { ...line, dose: "", medication: { ...medication, ...product, dose_unit: null } })} />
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
              <span key={`${finding.rule_id}-${index}`} title={finding.relevance}>FEST {[festRelevance(finding.relevance, t), finding.consequence, finding.condition].filter(Boolean).join(" · ")}</span>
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

/** Possible allergy conflicts in the draft, from the same TMT rules pharmacy screening runs after saving. */
function AllergyWarnings({ issues, recorded, t }: { issues: AllergyIssue[]; recorded: RecordedAllergy[]; t: Translate }) {
  const conflicts = issues.filter((issue) => issue.issue_type === "allergy_conflict");
  const unchecked = issues.filter((issue) => issue.issue_type !== "allergy_conflict");
  return <>
    {conflicts.length > 0 && <section className="notice notice-error" role="alert" aria-label={t("Possible allergy conflict", "อาจแพ้ยา")}>
      <TriangleAlert size={18} aria-hidden />
      <div>
        <strong>{t("Possible allergy conflict with the recorded allergy history", "ยาที่เลือกอาจขัดกับประวัติแพ้ยาของผู้ป่วย")}</strong>
        <ul>{conflicts.map((issue, index) => <li key={`${issue.rule_id}-${index}`}>
          <strong>{issue.drugs.map((drug) => drug.generic_name || drug.name).join(", ")}</strong>
          {" · "}{t(issue.explanation ?? "Same drug or class as a recorded allergy.", "เป็นยาหรืออยู่ในกลุ่มเดียวกับยาที่ผู้ป่วยแพ้")}
        </li>)}</ul>
        {recorded.length > 0 && <p>{t("Recorded allergies", "ประวัติแพ้ยาที่บันทึกไว้")}: {recorded.map((allergy) => allergy.detail ? `${allergy.name} (${allergy.detail})` : allergy.name).join(", ")}</p>}
      </div>
    </section>}
    {unchecked.length > 0 && <p className="notice" role="status">{t(
      "Some medicines could not be checked against the allergy history. Check them by hand.",
      "ยาบางรายการตรวจกับประวัติแพ้ยาไม่ได้ โปรดตรวจสอบเอง",
    )}</p>}
  </>;
}

/** Interactions FEST or DDInter list for a draft medicine, with another draft medicine or one the patient takes. */
function InteractionWarnings({ pairs, names, t }: { pairs: Pair[]; names: Map<string, string>; t: Translate }) {
  if (!pairs.length) return null;
  return <section className="notice notice-error" role="alert" aria-label={t("Possible drug interaction", "อาจมีอันตรกิริยาระหว่างยา")}>
    <TriangleAlert size={18} aria-hidden />
    <div>
      <strong>{t("Possible drug interaction", "อาจมีอันตรกิริยาระหว่างยา")}</strong>
      <ul>{pairs.map((pair) => <li key={pair.row_ids.join(":")}>
        <strong>{pair.row_ids.map((id) => names.get(id) ?? id).join(" + ")}</strong>
        {pair.interactions.map((finding, index) => <span key={`f-${index}`}> · FEST {festRelevance(finding.relevance, t)}</span>)}
        {pair.ddinter?.interactions.map((finding, index) => <span key={`d-${index}`}> · DDInter {finding.severity}</span>)}
      </li>)}</ul>
    </div>
  </section>;
}

export function PrescriptionForm({ original, onSaved, onCancel, disabled = false }: {
  original?: Batch;
  onSaved: (saved: SavedItem, replaces?: string) => void;
  onCancel: () => void;
  disabled?: boolean;
}) {
  const { t, saveItem, timeline, workflow } = useEncounter();
  const allergens = useMemo(() => {
    const { latest, carried } = allergyEvidence(timeline);
    return [...new Set([...latest, ...carried].filter((item) => item.status === "present").flatMap((item) => item.allergens))];
  }, [timeline]);
  const recordedAllergies = useMemo<RecordedAllergy[]>(() => {
    const { latest, carried } = allergyEvidence(timeline);
    return [...latest, ...carried].filter((item) => item.status === "present").flatMap((item) => (item.allergens ?? []).map((name) => {
      const detail = allergenDetail(item, name);
      const parts = [detail?.reaction, detail?.severity && allergySeverityLabel(t, detail.severity)].filter(Boolean);
      return { name, detail: parts.length ? parts.join(" · ") : undefined };
    }));
  }, [timeline, t]);
  // Medicines the patient takes now (this visit's home medication review), screened against the draft.
  const homeMedicines = useMemo(() => (latestVisitMedicationEvidence(timeline, workflow.encounter.encounter_id, "HomeMedicationReview")
    ?.entries ?? []).filter((entry) => entry.current_use === "taking" && entry.medication.code_system === "tmt"
      && entry.medication.code && entry.medication.tmt_release).map((entry) => entry.medication), [timeline, workflow.encounter.encounter_id]);
  const [allergyCheck, setAllergyCheck] = useState<{ draft: string; issues?: AllergyIssue[]; pairs?: Pair[]; error?: boolean } | null>(null);
  const [acknowledgedCheck, setAcknowledgedCheck] = useState<string | null>(null);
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

  // A result counts only for the exact products, allergens and home medicines it was checked with.
  const draftRows = selected.slice(0, 100).map((medication, index) => ({ row_id: `draft-${index + 1}`, medication }));
  const homeRows = homeMedicines.slice(0, 100 - draftRows.length).map((medication, index) => ({ row_id: `home-${index + 1}`, medication }));
  const screenPairs = draftRows.length + homeRows.length >= 2;
  const checkKey = selected.length && (allergens.length || screenPairs) ? JSON.stringify([selected, allergens, homeMedicines]) : null;
  const rowNames = new Map([...draftRows, ...homeRows].map((row) => [row.row_id, row.row_id.startsWith("home-")
    ? `${row.medication.generic_name || row.medication.name} (${t("taking", "ยาที่ใช้อยู่")})` : row.medication.generic_name || row.medication.name]));
  useEffect(() => {
    if (!checkKey) return;
    let current = true;
    const timer = setTimeout(() => {
      // Settled one by one: a failed check must not hide what the other one found.
      Promise.allSettled([
        allergens.length ? api.post<Schema<"DraftAllergyCheck">>("/medications/allergy-check", { allergens, rows: draftRows }) : null,
        screenPairs ? api.post<DraftReport>("/medications/screen", { rows: [...draftRows, ...homeRows] }) : null,
      ]).then(([allergy, screen]) => {
        if (!current) return;
        const report = screen.status === "fulfilled" ? screen.value : null;
        setAllergyCheck({
          draft: checkKey,
          issues: allergy.status === "fulfilled" ? allergy.value?.issues ?? [] : [],
          pairs: (report?.pairs ?? []).filter((pair) => pair.row_ids.some((id) => id.startsWith("draft-"))
            && (pair.interactions.length > 0 || (pair.ddinter?.interactions.length ?? 0) > 0)),
          error: allergy.status === "rejected" || screen.status === "rejected" || Boolean(report?.unavailable_reason),
        });
      });
    }, 400);
    return () => { current = false; clearTimeout(timer); };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- checkKey covers the selected products and allergens
  }, [checkKey]);
  const checkResult = checkKey && allergyCheck?.draft === checkKey ? allergyCheck : undefined;
  const allergyIssues = checkResult?.issues ?? [];
  const interactionPairs = checkResult?.pairs ?? [];
  const allergyConflict = allergyIssues.some((issue) => issue.issue_type === "allergy_conflict") || interactionPairs.length > 0;
  const allergyCheckFailed = Boolean(checkResult?.error);
  const allergyCheckPending = Boolean(checkKey) && !checkResult;
  const allergyAcknowledged = Boolean(checkKey) && acknowledgedCheck === checkKey;
  const uncheckedFreeText = allergens.length > 0 && prepared.length > selected.length;
  const uncheckedHome = homeMedicines.length > homeRows.length;
  const allergyStatus = <>
    <AllergyWarnings issues={allergyIssues} recorded={recordedAllergies} t={t} />
    <InteractionWarnings pairs={interactionPairs} names={rowNames} t={t} />
    {allergyCheckPending && <p className="muted" role="status">{t("Checking allergies and interactions…", "กำลังตรวจประวัติแพ้ยาและอันตรกิริยา…")}</p>}
    {allergyCheckFailed && <p className="notice" role="status">{t(
      "The allergy and interaction check is unavailable right now. Pharmacy still screens the saved batch.",
      "ตรวจประวัติแพ้ยาและอันตรกิริยาไม่ได้ในขณะนี้ เภสัชกรจะยังตรวจรายการที่บันทึกอีกครั้ง",
    )}</p>}
    {uncheckedHome && <p className="notice" role="status">{t(
      "Too many medicines to screen at once: some home medicines were not checked for interactions.",
      "ยามากเกินกว่าจะตรวจพร้อมกัน ยาที่ผู้ป่วยใช้อยู่บางรายการไม่ได้ตรวจอันตรกิริยา",
    )}</p>}
    {uncheckedFreeText && <p className="notice" role="status">{t(
      "Medicines typed without a TMT product are not checked against the allergy history.",
      "ยาที่พิมพ์เองโดยไม่ได้เลือกจาก TMT จะไม่ถูกตรวจกับประวัติแพ้ยา",
    )}</p>}
  </>;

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
          {allergyStatus}
          {allergyConflict && <label className="inline">
            <input type="checkbox" checked={allergyAcknowledged} onChange={(event) => setAcknowledgedCheck(event.target.checked ? checkKey : null)} />
            {t("I have reviewed the warnings and still want to prescribe this", "ทบทวนคำเตือนแล้ว และยืนยันสั่งยานี้")}
          </label>}
          {error && <p className="notice notice-error" role="alert" ref={errorRef} tabIndex={-1}>{error}</p>}
          <footer className={styles.prescriptionActions}>
            <button type="button" className="btn btn-secondary" disabled={saving} onClick={() => {
              restoreDraftFocus.current = true;
              setSubmission(null);
              setAcknowledgedCheck(null);
            }}>{t("Back to draft", "กลับไปแก้ไข")}</button>
            <button type="button" className="btn btn-primary" disabled={saving || disabled || allergyCheckPending || (allergyConflict && !allergyAcknowledged)} onClick={submit}>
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
          {allergyStatus}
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
