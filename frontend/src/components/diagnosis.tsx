'use client';

import { Pencil, Plus, Stethoscope, Trash2 } from 'lucide-react';
import { useRef, useState, type FormEvent } from 'react';
import { errorMessage, type Schema, type Timeline, type Translate } from '@/lib/api';
import { useEncounter } from './case-context';
import { displayDate } from './common';
import { useStaffName } from './staff-names';
import styles from './diagnosis.module.css';

type Diagnosis = Schema<'EncounterDiagnosis'>;
type Draft = { id: number; text: string; icd10: string };

/** The visit's diagnosis records, oldest first. The newest is current; the rest are earlier versions. */
export function diagnosisRecords(timeline: Timeline, encounterId: string): Diagnosis[] {
  return timeline.filter((item): item is Diagnosis => item.data_type === 'EncounterDiagnosis' && item.encounter_id === encounterId)
    .sort((a, b) => Date.parse(a.available_at) - Date.parse(b.available_at));
}

/** Primary first, then the rest in the order the doctor wrote them. */
function ordered(record: Diagnosis) {
  return [...record.diagnoses].sort((a, b) => Number(!!b.primary) - Number(!!a.primary));
}

export function DiagnosisList({ record, t }: { record: Diagnosis; t: Translate }) {
  return <ul className={styles.list}>
    {ordered(record).map((entry, index) => <li key={index} data-primary={entry.primary || undefined}>
      <span>{entry.text}</span>
      {entry.icd10 && <code className={styles.code}>{entry.icd10}</code>}
      {entry.primary && <span className={styles.primary}>{t('Primary', 'หลัก')}</span>}
    </li>)}
  </ul>;
}

/** Read-only: the current diagnosis, who recorded it and when. `since` flags a change after that time. */
export function DiagnosisSummary({ records, t, language, since }: { records: Diagnosis[]; t: Translate; language: string; since?: string }) {
  const staffName = useStaffName();
  const current = records.at(-1);
  if (!current) return <p className="muted">{t('No diagnosis recorded by the doctor yet.', 'แพทย์ยังไม่ได้บันทึกการวินิจฉัย')}</p>;
  const changedAfter = since && Date.parse(current.available_at) > Date.parse(since);
  return <div className="stack compact">
    <DiagnosisList record={current} t={t}/>
    <p className="muted small">{staffName(current.recorded_by, t('Doctor', 'แพทย์'))} · <time dateTime={current.available_at}>{displayDate(current.available_at, language)}</time>
      {records.length > 1 && <> · {t(`Revised ${records.length - 1} time${records.length > 2 ? 's' : ''}`, `แก้ไข ${records.length - 1} ครั้ง`)}</>}</p>
    {changedAfter && <p className="notice notice-warn" role="status">{t('The diagnosis changed after this prescription was written.', 'การวินิจฉัยเปลี่ยนหลังจากสั่งยานี้')}</p>}
    {records.length > 1 && <details>
      <summary>{t('Earlier versions', 'ฉบับก่อนหน้า')}</summary>
      <ol className={styles.history}>{records.slice(0, -1).reverse().map(record => <li key={record.item_id}>
        <p className="muted small">{staffName(record.recorded_by, t('Doctor', 'แพทย์'))} · <time dateTime={record.available_at}>{displayDate(record.available_at, language)}</time></p>
        <DiagnosisList record={record} t={t}/>
      </li>)}</ol>
    </details>}
  </div>;
}

