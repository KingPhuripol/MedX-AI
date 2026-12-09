'use client';

import { useId, useState, type FormEvent } from 'react';
import { errorMessage, type Schema, type Translate } from '@/lib/api';
import { useEncounter } from '@/components/case-context';
import { useStaffName } from '@/components/staff-names';
import { timeLabel } from './prescriptions';

type Check = Schema<'DispenseCheck'>;
type Recipient = Schema<'Recipient'>;

/** The double-check list, in the order shown. The ids are the contract's `DispenseCheck` enum and a handover must
 * carry all of them, so this is the one place to edit the wording. Add or remove an item in the enum too. */
export const DISPENSE_CHECKS: Record<Check, [string, string]> = {
  right_patient: ['Right patient (checked with two identifiers)', 'ผู้ป่วยถูกต้อง (ตรวจด้วยตัวระบุ 2 อย่าง)'],
  right_medicine: ['Right medicine', 'ชื่อยาถูกต้อง'],
  right_strength_dose: ['Right strength and dose', 'ความแรงและขนาดยาถูกต้อง'],
  right_quantity: ['Right quantity', 'จำนวนยาถูกต้อง'],
  label_directions: ['Label and directions are correct', 'ฉลากและวิธีใช้ถูกต้อง'],
  counselling_allergies: ['Counselling given and allergies re-confirmed', 'ให้คำแนะนำแล้วและยืนยันประวัติแพ้ยาอีกครั้ง'],
};
const CHECKLIST = Object.keys(DISPENSE_CHECKS) as Check[];

export function recipientLabel(action: { received_by?: Recipient | null; receiver_name?: string | null }, t: Translate) {
  if (action.received_by === 'relative') return `${t('Relative', 'ญาติ')}${action.receiver_name ? ` · ${action.receiver_name}` : ''}`;
  return action.received_by === 'patient' ? t('The patient', 'ผู้ป่วยเอง') : '';
}

function blockedText(reason: string | null | undefined, t: Translate) {
  return reason === 'stale_prescription'
    ? t('The prescription changed after it was signed. It needs a new pharmacy review.', 'ใบสั่งยาเปลี่ยนหลังลงนาม ต้องทบทวนใหม่')
    : reason === 'newer_review_pending'
      ? t('New evidence started a newer pharmacy review. Sign it before dispensing.', 'มีข้อมูลใหม่ทำให้ต้องทบทวนยาอีกครั้ง โปรดลงนามก่อนจ่ายยา')
      : t('Dispensing is not available yet.', 'ยังจ่ายยาไม่ได้');
}

/** Step 3 of the pharmacist flow: double-check, call the patient, hand over. Shows nothing until the pharmacy
 * review is signed and a dispense work item exists. */
export function DispenseSection() {
  const { workflow } = useEncounter();
  const work = workflow.work_items.find((item) => item.kind === 'dispense' && (item.status === 'open' || item.status === 'blocked'));
  // Keyed by work item so a re-sign (a new dispense work item) remounts the form and clears ticks and recipient.
  return <DispenseForm key={work?.work_item_id} />;
}

