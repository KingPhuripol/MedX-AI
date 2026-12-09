'use client';

import { useRef, useState, type FormEvent } from 'react';
import { errorMessage, type Schema, type Translate } from '@/lib/api';
import { DEPARTMENT_OPTIONS, departmentLabel } from '@/lib/department';
import { News2Score, news2Band } from './news2';
import { useLocale } from './providers';
import { alertMessage } from '@/lib/alerts';

type Checkpoint = Schema<'Checkpoint'>;
export type ReviewOutput = Checkpoint['outputs'][number];
type Decision = Schema<'Decision'>;

export function OutputLabel(output: ReviewOutput, t: Translate) {
  switch (output.output_type) {
    case 'DepartmentSuggestion': return t('Department suggestion', 'คำแนะนำแผนก');
    case 'CareSuggestion': return t('Care suggestion', 'คำแนะนำการดูแล');
    case 'MedicationIssues': return t('Medication screening', 'ผลคัดกรองยา');
    case 'CaseSummary': return t('Case summary', 'สรุปเคส');
    case 'Findings': return t('Clinical findings', 'ผลที่ตรวจพบ');
    case 'ImageTokens': return t('Image analysis', 'ข้อมูลการวิเคราะห์ภาพ');
    case 'Abstention': return t('Insufficient evidence', 'ข้อมูลไม่เพียงพอ');
    case 'Alerts': return t('Clinical alerts', 'สัญญาณเตือนทางคลินิก');
  }
}

function valueText(value: unknown): string {
  if (typeof value === 'string' || typeof value === 'number') return String(value);
  if (Array.isArray(value)) return value.map(valueText).filter(Boolean).join(' · ');
  if (value && typeof value === 'object') {
    return Object.entries(value).map(([key, item]) => `${key.replaceAll('_', ' ')}: ${valueText(item)}`).join(' · ');
  }
  return '';
}

export function OutputDetails({ output, compactNews2 }: { output: ReviewOutput; compactNews2?: boolean }) {
  const { t } = useLocale();
  switch (output.output_type) {
    case 'DepartmentSuggestion': return <><p><strong>{departmentLabel(output.department, t)}</strong></p><p>{output.rationale}</p></>;
    case 'CareSuggestion': return <><p>{output.rationale}</p><p>{valueText(output.initial_care)}</p>
      {!!output.suggested_tests?.length && <p><strong>{t('Suggested tests', 'การตรวจที่แนะนำ')}</strong> {valueText(output.suggested_tests)}</p>}
      {!!output.missing_data?.length && <p className="muted">{valueText(output.missing_data)}</p>}</>;
    case 'Abstention': return <div className="notice"><p>{output.reason}</p><p>{valueText(output.missing_data)}</p></div>;
    case 'Alerts': return <>
      {output.early_warning && <News2Score score={output.early_warning} t={t} compact={compactNews2 || (output.early_warning.complete && news2Band(output.early_warning) === 'low')}/>}
      {output.alerts?.length ? <ul className="clean-list">{output.alerts.map((alert, i) => <li key={`${alert.rule_id}-${i}`}>
        <span className={`badge ${alert.severity === 'critical' ? 'badge-danger' : alert.severity === 'info' ? '' : 'badge-warm'}`}>{t(alert.severity, { critical: 'วิกฤต', warning: 'เฝ้าระวัง', info: 'ข้อมูล' }[alert.severity])}</span> {alertMessage(alert, t)}
      </li>)}</ul> : <p className="muted">{t('No alert was emitted by this rules run.', 'การประมวลผลกฎครั้งนี้ไม่มีสัญญาณเตือน')}</p>}
    </>;
    case 'MedicationIssues': return <p>{t('Issues flagged', 'ประเด็นที่ตรวจพบ')} <strong>{output.issues?.length || 0}</strong></p>;
    default: return <p>{'summary' in output ? valueText(output.summary) : 'findings' in output ? valueText(output.findings) : ''}</p>;
  }
}

type Choice = { decision: Decision | ''; department?: string; rationale?: string };

/** The edit starts from the suggested department only when it is a referral code staff can pick. */
const startingDepartment = (department: string) => (DEPARTMENT_OPTIONS as readonly string[]).includes(department) ? department : '';

export function ReviewForm({ checkpoint, onSubmit, submitLabel, disabled }: {
  checkpoint: Checkpoint;
  onSubmit: (body: Schema<'DecisionRequest'>) => Promise<unknown>;
  submitLabel?: string;
  disabled?: boolean;
}) {
  return <Decisions key={checkpoint.checkpoint_id} {...{ checkpoint, onSubmit, submitLabel, disabled }}/>;
}

