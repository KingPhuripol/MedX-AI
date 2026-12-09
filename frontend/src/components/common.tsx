'use client';

import { AlertCircle, LoaderCircle } from 'lucide-react';
import type { ReactNode } from 'react';
import { ApiError, errorMessage, type Schema, type Translate } from '@/lib/api';
import { useLocale } from './providers';

export function Brand() {
  return <span className="brand"><img src="/medx-mark.svg" alt="" width={24} height={24}/>MedX</span>;
}

export function LanguageSwitch() {
  const { language, setLanguage, t } = useLocale();
  return <div className="language-switch" role="group" aria-label={t('Interface language', 'ภาษาอินเทอร์เฟซ')}>
    <button type="button" aria-pressed={language === 'th'} onClick={() => setLanguage('th')} lang="th">ไทย</button>
    <button type="button" aria-label="English" aria-pressed={language === 'en'} onClick={() => setLanguage('en')} lang="en">EN</button>
  </div>;
}

export function Loading({ children }: { children?: ReactNode }) {
  const { t } = useLocale();
  return <div className="empty-state" role="status"><LoaderCircle className="spin" aria-hidden/>{children || t('Loading…', 'กำลังโหลด…')}</div>;
}

export function Failure({ error, retry }: { error: unknown; retry?: () => void }) {
  const { t } = useLocale();
  return <div className="notice notice-error" role="alert"><AlertCircle size={18} aria-hidden/><div>
    <strong>{errorMessage(error, t)}</strong>
    {retry && <button className="btn btn-secondary" type="button" onClick={retry}>{t('Try again', 'ลองอีกครั้ง')}</button>}
  </div></div>;
}

export function RoleLabel(role: string, t: Translate) {
  const names: Record<string, [string, string]> = { nurse: ['Nurse', 'พยาบาล'], doctor: ['Doctor', 'แพทย์'], pharmacist: ['Pharmacist', 'เภสัชกร'], admin: ['Administrator', 'ผู้ดูแลระบบ'] };
  return names[role] ? t(...names[role]) : role;
}

export function WorkLabel(kind: string, t: Translate) {
  const labels: Record<string, [string, string]> = {
    intake: ['Intake', 'รับผู้ป่วย'], t1_review: ['Intake review', 'ทบทวนการคัดกรอง'],
    doctor_consult: ['Consultation', 'ตรวจรักษา'], t2_review: ['Results review', 'ทบทวนผลตรวจ'],
    pharmacy_review: ['Pharmacy review', 'ทบทวนการสั่งยา'], order_revision: ['Prescription revision', 'แก้ไขใบสั่งยา'],
    dispense: ['Dispense', 'จ่ายยา'],
  };
  return labels[kind] ? t(...labels[kind]) : kind;
}

/** The next step on a work item, as the button staff press to take it. */
export function ActionLabel(kind: string, t: Translate) {
  const labels: Record<string, [string, string]> = {
    intake: ['Start screening', 'เริ่มคัดกรอง'], t1_review: ['Review handoff', 'ทบทวนการส่งต่อ'],
    doctor_consult: ['Start consultation', 'เริ่มตรวจผู้ป่วย'], t2_review: ['Review results', 'ทบทวนผลตรวจ'],
    pharmacy_review: ['Review prescription', 'ตรวจใบสั่งยา'], order_revision: ['Revise prescription', 'แก้ไขใบสั่งยา'],
    dispense: ['Dispense medicine', 'จ่ายยา'],
  };
  return labels[kind] ? t(...labels[kind]) : t('Open case', 'เปิดเคส');
}

/** A short, stable code for an encounter, for reading aloud and scanning a queue. The full ID stays in the title. */
export function caseCode(encounterId: string) {
  const managed = /^e-([0-9a-f]{6})[0-9a-f]*$/iu.exec(encounterId);
  if (managed) return managed[1].toUpperCase();
  return encounterId.length > 10 ? `${encounterId.slice(0, 9)}…` : encounterId;
}

/** How long work has been waiting: "27 min", "2 hr 5 min", "3 days". */
export function waitLabel(since: string, now: number, t: Translate) {
  const start = Date.parse(since);
  if (!Number.isFinite(start)) return null;
  const minutes = Math.max(0, Math.floor((now - start) / 60_000));
  if (minutes >= 1440) { const days = Math.floor(minutes / 1440); return t(`${days} ${days === 1 ? 'day' : 'days'}`, `${days} วัน`); }
  if (minutes >= 60) {
    const hours = Math.floor(minutes / 60); const rest = minutes % 60;
    return rest ? t(`${hours} hr ${rest} min`, `${hours} ชม. ${rest} นาที`) : t(`${hours} hr`, `${hours} ชม.`);
  }
  return t(`${minutes} min`, `${minutes} นาที`);
}

export function BlockedLabel(reason: string | null | undefined, t: Translate) {
  const labels: Record<string, [string, string]> = {
    processing: ['Processing', 'กำลังประมวลผล'], compile_failed: ['Processing failed', 'สร้างกราฟไม่สำเร็จ'],
    graph_failed: ['Processing failed', 'ประมวลผลไม่สำเร็จ'], reader_failed: ['Evidence reader failed', 'อ่านข้อมูลไม่สำเร็จ'],
    review_output_missing: ['Review output unavailable', 'ไม่มีผลสำหรับทบทวน'],
    nurse_review_pending: ['Waiting for nurse review', 'รอพยาบาลทบทวน'], doctor_review_pending: ['Waiting for results review', 'รอแพทย์ทบทวนผลตรวจ'],
    active_hold: ['Prescription on hold', 'รอแก้ไขใบสั่งยา'], prescriber_unavailable: ['Prescriber unavailable', 'ไม่พบแพทย์ผู้สั่งยา'],
    stale_prescription: ['Prescription changed', 'ใบสั่งยาเปลี่ยนแปลง'], newer_review_pending: ['Waiting for a newer review', 'รอทบทวนยาครั้งใหม่'],
  };
  return reason && labels[reason] ? t(...labels[reason]) : t('Blocked', 'ยังดำเนินการไม่ได้');
}

export function LabFlagLabel(flag: Schema<'LabFlag'>, t: Translate) {
  const labels: Record<Schema<'LabFlag'>, [string, string]> = {
    normal: ['Normal', 'ปกติ'], low: ['Low', 'ต่ำ'], high: ['High', 'สูง'],
    critical: ['Critical', 'วิกฤต'], abnormal: ['Abnormal', 'ผิดปกติ'],
  };
  return t(...labels[flag]);
}

export function labFlagTone(flag: Schema<'LabFlag'>) {
  return flag === 'critical' ? 'badge-danger' : flag === 'normal' ? '' : 'badge-warm';
}

export function displayDate(date: string, language: string) {
  const value = new Date(date);
  return Number.isNaN(value.valueOf()) ? date : new Intl.DateTimeFormat(language === 'th' ? 'th-TH' : 'en-GB', { dateStyle: 'medium', timeStyle: 'short' }).format(value);
}

export function isUnauthorized(error: unknown) {
  return error instanceof ApiError && error.status === 401;
}
