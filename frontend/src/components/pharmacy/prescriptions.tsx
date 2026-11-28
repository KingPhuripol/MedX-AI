import type { Schema, Translate } from '@/lib/api';

type Medication = Schema<'MedicationEntry'>;
type Batch = Schema<'MedicationList'>;
type Action = Schema<'EncounterActionView'>;

export function timeLabel(value: string, t: Translate) {
  return new Intl.DateTimeFormat(t('en-GB', 'th-TH'), {
    dateStyle: 'medium', timeStyle: 'short', timeZone: 'Asia/Bangkok',
  }).format(new Date(value));
}

function doseLabel(line: Medication) {
  return [line.dose_value, line.dose_unit].filter((part) => part != null && part !== '').join(' ');
}

export type ProblemType = 'dose' | 'allergy' | 'interaction' | 'duplicate' | 'directions' | 'other';
export type LineProblem = { type: ProblemType; detail: string };
export const problemLabels: Record<ProblemType, [string, string]> = {
  dose: ['Dose not appropriate', 'ขนาดยาไม่เหมาะสม'],
  allergy: ['Allergy risk', 'เสี่ยงต่อการแพ้ยา'],
  interaction: ['Drug interaction', 'ปฏิกิริยาระหว่างยา'],
  duplicate: ['Duplicate therapy', 'ยาซ้ำซ้อน'],
  directions: ['Directions unclear or missing', 'วิธีใช้ไม่ชัดเจนหรือไม่ครบ'],
  other: ['Other problem', 'ปัญหาอื่น'],
};

/** Per-line checklist for the pharmacist (Figma "Case -- Pharmacist"). Ticks and problems help work through
 * the order; only a revision request or the recorded review is saved. */
export type LineChecks = {
  checked: (index: number) => boolean;
  toggle: (index: number) => void;
  problem: (index: number) => LineProblem | undefined;
  setProblem?: (index: number, problem: LineProblem | undefined) => void;
};

function directions(line: Medication, t: Translate) {
  return [doseLabel(line), line.route, line.frequency].filter(Boolean).join(' · ') || t('Directions not entered', 'ยังไม่ได้ระบุวิธีใช้');
}

function MedicineCard({ line, index, checks, t }: { line: Medication; index: number; checks: LineChecks; t: Translate }) {
  const problem = checks.problem(index);
  const checked = checks.checked(index);
  return <li className="rx-med-card" data-checked={checked || undefined} data-problem={problem ? true : undefined}>
    <div className="rx-med-main">
      <div className="rx-med-text">
        <strong>{line.name}</strong>
        <div className="muted">{[line.label_strength, line.dosage_form].filter(Boolean).join(' / ')}{(line.label_strength || line.dosage_form) && ' · '}{directions(line, t)}</div>
        {line.raw_text && <div className="muted">{line.raw_text}</div>}
      </div>
      <div className="rx-line-actions">
        <button type="button" className="btn btn-secondary rx-pass" aria-pressed={checked} onClick={() => checks.toggle(index)}
          aria-label={t(`Mark ${line.name} as checked`, `ตรวจ ${line.name} แล้ว`)}>
          {checked ? t('Checked', 'ตรวจแล้ว') : t('Mark checked', 'ผ่านการตรวจ')}
        </button>
        {checks.setProblem && <button type="button" className="btn btn-secondary rx-problem" aria-pressed={!!problem}
          onClick={() => checks.setProblem?.(index, problem ? undefined : { type: 'dose', detail: '' })}
          aria-label={t(`Report a problem with ${line.name}`, `พบปัญหาใน ${line.name}`)}>{t('Problem', 'พบปัญหา')}</button>}
      </div>
    </div>
    {problem && checks.setProblem && <div className="rx-problem-form">
      <label className="field">{t('Problem found', 'ปัญหาที่พบ')}
        <select value={problem.type} onChange={(event) => checks.setProblem?.(index, { ...problem, type: event.target.value as ProblemType })}>
          {(Object.keys(problemLabels) as ProblemType[]).map((type) => <option key={type} value={type}>{t(...problemLabels[type])}</option>)}
        </select>
      </label>
      <label className="field">{t('More details', 'รายละเอียดเพิ่มเติม')}
        <textarea rows={2} maxLength={1000} value={problem.detail}
          onChange={(event) => checks.setProblem?.(index, { ...problem, detail: event.target.value })} />
      </label>
    </div>}
  </li>;
}

