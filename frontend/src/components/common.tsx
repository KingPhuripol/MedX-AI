'use client';

import { Activity, AlertCircle, LoaderCircle } from 'lucide-react';
import type { ReactNode } from 'react';
import { ApiError, errorMessage, type Translate } from '@/lib/api';
import { useLocale } from './providers';

export function Brand() {
  return <span className="brand"><span className="brand-icon"><Activity size={22} aria-hidden/></span><strong>MedX<span> AI</span></strong></span>;
}

export function LanguageSwitch() {
  const { language, setLanguage, t } = useLocale();
  return <div className="language-switch" role="group" aria-label={t('Interface language', 'ภาษาอินเทอร์เฟซ')}>
    <button type="button" aria-pressed={language === 'th'} onClick={() => setLanguage('th')} lang="th">ไทย</button>
    <button type="button" aria-pressed={language === 'en'} onClick={() => setLanguage('en')} lang="en">English</button>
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
  };
  return labels[kind] ? t(...labels[kind]) : kind;
}

export function BlockedLabel(reason: string | null | undefined, t: Translate) {
  const labels: Record<string, [string, string]> = {
    processing: ['Processing', 'กำลังประมวลผล'], compile_failed: ['Processing failed', 'สร้างกราฟไม่สำเร็จ'],
    graph_failed: ['Processing failed', 'ประมวลผลไม่สำเร็จ'], reader_failed: ['Evidence reader failed', 'อ่านข้อมูลไม่สำเร็จ'],
    review_output_missing: ['Review output unavailable', 'ไม่มีผลสำหรับทบทวน'],
    nurse_review_pending: ['Waiting for nurse review', 'รอพยาบาลทบทวน'], doctor_review_pending: ['Waiting for results review', 'รอแพทย์ทบทวนผลตรวจ'],
    active_hold: ['Prescription on hold', 'รอแก้ไขใบสั่งยา'], prescriber_unavailable: ['Prescriber unavailable', 'ไม่พบแพทย์ผู้สั่งยา'],
  };
  return reason && labels[reason] ? t(...labels[reason]) : t('Blocked', 'ยังดำเนินการไม่ได้');
}

export function displayDate(date: string, language: string) {
  const value = new Date(date);
  return Number.isNaN(value.valueOf()) ? date : new Intl.DateTimeFormat(language === 'th' ? 'th-TH' : 'en-GB', { dateStyle: 'medium', timeStyle: 'short' }).format(value);
}

export function isUnauthorized(error: unknown) {
  return error instanceof ApiError && error.status === 401;
}
