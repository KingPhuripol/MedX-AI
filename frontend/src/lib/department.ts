import type { Translate } from "./api";

export function departmentLabel(value: string, t: Translate) {
  switch (value) {
    case "internal_medicine": return t("Internal medicine", "อายุรกรรม");
    case "emergency": return t("Emergency department", "แผนกฉุกเฉิน");
    default: return /^[a-z]+(?:_[a-z]+)+$/u.test(value)
      ? `${value[0].toUpperCase()}${value.slice(1).replaceAll("_", " ")}`
      : value;
  }
}