export function MedicineList({ lines, t, checks }: { lines: Medication[]; t: Translate; checks?: LineChecks }) {
  if (!lines.length) return <p className="muted">{t('No medication lines recorded.', 'ไม่มีรายการยาที่บันทึก')}</p>;
  if (checks) return <ul className="rx-med-cards">{lines.map((line, index) => <MedicineCard key={index} line={line} index={index} checks={checks} t={t} />)}</ul>;
  return (
    <ul className="rx-medications">
      {lines.map((line, index) => (
        <li key={index}>
          <div>
            <strong>{line.name}</strong>
            {line.generic_name && line.generic_name !== line.name && <div className="muted">{line.generic_name}</div>}
            {(line.label_strength || line.dosage_form) && <div className="muted">{[line.label_strength, line.dosage_form].filter(Boolean).join(' / ')}</div>}
            {line.code && <div className="rx-code muted">{line.code_system?.toUpperCase()} {line.code}</div>}
          </div>
          <div>
            {[doseLabel(line), line.route, line.frequency].filter(Boolean).join(' / ') || t('Directions not entered', 'ยังไม่ได้ระบุวิธีใช้')}
            {line.raw_text && <div className="muted">{line.raw_text}</div>}
          </div>
        </li>
      ))}
    </ul>
  );
}

export function PrescriptionBatch({ batch, held, holdRouting, prescriber, replacesAt, t, checks, bare }: {
  batch: Batch; held?: Action; holdRouting?: string; prescriber: string; replacesAt?: string; t: Translate; checks?: LineChecks;
  /** The only batch: its prescriber and time are in the panel heading, so the batch has no box or heading of its own. */
  bare?: boolean;
}) {
  return (
    <article className={`rx-batch stack${bare ? ' rx-batch-bare' : ''}`} aria-label={bare ? t('Order batch', 'ชุดใบสั่งยา') : undefined}>
      {bare ? held && <span className="badge rx-attention">{t('Revision requested', 'ขอแก้ไขแล้ว')}</span> : <div className="rx-row">
        <div className="rx-grow">
          <h3 title={batch.item_id}>{t('Order batch', 'ชุดใบสั่งยา')}</h3>
          <div className="muted">{t('Prescriber', 'ผู้สั่งยา')} · {prescriber} · {timeLabel(batch.available_at, t)}</div>
        </div>
        {held && <span className="badge rx-attention">{t('Revision requested', 'ขอแก้ไขแล้ว')}</span>}
      </div>}
      {batch.supersedes_item_id && <div className="muted rx-reference" title={batch.supersedes_item_id}>
        {replacesAt ? `${t('Replaces the batch from', 'แทนที่ชุดใบสั่งยาเมื่อ')} ${timeLabel(replacesAt, t)}` : t('Replaces an earlier batch', 'แทนที่ชุดใบสั่งยาก่อนหน้า')}
      </div>}
      <MedicineList lines={batch.entries ?? []} t={t} checks={checks} />
      {held && <div className="rx-hold-note">
        <strong>{t('Reason for revision', 'เหตุผลที่ขอแก้ไข')}</strong>
        <p>{held.reason}</p>
        {holdRouting && <p>{holdRouting}</p>}
        <span className="muted">{timeLabel(held.created_at, t)}</span>
      </div>}
    </article>
  );
}

type Change = { before?: Medication; after?: Medication; kind: 'unchanged' | 'changed' | 'removed' | 'added' };

function identity(line: Medication) {
  return line.code && line.code_system ? `${line.code_system}:${line.code}`
    : (line.generic_name || line.name).trim().toLowerCase();
}

