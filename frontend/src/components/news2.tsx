'use client';

import type { Schema, Translate } from '@/lib/api';
import styles from './news2.module.css';

type Score = Schema<'EarlyWarningScore'>;

const parameterLabels: Record<Schema<'News2Parameter'>, [string, string]> = {
  resp_rate: ['Respiratory rate', 'อัตราการหายใจ'],
  spo2: ['SpO₂', 'SpO₂'],
  supplemental_oxygen: ['Air or oxygen', 'อากาศหรือออกซิเจน'],
  sbp: ['Systolic BP', 'ความดันตัวบน'],
  heart_rate: ['Heart rate', 'อัตราการเต้นหัวใจ'],
  consciousness: ['Consciousness', 'ระดับความรู้สึกตัว'],
  temp_c: ['Temperature', 'อุณหภูมิ'],
};

const valueLabels: Record<string, [string, string]> = {
  'on oxygen': ['On oxygen', 'ได้รับออกซิเจน'], 'room air': ['Room air', 'อากาศปกติ'],
  alert: ['Alert', 'รู้สึกตัวดี'], new_confusion: ['New confusion', 'สับสนเกิดใหม่'], voice: ['Responds to voice', 'ตอบสนองต่อเสียง'],
  pain: ['Responds to pain', 'ตอบสนองต่อความเจ็บปวด'], unresponsive: ['Unresponsive', 'ไม่ตอบสนอง'],
};

/** Risk band from the RCP NEWS2 triggers. A single parameter scoring 3 raises a low total to low–medium. */
export function news2Band(score: Score): 'low' | 'low-medium' | 'medium' | 'high' {
  if (score.score >= 7) return 'high';
  if (score.score >= 5) return 'medium';
  return score.parameters.some(part => part.points === 3) ? 'low-medium' : 'low';
}

/** A lower-bound score cannot show low risk, and a higher band is only a minimum. */
export function news2BandLabel(score: Score, t: Translate) {
  const band = news2Band(score);
  if (!score.complete) return band === 'high' ? t('At least high risk', 'ความเสี่ยงสูงขึ้นไป')
    : band === 'medium' ? t('At least medium risk', 'ความเสี่ยงปานกลางขึ้นไป')
      : band === 'low-medium' ? t('At least low–medium risk', 'ความเสี่ยงต่ำ–ปานกลางขึ้นไป')
        : t('Not enough data', 'ข้อมูลไม่พอประเมิน');
  return band === 'high' ? t('High risk', 'ความเสี่ยงสูง') : band === 'medium' ? t('Medium risk', 'ความเสี่ยงปานกลาง')
    : band === 'low-medium' ? t('Low–medium risk', 'ความเสี่ยงต่ำ–ปานกลาง') : t('Low risk', 'ความเสี่ยงต่ำ');
}

/** The newest NEWS2 in the visit's current alerts, optionally for one Vitals item. */
export function latestEarlyWarning(workflow: Schema<'EncounterWorkflow'>, vitalsItemId?: string): Score | undefined {
  return (workflow.alerts ?? [])
    .filter(output => output.early_warning && (!vitalsItemId || output.early_warning.vitals_item_id === vitalsItemId))
    .sort((a, b) => Date.parse(b.produced_at) - Date.parse(a.produced_at))[0]?.early_warning ?? undefined;
}

export function News2Score({ score, t, compact }: { score: Score; t: Translate; compact?: boolean }) {
  const band = news2Band(score);
  const missing = score.parameters.filter(part => part.points == null).length;
  return <div className={styles.score} data-band={band}>
    <div className={styles.head}>
      <span className={styles.total}><abbr title={t('National Early Warning Score 2', 'National Early Warning Score 2')}>NEWS2</abbr>
        <strong>{score.complete ? score.score : `≥ ${score.score}`}</strong></span>
      <span className={styles.band}>{news2BandLabel(score, t)}</span>
      {!score.complete && <small>{t(`${missing} of 7 not recorded, so this is a lower bound`, `ยังไม่ได้บันทึก ${missing} จาก 7 ค่า คะแนนนี้จึงเป็นค่าต่ำสุด`)}</small>}
    </div>
    {!compact && <ul className={styles.parts}>
      {score.parameters.map(part => <li key={part.parameter} data-points={part.points ?? undefined}>
        <span>{t(...parameterLabels[part.parameter])}</span>
        <span className={styles.value}>{part.value == null ? t('Not recorded', 'ยังไม่ได้บันทึก') : valueLabels[part.value] ? t(...valueLabels[part.value]) : part.value}</span>
        <span className={styles.points}>{part.points ?? '–'}</span>
      </li>)}
    </ul>}
    {!compact && <small className="muted">{t('Synthetic thresholds (SpO₂ scale 1). Staff decide the response.', 'เกณฑ์สังเคราะห์ (SpO₂ scale 1) บุคลากรเป็นผู้ตัดสินการตอบสนอง')}</small>}
  </div>;
}
