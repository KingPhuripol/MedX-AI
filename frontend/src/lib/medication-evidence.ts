import type { Schema, Timeline, Translate } from "./api";

type Allergy = Schema<"AllergyHistory">;
export type MedicationEvidence = {
  AllergyHistory: Allergy;
  HomeMedicationReview: Schema<"HomeMedicationReview">;
};

export function latestVisitMedicationEvidence<T extends keyof MedicationEvidence>(
  timeline: Timeline, encounterId: string, itemType: T,
) {
  return timeline.findLast((item): item is MedicationEvidence[T] =>
    item.data_type === itemType && item.encounter_id === encounterId);
}

export function allergyAssessmentTime(item: Allergy) {
  return item.event_time ?? item.available_at;
}

function fractionalTime(value: string) {
  return (value.match(/\.(\d+)/)?.[1] ?? "").padEnd(6, "0");
}

export function compareEvidenceTimes(a: string, b: string) {
  return Date.parse(a) - Date.parse(b) || fractionalTime(a).localeCompare(fractionalTime(b));
}

export function allergyEvidence(items: Timeline) {
  // T3 keeps all assessments tied at the latest clinical time and the latest definitive time.
  const ordered = items.filter((item) => item.data_type === "AllergyHistory")
    .sort((a, b) => compareEvidenceTimes(allergyAssessmentTime(b), allergyAssessmentTime(a)));
  const first = ordered[0];
  const definitive = ordered.find((item) => item.status !== "unknown");
  const latest = first ? ordered.filter((item) => compareEvidenceTimes(allergyAssessmentTime(item), allergyAssessmentTime(first)) === 0) : [];
  const carried = definitive ? ordered.filter((item) => item.status !== "unknown" && !latest.includes(item)
    && compareEvidenceTimes(allergyAssessmentTime(item), allergyAssessmentTime(definitive)) === 0) : [];
  return { latest, carried, ordered };
}

export function allergyStatusLabel(t: Translate, value: Schema<"AllergyStatus">) {
  if (value === "present") return t("Allergies reported", "มีประวัติแพ้ยา");
  if (value === "confirmed_none") return t("Confirmed no known allergies", "ยืนยันว่าไม่มีประวัติแพ้ยาที่ทราบ");
  return t("Unknown", "ไม่ทราบ");
}

export function allergySeverityLabel(t: Translate, value: Schema<"AllergySeverity">) {
  switch (value) {
    case "mild": return t("Mild", "เล็กน้อย");
    case "moderate": return t("Moderate", "ปานกลาง");
    case "severe": return t("Severe", "รุนแรง");
    case "life_threatening": return t("Life-threatening", "คุกคามชีวิต");
    case "unknown": return t("Severity unknown", "ไม่ทราบความรุนแรง");
  }
}

export function allergenDetail(item: Allergy, name: string) {
  return item.allergy_details?.find((detail) => detail.allergen === name);
}

/** Severe and life-threatening reactions get the danger tone wherever the allergen is shown. */
export function isSevereAllergy(detail?: Schema<"AllergyDetail">) {
  return detail?.severity === "severe" || detail?.severity === "life_threatening";
}

/** "penicillin (anaphylaxis · Life-threatening)"; the name alone when no reaction or severity was recorded. */
export function allergenLabel(item: Allergy, name: string, t: Translate) {
  const detail = allergenDetail(item, name);
  const parts = [detail?.reaction, detail?.severity && allergySeverityLabel(t, detail.severity)].filter(Boolean);
  return parts.length ? `${name} (${parts.join(" · ")})` : name;
}

export function allergyEvidenceLabel(item: Allergy, encounterId: string, t: Translate) {
  return [allergyStatusLabel(t, item.status), ...(item.allergens ?? []).map((name) => allergenLabel(item, name, t)),
    item.encounter_id !== encounterId && t("Other visit", "การรับบริการครั้งอื่น")].filter(Boolean).join(" · ");
}

export function homeMedicationUseLabel(t: Translate, use: Schema<"HomeMedicationUse">) {
  switch (use) {
    case "taking": return t("Taking", "ใช้อยู่");
    case "on_hold": return t("On hold", "พักการใช้");
    case "stopped": return t("Stopped", "หยุดใช้แล้ว");
    case "unsure": return t("Unsure", "ไม่แน่ใจ");
  }
}

export function isActiveClinicalVisit(workflow: Schema<"EncounterWorkflow">) {
  return !workflow.encounter.retired_at || workflow.work_items.some((work) => work.status === "open" || work.status === "blocked");
}

function normalizeMeasure(value: string) {
  return value.trim().toLowerCase().replace(/\s+/g, "");
}

export function medicationDoseLabel(medication: Schema<"MedicationEntry">) {
  return medication.dose_value == null
    ? medication.dose_unit?.trim() || ""
    : `${medication.dose_value} ${medication.dose_unit ?? ""}`.trim();
}

export function medicationProductLabel(medication: Schema<"MedicationEntry">) {
  return [medication.label_strength?.trim(), medication.dosage_form?.trim()].filter(Boolean).join(" ");
}

export function medicationLineDetails(
  medication: Schema<"MedicationEntry">,
  t: Translate,
  options?: { fallbackDirections?: string },
) {
  const strength = medication.label_strength?.trim() || "";
  const product = medicationProductLabel(medication);
  const dose = medicationDoseLabel(medication);
  const sameMeasure = !!strength && !!dose && normalizeMeasure(strength) === normalizeMeasure(dose);
  const parts: string[] = [];
  if (product) {
    parts.push(dose && !sameMeasure ? `${t("Strength", "ความแรง")} ${product}` : product);
  }
  if (dose && !sameMeasure) {
    parts.push(product ? `${t("Dose", "ขนาดยา")} ${dose}` : dose);
  }
  if (medication.route?.trim()) parts.push(medication.route.trim());
  if (medication.frequency?.trim()) parts.push(medication.frequency.trim());
  if (!dose && !medication.route?.trim() && !medication.frequency?.trim() && options?.fallbackDirections) {
    parts.push(options.fallbackDirections);
  }
  return parts.join(" · ");
}