function lineValues(line: Medication) {
  return JSON.stringify([line.name, line.generic_name, line.code, line.code_system, line.dose_value,
    line.dose_unit, line.route, line.frequency, line.label_strength, line.dosage_form, line.raw_text]);
}

function changes(before: Medication[], after: Medication[]): Change[] {
  const remaining = new Map(after.map((line, index) => [index, line]));
  const exact = before.map((line): Change => ({ before: line, kind: 'removed' }));
  for (const change of exact) {
    const same = [...remaining].find(([, line]) => lineValues(line) === lineValues(change.before!));
    if (!same) continue;
    remaining.delete(same[0]);
    change.after = same[1];
    change.kind = 'unchanged';
  }
  for (const change of exact.filter((row) => row.kind === 'removed')) {
    const replacement = [...remaining].find(([, line]) => identity(line) === identity(change.before!));
    if (!replacement) continue;
    remaining.delete(replacement[0]);
    change.after = replacement[1];
    change.kind = 'changed';
  }
  return [...exact, ...[...remaining.values()].map((after): Change => ({ after, kind: 'added' }))];
}

export function RevisionComparison({ previousId, previous, replacement, hold, t }: {
  previousId: string; previous?: Batch; replacement: Batch; hold?: Action; t: Translate;
}) {
  const labels = {
    unchanged: t('Unchanged', 'ไม่เปลี่ยนแปลง'), changed: t('Changed', 'เปลี่ยนแปลง'),
    removed: t('Removed', 'นำออก'), added: t('Added', 'เพิ่ม'),
  };
  const comparison = previous ? changes(previous.entries ?? [], replacement.entries ?? []) : [];
  const changedDoses = comparison.flatMap(({ before, after }) => before && after && doseLabel(before) && doseLabel(after) && doseLabel(before) !== doseLabel(after)
    ? [{ name: after.name, previous: doseLabel(before), current: doseLabel(after) }] : []);
  return (
    <div className="stack compact">
    {changedDoses.length > 0 && <ul className="clean-list rx-dose-changes">
      {changedDoses.map((row, index) => <li key={index}><strong>{row.name}</strong> · {t('Dose', 'ขนาดยา')} {row.previous} → {row.current}</li>)}
    </ul>}
    <details className="rx-details">
      <summary>{t('Compare prescription versions', 'เปรียบเทียบใบสั่งยาแต่ละฉบับ')}</summary>
      <div className="stack rx-details-body">
        {hold?.reason && <div className="rx-hold-note"><strong>{t('Original revision request', 'คำขอแก้ไขเดิม')}</strong><p>{hold.reason}</p></div>}
        <div className="rx-comparison-head">
          <div title={previousId}><strong>{t('Previous batch', 'ชุดเดิม')}</strong>{previous && <div className="muted">{timeLabel(previous.available_at, t)}</div>}</div>
          <div title={replacement.item_id}><strong>{t('Replacement batch', 'ชุดฉบับแก้ไข')}</strong><div className="muted">{timeLabel(replacement.available_at, t)}</div></div>
        </div>
        {previous ? <div className="stack">
          {comparison.map((row, index) => (
            <div className={`rx-change${row.kind === 'unchanged' ? '' : ' rx-change-highlight'}`} key={index}>
              <span className="badge">{labels[row.kind]}</span>
              <div className="rx-comparison-head">
                {row.before ? <MedicineList lines={[row.before]} t={t} /> : <span className="muted">{t('No previous line', 'ไม่มีรายการเดิม')}</span>}
                {row.after ? <MedicineList lines={[row.after]} t={t} /> : <span className="muted">{t('No replacement line', 'ไม่มีรายการในฉบับแก้ไข')}</span>}
              </div>
            </div>
          ))}
        </div> : <p className="muted">{t('The previous batch is not available in this timeline.', 'ไม่พบชุดใบสั่งยาเดิมในประวัตินี้')}</p>}
      </div>
    </details>
    </div>
  );
}
