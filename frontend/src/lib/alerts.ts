import type { Schema, Translate } from '@/lib/api';

type Alert = Pick<Schema<'Alert'>, 'rule_id' | 'severity' | 'message'>;

// Thai names for the prose rules. Vital-sign and NEWS2 alerts carry numbers and stay as the rule wrote them.
const SYMPTOMS: Record<string, string> = {
  'symptom.chest_pain': 'เจ็บหน้าอก',
  'symptom.stroke_signs': 'อาการของ Stroke',
  'symptom.severe_breathing': 'หายใจลำบากรุนแรง',
  'symptom.altered_consciousness': 'หมดสติหรือสับสนเฉียบพลัน',
  'symptom.seizure': 'ชัก',
  'symptom.severe_bleeding': 'เลือดออกรุนแรง',
  'symptom.airway_swelling': 'ลิ้น ริมฝีปาก หรือคอบวม',
  'symptom.suicidal_intent': 'มีความคิดทำร้ายตัวเอง',
  'symptom.thunderclap_headache': 'ปวดศีรษะรุนแรงเฉียบพลัน (Thunderclap headache)',
};

const COVERAGE: Record<string, string> = {
  'coverage.no_vitals': 'ยังไม่มีสัญญาณชีพ จึงยังไม่ได้ตรวจกฎสัญญาณชีพ',
  'coverage.no_measured_vitals': 'รายการสัญญาณชีพไม่มีค่าที่กฎใช้ตรวจ',
  'coverage.news2_not_scored': 'ยังคำนวณ NEWS2 ไม่ได้ เพราะไม่มีค่าที่ใช้คิดคะแนน',
  'coverage.news2_incomplete': 'NEWS2 เป็นค่าต่ำสุด เพราะข้อมูลสัญญาณชีพยังไม่ครบ',
  'coverage.no_shock_index_pair': 'ไม่มีชีพจรคู่กับความดันตัวบน จึงยังไม่ได้ตรวจ Shock index',
  'coverage.no_intake_text': 'ยังไม่มีอาการสำคัญหรือบทสนทนาคัดกรอง จึงยังไม่ได้ตรวจกฎอาการ',
  'coverage.no_usable_patient_text': 'ข้อความคัดกรองไม่มีคำพูดของผู้ป่วยที่กฎอาการอ่านได้',
};

/** The alert's message in the interface language; unknown rules fall back to the rule's own English text. */
export function alertMessage(alert: Alert, t: Translate): string {
  const symptom = SYMPTOMS[alert.rule_id];
  const thai = symptom
    ? alert.severity === 'critical'
      ? `ผู้ป่วยแจ้งว่ามี${symptom} (กฎสังเคราะห์: ยืนยันกับผู้ป่วย)`
      : `อาจมี${symptom} (กฎสังเคราะห์: สอบถามผู้ป่วยเพิ่ม)`
    : COVERAGE[alert.rule_id];
  return thai ? t(alert.message, thai) : alert.message;
}