/** The doctor records or revises the visit diagnosis. Saving adds a new record; earlier ones stay. */
export function DiagnosisPanel({ editable }: { editable: boolean }) {
  const { workflow, timeline, saveItem, t } = useEncounter();
  const language = t('en', 'th');
  const records = diagnosisRecords(timeline, workflow.encounter.encounter_id);
  const current = records.at(-1);
  const [editing, setEditing] = useState(false);
  const [rows, setRows] = useState<Draft[]>([]);
  const [primary, setPrimary] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const nextId = useRef(1);

  function start() {
    const entries = current ? ordered(current) : [{ text: '', icd10: null, primary: true }];
    setRows(entries.map((entry, index) => ({ id: index, text: entry.text, icd10: entry.icd10 ?? '' })));
    nextId.current = entries.length;
    setPrimary(0);
    setError('');
    setEditing(true);
  }

  function edit(id: number, update: Partial<Draft>) {
    setRows(old => old.map(row => row.id === id ? { ...row, ...update } : row));
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const filled = rows.filter(row => row.text.trim());
    if (!filled.length) return setError(t('Write at least one diagnosis.', 'กรอกการวินิจฉัยอย่างน้อยหนึ่งรายการ'));
    const bad = filled.find(row => row.icd10.trim() && !/^[A-Z][0-9]{2}(\.[0-9A-Z]{1,4})?$/u.test(row.icd10.trim().toUpperCase()));
    if (bad) return setError(t(`Check the ICD-10 code for "${bad.text.trim()}" (for example J06.9).`, `ตรวจสอบรหัส ICD-10 ของ "${bad.text.trim()}" (เช่น J06.9)`));
    const primaryId = filled.some(row => row.id === rows[primary]?.id) ? rows[primary].id : filled[0].id;
    setBusy(true);
    setError('');
    try {
      await saveItem({ data_type: 'EncounterDiagnosis', diagnoses: filled.map(row => ({
        text: row.text.trim(), ...(row.icd10.trim() ? { icd10: row.icd10.trim().toUpperCase() } : {}), primary: row.id === primaryId,
      })) });
      setEditing(false);
    } catch (problem) {
      setError(errorMessage(problem, t));
    } finally {
      setBusy(false);
    }
  }

  return <section className="panel stack" aria-labelledby="doctor-diagnosis">
    <div className="panel-header">
      <h3 id="doctor-diagnosis">{t('Diagnosis', 'การวินิจฉัย')}</h3>
      {editable && !editing ? <button type="button" className="btn btn-secondary" onClick={start}>
        {current ? <><Pencil size={15} aria-hidden/>{t('Revise diagnosis', 'แก้ไขการวินิจฉัย')}</> : <><Plus size={15} aria-hidden/>{t('Record diagnosis', 'บันทึกการวินิจฉัย')}</>}
      </button> : <Stethoscope size={19} aria-hidden/>}
    </div>
    {editing ? <form className="stack" onSubmit={submit}>
      <p className="muted small">{t('Your own diagnosis for this visit. The system does not suggest one.', 'การวินิจฉัยของแพทย์สำหรับการรับบริการนี้ ระบบไม่ได้เสนอการวินิจฉัย')}</p>
      <fieldset className={styles.rows}>
        <legend className={styles.hidden}>{t('Diagnoses', 'รายการการวินิจฉัย')}</legend>
        {rows.map((row, index) => <div className={styles.row} key={row.id}>
          <label className={styles.primaryPick}><input type="radio" name="primary" checked={primary === index} onChange={() => setPrimary(index)}/>
            <span>{t('Primary', 'หลัก')}</span></label>
          <label className="field"><span>{t('Diagnosis', 'การวินิจฉัย')}</span>
            <input value={row.text} maxLength={500} required={index === 0} onChange={event => edit(row.id, { text: event.target.value })}/></label>
          <label className="field"><span>ICD-10 <small className="muted">({t('optional', 'ไม่บังคับ')})</small></span>
            <input value={row.icd10} maxLength={8} placeholder="J06.9" autoCapitalize="characters" onChange={event => edit(row.id, { icd10: event.target.value })}/></label>
          {rows.length > 1 && <button type="button" className={`btn btn-secondary ${styles.remove}`} aria-label={t(`Remove diagnosis ${index + 1}`, `ลบการวินิจฉัยที่ ${index + 1}`)}
            onClick={() => { setRows(old => old.filter(item => item.id !== row.id)); setPrimary(p => p === index ? 0 : p > index ? p - 1 : p); }}><Trash2 size={16} aria-hidden/></button>}
        </div>)}
      </fieldset>
      {rows.length < 20 && <button type="button" className="btn btn-secondary" onClick={() => setRows(old => [...old, { id: nextId.current++, text: '', icd10: '' }])}>
        <Plus size={15} aria-hidden/>{t('Add another diagnosis', 'เพิ่มการวินิจฉัย')}</button>}
      {error && <p className="notice notice-error" role="alert">{error}</p>}
      <div className="inline">
        <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => setEditing(false)}>{t('Cancel', 'ยกเลิก')}</button>
        <button type="submit" className="btn btn-primary" disabled={busy}>{busy ? t('Saving…', 'กำลังบันทึก…') : t('Save diagnosis', 'บันทึกการวินิจฉัย')}</button>
      </div>
    </form> : <DiagnosisSummary records={records} t={t} language={language}/>}
  </section>;
}