function Decisions({ checkpoint, onSubmit, submitLabel, disabled }: {
  checkpoint: Checkpoint;
  onSubmit: (body: Schema<'DecisionRequest'>) => Promise<unknown>;
  submitLabel?: string;
  disabled?: boolean;
}) {
  const { t } = useLocale();
  const [choices, setChoices] = useState<Record<string, Choice>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState(false);
  const editedIds = useRef<Record<string, string>>({});
  const errorRef = useRef<HTMLParagraphElement>(null);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true); setError('');
    const form = new FormData(event.currentTarget);
    try {
      const body: Schema<'DecisionRequest'> = {
        reviews: checkpoint.outputs.map(output => {
          const choice = choices[output.output_id];
          if (!choice?.decision) throw new Error(t('Choose a decision for every result.', 'เลือกผลการทบทวนให้ครบทุกผล'));
          const base = { output_id: output.output_id, decision: choice.decision };
          if (choice.decision !== 'edit') return base;
          const output_id = editedIds.current[output.output_id] ??= `staff-${crypto.randomUUID()}`;
          if (output.output_type === 'DepartmentSuggestion') return { ...base, edited_output: {
            ...output, output_id, department: choice.department ?? startingDepartment(output.department),
            rationale: choice.rationale?.trim() || output.rationale,
          } };
          if (output.output_type === 'CareSuggestion') return { ...base, edited_output: {
            ...output, output_id, rationale: choice.rationale?.trim() || output.rationale,
          } };
          throw new Error(t('Choose confirm or reject for this output.', 'เลือกยืนยันหรือปฏิเสธผลนี้'));
        }),
        comment: String(form.get('comment') || '').trim() || null,
      };
      await onSubmit(body);
      setSaved(true);
    } catch (cause) {
      setError(cause instanceof Error && cause.name !== 'ApiError' ? cause.message : errorMessage(cause, t));
      requestAnimationFrame(() => errorRef.current?.focus());
    } finally { setBusy(false); }
  }

  return <form className="stack review-form" onSubmit={submit}>
    {checkpoint.outputs.map((output, index) => {
      const selected = choices[output.output_id];
      const editable = output.output_type === 'DepartmentSuggestion' || output.output_type === 'CareSuggestion';
      function change(patch: Partial<Choice>) {
        setChoices(previous => ({ ...previous, [output.output_id]: { ...(previous[output.output_id] || { decision: '' }), ...patch } }));
      }
      return <section className="review-output" key={output.output_id}>
        <h4>{OutputLabel(output, t)}</h4><OutputDetails output={output} compactNews2/>
        <label className="field">{t('Decision', 'ผลการทบทวน')} · {OutputLabel(output, t)}
          <select required value={selected?.decision || ''} name={`review-${index}`} onChange={event => change({ decision: event.target.value as Decision | '' })} disabled={busy || disabled || saved}>
            <option value="">{t('Choose a decision', 'เลือกผลการทบทวน')}</option>
            {(output.output_type !== 'DepartmentSuggestion' || startingDepartment(output.department)) && <option value="confirm">{t('Confirm', 'ยืนยัน')}</option>}<option value="reject">{t('Reject', 'ปฏิเสธ')}</option>
            {editable && <option value="edit">{t('Edit and confirm', 'แก้ไขและยืนยัน')}</option>}
          </select></label>
        {selected?.decision === 'edit' && editable && <div className="form-grid">
          {output.output_type === 'DepartmentSuggestion' && <label className="field">{t('Department', 'แผนก')}<select required value={selected.department ?? startingDepartment(output.department)} onChange={event => change({ department: event.target.value })}>
            <option value="">{t('Choose a department', 'เลือกแผนก')}</option>
            {DEPARTMENT_OPTIONS.map(code => <option key={code} value={code}>{departmentLabel(code, t)}</option>)}
          </select></label>}
          <label className="field">{t('Rationale', 'เหตุผล')}<textarea required value={selected.rationale ?? output.rationale} onChange={event => change({ rationale: event.target.value })}/></label>
        </div>}
      </section>;
    })}
    <label className="field">{t('Review comment (optional)', 'ความคิดเห็นเพิ่มเติม (ไม่บังคับ)')}<textarea name="comment" rows={2}/></label>
    {error && <p ref={errorRef} className="notice notice-error" role="alert" tabIndex={-1}>{error}</p>}
    <div className="inline review-buttons"><button className="btn btn-primary" disabled={disabled || busy || saved} type="submit">
      {saved ? t('Review saved', 'บันทึกผลแล้ว') : busy ? t('Saving…', 'กำลังบันทึก…') : submitLabel || t('Save review', 'บันทึกผลการทบทวน')}
    </button></div>
  </form>;
}
