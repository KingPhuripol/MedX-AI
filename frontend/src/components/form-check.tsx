'use client';

import { CircleAlert } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import type { Translate } from '@/lib/api';
import { useLocale } from './providers';

type FormField = HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement;

function labelOf(field: FormField, t: Translate) {
  const label = field.labels?.[0];
  const text = label && (label.querySelector(':scope > span')?.textContent
    ?? [...label.childNodes].filter(node => node.nodeType === Node.TEXT_NODE).map(node => node.textContent).join(' '));
  return text?.trim() || field.getAttribute('aria-label') || ('placeholder' in field && field.placeholder) || t('A field', 'ช่องข้อมูล');
}

function problemOf(field: FormField, t: Translate) {
  const v = field.validity;
  const { min, max } = field as HTMLInputElement;
  if (v.valueMissing) return t('Required', 'ยังไม่ได้กรอก');
  if (v.rangeUnderflow) return t(`Must be at least ${min}`, `ต้องไม่น้อยกว่า ${min}`);
  if (v.rangeOverflow) return t(`Must be at most ${max}`, `ต้องไม่เกิน ${max}`);
  if (v.tooLong) return t(`Too long (at most ${(field as HTMLInputElement).maxLength} characters)`, `ยาวเกินไป (ไม่เกิน ${(field as HTMLInputElement).maxLength} ตัวอักษร)`);
  if (v.badInput || v.typeMismatch || v.patternMismatch) return t('Invalid format', 'รูปแบบไม่ถูกต้อง');
  if (v.stepMismatch) return t('Value not allowed', 'ค่าไม่ถูกต้อง');
  return field.validationMessage;
}

/**
 * Replaces the browser's validation bubble with one popup that lists every field to fix,
 * styled after the Figma "Urgent Sent -- Nurse" alert.
 */
export function FormCheck() {
  const { t } = useLocale();
  const dialog = useRef<HTMLDialogElement>(null);
  const batch = useRef<FormField[]>([]);
  const first = useRef<FormField | null>(null);
  const [fields, setFields] = useState<{ label: string; problem: string }[]>([]);

  useEffect(() => {
    function show() {
      const invalid = batch.current;
      batch.current = [];
      first.current = invalid[0];
      setFields(invalid.map(field => ({ label: labelOf(field, t), problem: problemOf(field, t) })));
      if (!dialog.current?.open) dialog.current?.showModal();
    }
    function invalid(event: Event) {
      event.preventDefault();
      // The browser fires one event per field and runs microtasks between them, so wait a task.
      if (batch.current.push(event.target as FormField) === 1) setTimeout(show);
    }
    document.addEventListener('invalid', invalid, true);
    return () => document.removeEventListener('invalid', invalid, true);
  }, [t]);

  return <dialog ref={dialog} className="alert-dialog" aria-labelledby="form-check-title" aria-describedby="form-check-body"
    onClose={() => first.current?.focus()}>
    <div className="alert-dialog-icon" aria-hidden><CircleAlert size={34}/></div>
    <h2 id="form-check-title">{t('Some fields need attention', 'กรอกข้อมูลยังไม่ครบหรือไม่ถูกต้อง')}</h2>
    <div id="form-check-body">
      <p>{t('Check these fields before saving.', 'ตรวจสอบช่องต่อไปนี้ก่อนบันทึก')}</p>
      <ul>{fields.map((field, index) => <li key={index}><strong>{field.label}</strong> · {field.problem}</li>)}</ul>
    </div>
    <form method="dialog" className="alert-dialog-actions">
      <button className="btn btn-danger-solid" autoFocus>{t('Go back and fix', 'กลับไปแก้ไข')}</button>
    </form>
  </dialog>;
}
