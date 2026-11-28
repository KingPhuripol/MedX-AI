import type { Translate } from './api';

/** FEST publishes its relevance levels in Norwegian. These are its three values (Relevans V=1..3). */
const relevance: Record<string, [string, string]> = {
  'Bør unngås': ['Should be avoided', 'ควรหลีกเลี่ยง'],
  'Forholdsregler bør tas': ['Take precautions', 'ควรใช้ด้วยความระมัดระวัง'],
  'Ingen tiltak nødvendig': ['No action needed', 'ไม่ต้องดำเนินการ'],
};

/** The translated FEST relevance; unknown values pass through unchanged. */
export function festRelevance(value: string, t: Translate) {
  const label = relevance[value.trim()];
  return label ? t(...label) : value;
}
