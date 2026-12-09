import type { Schema, Translate } from '@/lib/api';

type Alert = Pick<Schema<'Alert'>, 'rule_id' | 'severity' | 'message'>;

// Thai names for the symptom rules. Vital-sign and NEWS2 alerts are translated word by word below.
const SYMPTOMS: Record<string, string> = {
  'symptom.chest_pain': 'เจ็บหน้าอก',
  'symptom.stroke_signs': 'อาการที่เข้าได้กับ Stroke',
  'symptom.severe_breathing': 'หายใจลำบากรุนแรง',
  'symptom.altered_consciousness': 'หมดสติหรือสับสนเฉียบพลัน',
  'symptom.seizure': 'ชัก',
  'symptom.severe_bleeding': 'เลือดออกรุนแรง',
  'symptom.airway_swelling': 'ลิ้น ริมฝีปาก หรือคอบวม',
  'symptom.suicidal_intent': 'มีความคิดทำร้ายตัวเอง',
  'symptom.thunderclap_headache': 'ปวดศีรษะรุนแรงเฉียบพลันหรือคอแข็ง (สงสัยเลือดออกใต้เยื่อหุ้มสมองหรือเยื่อหุ้มสมองอักเสบ)',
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

// Words in the vital-sign, shock index and NEWS2 messages (graph/src/medx_graph/nodes/red_flag.py), longest first.
const VITAL_WORDS: [RegExp, string][] = [
  [/NEWS2 at least/g, 'NEWS2 อย่างน้อย'],
  [/on supplemental oxygen/g, 'ได้รับออกซิเจน'],
  [/on room air/g, 'หายใจอากาศปกติ'],
  [/respiratory rate/gi, 'อัตราการหายใจ'],
  [/systolic BP/gi, 'ความดันตัวบน'],
  [/heart rate/gi, 'ชีพจร'],
  [/temperature/gi, 'อุณหภูมิ'],
  [/consciousness/gi, 'ระดับความรู้สึกตัว'],
  [/new confusion/g, 'สับสนเฉียบพลัน'],
  [/ scores (\d+)/g, ' ได้ $1 คะแนน'],
  [/\/min/g, '/นาที'],
  [/ C\b/g, ' °C'],
];

/** The alert's message in the interface language; unknown rules fall back to the rule's own English text. */
export function alertMessage(alert: Alert, t: Translate): string {
  const symptom = SYMPTOMS[alert.rule_id];
  let thai = symptom
    ? alert.severity === 'critical'
      ? `พบจากคำบอกเล่าของผู้ป่วย: ${symptom} · โปรดยืนยันกับผู้ป่วย`
      : `อาจมีจากคำบอกเล่า: ${symptom} · โปรดสอบถามผู้ป่วยเพิ่ม`
    : COVERAGE[alert.rule_id];
  if (!thai && /^(vitals|news2)\./.test(alert.rule_id)) {
    thai = VITAL_WORDS.reduce((text, [word, replacement]) => text.replace(word, replacement), alert.message);
  }
  return thai ? t(alert.message, thai) : alert.message;
}