function DispenseForm() {
  const { workflow, runCommand, t } = useEncounter();
  const staffName = useStaffName();
  const ids = { note: useId(), name: useId(), callNote: useId() };
  const [ticked, setTicked] = useState<Set<Check>>(() => new Set());
  const [recipient, setRecipient] = useState<Recipient>('patient');
  const [name, setName] = useState('');
  const [note, setNote] = useState('');
  const [callNote, setCallNote] = useState('');
  const [busy, setBusy] = useState<'call' | 'hand_over' | null>(null);
  const [error, setError] = useState('');
  const records = workflow.actions ?? [];
  const dispensed = records.findLast((action) => action.kind === 'dispensed');
  const calls = records.filter((action) => action.kind === 'patient_called');
  const work = workflow.work_items.find((item) => item.kind === 'dispense' && (item.status === 'open' || item.status === 'blocked'));
  if (!work && !dispensed) return null;
  const option = (kind: string) => workflow.available_commands?.find((command) => command.kind === kind && command.work_item_id === work?.work_item_id);
  const call = option('call_patient');
  const handOver = option('hand_over');
  const allTicked = CHECKLIST.every((id) => ticked.has(id));
  const canHandOver = !!handOver && allTicked && !busy && (recipient === 'patient' || !!name.trim());

  async function run(kind: 'call' | 'hand_over', send: () => Promise<unknown>, done: () => void) {
    setBusy(kind); setError('');
    try { await send(); done(); }
    catch (cause) { setError(errorMessage(cause, t)); }
    finally { setBusy(null); }
  }

  const callPatient = () => call && run('call', () => runCommand('call_patient', {
    work_item_id: call.work_item_id, expected_revision: call.expected_revision, note: callNote.trim() || undefined,
  }), () => setCallNote(''));

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!handOver || !canHandOver) return;
    void run('hand_over', () => runCommand('hand_over', {
      work_item_id: handOver.work_item_id, expected_revision: handOver.expected_revision, checklist: CHECKLIST,
      received_by: recipient, receiver_name: recipient === 'relative' ? name.trim() : undefined, note: note.trim() || undefined,
    }), () => { setTicked(new Set()); setName(''); setNote(''); });
  }

  return <section className="panel stack rx-dispense" aria-labelledby="rx-dispense-title">
    <header className="rx-row">
      <div><h2 id="rx-dispense-title">{t('Dispense and hand over', 'จ่ายยาและส่งมอบ')}</h2>
        <p className="muted">{dispensed ? t('The medicine was handed over.', 'ส่งมอบยาเรียบร้อยแล้ว')
          : t('Double-check the medicine, call the patient, then hand it over.', 'ตรวจสอบยาซ้ำ เรียกผู้ป่วย แล้วจึงส่งมอบยา')}</p></div>
      {dispensed ? <span className="badge badge-mint" role="status">{t('Dispensed / completed', 'จ่ายยาแล้ว / เสร็จสิ้น')}</span>
        : <strong className="rx-checked" role="status">{t(`Checked ${ticked.size} of ${CHECKLIST.length}`, `ตรวจแล้ว ${ticked.size} จาก ${CHECKLIST.length} รายการ`)}</strong>}
    </header>
    {dispensed ? <article className="rx-receipt stack">
      <div className="rx-row"><h3>{t('Handed over', 'ส่งมอบยาแล้ว')}</h3><time className="muted" dateTime={dispensed.created_at}>{timeLabel(dispensed.created_at, t)}</time></div>
      <dl className="rx-meta">
        <div><dt>{t('Pharmacist', 'เภสัชกร')}</dt><dd>{staffName(dispensed.actor_id)}</dd></div>
        <div><dt>{t('Received by', 'ผู้รับยา')}</dt><dd>{recipientLabel(dispensed, t)}</dd></div>
        <div><dt>{t('Calls to the patient', 'จำนวนครั้งที่เรียก')}</dt><dd>{calls.length}</dd></div>
        <div><dt>{t('Double-check', 'การตรวจซ้ำ')}</dt><dd>{t(`${dispensed.checklist?.length ?? 0} of ${CHECKLIST.length} items checked`, `ตรวจแล้ว ${dispensed.checklist?.length ?? 0} จาก ${CHECKLIST.length} รายการ`)}</dd></div>
        {dispensed.reason && <div><dt>{t('Note', 'หมายเหตุ')}</dt><dd>{dispensed.reason}</dd></div>}
      </dl>
      <details className="rx-details"><summary>{t('Evidence reference', 'ข้อมูลอ้างอิงของหลักฐาน')}</summary>
        <dl className="rx-meta rx-details-body">
          {!!dispensed.reviewed_order_ids?.length && <div><dt>{t('Batch IDs', 'รหัสชุดใบสั่งยา')}</dt><dd className="rx-code">{dispensed.reviewed_order_ids.join(', ')}</dd></div>}
          {dispensed.snapshot_hash && <div><dt>Snapshot</dt><dd className="rx-code">{dispensed.snapshot_hash}</dd></div>}
        </dl>
      </details>
    </article> : <>
      {work?.status === 'blocked' && <p className="rx-hold-note" role="status">{blockedText(work.blocked_reason, t)}</p>}
      <fieldset className="rx-checklist" disabled={!!busy || !(call || handOver)}>
        <legend>{t('Double-check before handover', 'ตรวจสอบซ้ำก่อนส่งมอบยา')}</legend>
        <ul className="clean-list">{CHECKLIST.map((id) => <li key={id}><label className="inline">
          <input type="checkbox" checked={ticked.has(id)} onChange={() => setTicked((old) => { const next = new Set(old); if (!next.delete(id)) next.add(id); return next; })} />
          <span>{t(...DISPENSE_CHECKS[id])}</span>
        </label></li>)}</ul>
      </fieldset>
      {calls.length > 0 && <div className="stack compact">
        <h3>{t('Calls to the patient', 'การเรียกผู้ป่วย')}</h3>
        <ol className="clean-list rx-calls">{calls.map((action, index) => <li key={action.action_id}>
          <span>{t(`Call ${index + 1}`, `เรียกครั้งที่ ${index + 1}`)} · {staffName(action.actor_id)}{action.reason && ` · ${action.reason}`}</span>
          <time className="muted" dateTime={action.created_at}>{timeLabel(action.created_at, t)}</time>
        </li>)}</ol>
      </div>}
      {call && <div className="stack rx-action">
        <label className="field" htmlFor={ids.callNote}>{t('Call note (optional)', 'หมายเหตุการเรียก (ไม่บังคับ)')}
          <input id={ids.callNote} value={callNote} maxLength={4000} onChange={(event) => setCallNote(event.target.value)} disabled={!!busy} />
        </label>
        <div><button className="btn btn-secondary" type="button" disabled={!!busy} onClick={() => void callPatient()}>
          {busy === 'call' ? t('Saving…', 'กำลังบันทึก…') : calls.length ? t('Call again (no answer)', 'เรียกอีกครั้ง (ไม่มีผู้รับ)') : t('Call the patient', 'เรียกผู้ป่วย')}
        </button></div>
      </div>}
      {handOver && <form className="stack rx-action" onSubmit={submit} aria-labelledby="rx-handover-title">
        <h3 id="rx-handover-title">{t('Hand over', 'ส่งมอบยา')}</h3>
        <fieldset className="rx-recipient" disabled={!!busy}>
          <legend>{t('Who received the medicine', 'ผู้รับยา')}</legend>
          <label className="inline"><input type="radio" name="rx-recipient" checked={recipient === 'patient'} onChange={() => setRecipient('patient')} />{t('The patient', 'ผู้ป่วยเอง')}</label>
          <label className="inline"><input type="radio" name="rx-recipient" checked={recipient === 'relative'} onChange={() => setRecipient('relative')} />{t('A relative', 'ญาติ')}</label>
        </fieldset>
        {recipient === 'relative' && <label className="field" htmlFor={ids.name}>{t("Relative's name", 'ชื่อญาติ')}
          <input id={ids.name} value={name} maxLength={200} required onChange={(event) => setName(event.target.value)} disabled={!!busy} />
        </label>}
        <label className="field" htmlFor={ids.note}>{t('Note (optional)', 'หมายเหตุ (ไม่บังคับ)')}
          <textarea id={ids.note} value={note} maxLength={4000} rows={2} onChange={(event) => setNote(event.target.value)} disabled={!!busy} />
        </label>
        <div><button className="btn btn-primary" type="submit" disabled={!canHandOver}>{busy === 'hand_over' ? t('Saving…', 'กำลังบันทึก…') : t('Hand over', 'ส่งมอบยา')}</button></div>
        {!allTicked && <p className="muted">{t('Tick every double-check item before handover.', 'ติ๊กรายการตรวจซ้ำให้ครบก่อนส่งมอบยา')}</p>}
      </form>}
      {!call && !handOver && work?.status === 'open' && <p className="muted">{t('Dispensing is not available to this account.', 'บัญชีนี้ไม่มีสิทธิ์จ่ายยา')}</p>}
      {error && <p className="notice notice-error" role="alert">{error}</p>}
    </>}
  </section>;
}
