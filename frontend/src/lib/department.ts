import type { Schema, Translate } from "./api";

export const DEPARTMENT_OPTIONS = [
  "cardiology", "internal_medicine", "emergency", "neurology", "surgery", "ent",
] as const satisfies readonly Schema<"ReferralDepartment">[];

export function departmentLabel(value: string, t: Translate) {
  switch (value) {
    case "cardiology": return t("Cardiology", "โรคหัวใจ");
    case "internal_medicine": return t("Internal medicine", "อายุรกรรม");
    case "emergency": return t("Emergency department", "แผนกฉุกเฉิน");
    case "neurology": return t("Neurology", "ประสาทวิทยา");
    case "surgery": return t("Surgery", "ศัลยกรรม");
    case "ent": return t("Ear, nose and throat", "หู คอ จมูก");
    default: return /^[a-z]+(?:_[a-z]+)+$/u.test(value)
      ? `${value[0].toUpperCase()}${value.slice(1).replaceAll("_", " ")}`
      : value;
  }
}
