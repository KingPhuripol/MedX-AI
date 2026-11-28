'use client';

import { useId, useRef, useState, type FormEvent } from 'react';
import { useQuery } from '@tanstack/react-query';
import { api, ApiError, errorMessage, key, type Schema, type Translate } from '@/lib/api';
import { useEncounter } from '@/components/case-context';
import { diagnosisRecords, DiagnosisSummary } from '@/components/diagnosis';
import { MedicationEvidenceEditor } from '@/components/nurse/forms';
import { ReviewForm } from '@/components/review-form';
import { useStaffName } from '@/components/staff-names';
import { isActiveClinicalVisit } from '@/lib/medication-evidence';
import { PrescriptionBatch, RevisionComparison, timeLabel } from './pharmacy/prescriptions';
import { AlertList, ClinicalContext, evidenceLabeler, ScreeningOutput, ScreeningSummary } from './pharmacy/screening';
import './pharmacy/pharmacy.css';

type Action = Schema<'EncounterActionView'>;
type Option = Schema<'WorkflowCommandOption'>;
type Batch = Schema<'MedicationList'>;
type WorkTarget = { workId: string; revision: number };
type HoldTarget = WorkTarget & { orderId: string };
type ReviewTarget = WorkTarget & { checkpointId: string };

function sameWork(option: Option | undefined, target: WorkTarget) {
  return option?.work_item_id === target.workId && option.expected_revision === target.revision;
}

function failureText(code: string, t: Translate) {
  switch (code) {
    case 'compile_failed': return t('The screening graph could not be built.', 'ไม่สามารถสร้างกราฟเพื่อคัดกรองยาได้');
    case 'reader_failed': return t('A screening input could not be read.', 'ไม่สามารถอ่านข้อมูลที่ใช้คัดกรองได้');
    case 'graph_failed': return t('The screening run failed.', 'การประมวลผลเพื่อคัดกรองล้มเหลว');
    case 'review_output_missing': return t('The screening run produced no reviewable result.', 'การคัดกรองไม่สร้างผลลัพธ์ที่ทบทวนได้');
    default: return t('Screening could not be completed.', 'ไม่สามารถคัดกรองยาให้เสร็จได้');
  }
}

function ReviewReceipt({ action, reviewer, t }: { action: Action; reviewer: string; t: Translate }) {
  return <article className="rx-receipt stack">
    <div className="rx-row"><h3>{t('Pharmacy review recorded', 'บันทึกผลทบทวนยาแล้ว')}</h3><time className="muted" dateTime={action.created_at}>{timeLabel(action.created_at, t)}</time></div>
    <dl className="rx-meta">
      <div><dt>{t('Reviewer', 'ผู้ทบทวน')}</dt><dd>{reviewer}</dd></div>
      <div><dt>{t('Reviewed batches', 'ชุดใบสั่งยาที่ทบทวน')}</dt><dd>{action.reviewed_order_ids?.length ?? 0}</dd></div>
    </dl>
    <details className="rx-details"><summary>{t('Evidence reference', 'ข้อมูลอ้างอิงของหลักฐาน')}</summary>
      <dl className="rx-meta rx-details-body">
        {!!action.reviewed_order_ids?.length && <div><dt>{t('Batch IDs', 'รหัสชุดใบสั่งยา')}</dt><dd className="rx-code">{action.reviewed_order_ids.join(', ')}</dd></div>}
        {action.graph_id && <div><dt>{t('Screening graph', 'กราฟคัดกรองยา')}</dt><dd className="rx-code">{action.graph_id}</dd></div>}
        {action.confirmation_item_id && <div><dt>{t('Decision record', 'บันทึกผลการทบทวน')}</dt><dd className="rx-code">{action.confirmation_item_id}</dd></div>}
        {action.snapshot_hash && <div><dt>Snapshot</dt><dd className="rx-code">{action.snapshot_hash}</dd></div>}
      </dl>
    </details>
  </article>;
}

export function PharmacyPanel() {
  const { user, workflow, timeline, checkpoints, t, runCommand } = useEncounter();
  const staffName = useStaffName();
  const evidenceLabel = evidenceLabeler(timeline, t);
  const reasonId = useId();
  const [holdTarget, setHoldTarget] = useState<HoldTarget | null>(null);
  const [holdReason, setHoldReason] = useState('');
  const [reviewTarget, setReviewTarget] = useState<ReviewTarget | null>(null);
  const [busy, setBusy] = useState<'hold' | 'review' | 'retry' | null>(null);
  const [requestError, setRequestError] = useState<{ action: 'hold' | 'retry'; message: string } | null>(null);
  const [lastReceipt, setLastReceipt] = useState<Action | null>(null);
  const [checked, setChecked] = useState<Set<string>>(() => new Set());
  const signoffRef = useRef<HTMLElement>(null);
  const encounterId = workflow.encounter.encounter_id;
  const records = workflow.actions ?? [];
  const orders = new Map(timeline.filter((item): item is Batch => item.data_type === 'MedicationList'
    && item.encounter_id === encounterId && item.list_kind === 'new_order').map((item) => [item.item_id, item]));
  const activeIds = workflow.active_order_ids ?? [];
  const heldOrders = new Map(records.filter((action) => action.kind === 'hold_prescription' && action.order_item_id
    && !records.some((later) => later.kind === 'order_revised' && later.related_action_id === action.action_id))
    .map((action) => [action.order_item_id, action]));
  const review = workflow.reviews?.find((attempt) => attempt.stage === 't3');
  const task = workflow.work_items.find((item) => item.kind === 'pharmacy_review' && item.compile_job_id === review?.job_id
    && (item.status === 'open' || item.status === 'blocked'));
  const hold = workflow.available_commands?.find((option) => option.kind === 'hold_prescription' && option.work_item_id === task?.work_item_id);
  const record = workflow.available_commands?.find((option) => option.kind === 'record_pharmacy_review' && option.work_item_id === task?.work_item_id);
  const retry = workflow.available_commands?.find((option) => option.kind === 'retry_stage' && option.work_item_id === task?.work_item_id);
  const checkpoint = checkpoints.find((item) => item.reviewer_role === 'pharmacist' && item.status === 'waiting'
    && item.graph_id === review?.graph_id && item.node_id === review.checkpoint_node_id);
  const hasReportGraph = review && (review.last_usable_graph_id === review.graph_id
    || review.failure_code === 'review_output_missing' || review.failure_code === 'graph_failed');
  const currentGraphId = (checkpoint || hasReportGraph) ? review?.graph_id : undefined;
  const priorGraphId = review?.last_usable_graph_id !== review?.graph_id ? review?.last_usable_graph_id : undefined;
  const graph = useQuery({
    queryKey: ['pharmacy', user.user_id, 'graph', currentGraphId],
    queryFn: ({ signal }) => api.get<Schema<'GraphDetail'>>(`/graphs/${key(currentGraphId!)}`, signal),
    enabled: !!currentGraphId,
  });
  const basis = useQuery({
    queryKey: ['pharmacy', user.user_id, 'snapshot', currentGraphId],
    queryFn: ({ signal }) => api.get<Schema<'Snapshot'>>(`/graphs/${key(currentGraphId!)}/snapshot`, signal),
    enabled: !!currentGraphId,
    staleTime: Infinity,
  });
  const priorGraph = useQuery({
    queryKey: ['pharmacy', user.user_id, 'previous', priorGraphId],
    queryFn: ({ signal }) => api.get<Schema<'GraphDetail'>>(`/graphs/${key(priorGraphId!)}`, signal),
    enabled: !!priorGraphId,
    staleTime: Infinity,
  });
  const result = (checkpoint?.outputs ?? graph.data?.outputs)?.find((output) => output.output_type === 'MedicationIssues');
  const previousResult = priorGraph.data?.outputs.find((output) => output.output_type === 'MedicationIssues');
  const alertReports = new Map<string, Schema<'Alerts'>>();
  if (review?.graph_id) {
    for (const report of workflow.alerts ?? []) {
      if (workflow.alert_graph_ids?.[report.output_id]?.includes(review.graph_id) ?? report.graph_id === review.graph_id) {
        alertReports.set(report.output_id, report);
      }
    }
  }
  for (const output of [...(graph.data?.outputs ?? []), ...(checkpoint?.outputs ?? [])]) {
    if (output.output_type === 'Alerts') alertReports.set(output.output_id, output);
  }
  const redFlags = [...alertReports.values()].flatMap((report) => report.alerts ?? []);
  const successReceipts = records.filter((action) => action.kind === 'pharmacy_review_recorded');
  if (lastReceipt?.kind === 'pharmacy_review_recorded' && lastReceipt.encounter_id === encounterId
    && !successReceipts.some((action) => action.action_id === lastReceipt.action_id)) successReceipts.push(lastReceipt);
  const currentReceipt = successReceipts.find((action) => action.graph_id === review?.graph_id);
  const priorReceipts = successReceipts.filter((action) => action.action_id !== currentReceipt?.action_id).reverse();
  const signed = successReceipts.some((action) => action.graph_id === checkpoint?.graph_id);
  const staleText = t('This review changed. Reopen the action for the latest screening report.', 'ผลการทบทวนเปลี่ยนแปลง โปรดเปิดรายการใหม่เพื่อใช้ผลคัดกรองล่าสุด');
  const hasCurrentBasis = !!(currentGraphId && basis.data);
  const mayConfirm = !!(record && checkpoint && result && !signed && hasCurrentBasis);
  const selectedBatch = holdTarget ? orders.get(holdTarget.orderId) : undefined;
  const holdIsCurrent = !!(holdTarget && selectedBatch && sameWork(hold, holdTarget)
    && hold?.order_item_ids?.includes(holdTarget.orderId) && hasCurrentBasis);
  const currentReviewForm = !!(reviewTarget && mayConfirm && sameWork(record, reviewTarget)
    && checkpoint?.checkpoint_id === reviewTarget.checkpointId);
  const eligibleHoldIds = hasCurrentBasis && hold
    ? (hold.order_item_ids ?? []).filter((id) => orders.has(id)) : [];
  const statusLabel = mayConfirm ? t('Ready for review', 'พร้อมทบทวน')
    : currentReceipt ? t('Recorded', 'บันทึกแล้ว')
      : heldOrders.size ? t('Awaiting revision', 'รอฉบับแก้ไข')
        : review?.failure_code ? t('Screening failed', 'คัดกรองไม่สำเร็จ')
          : review ? t('Review pending', 'รอผลทบทวน') : t('No screening yet', 'ยังไม่มีผลคัดกรอง');
  const criticalAlerts = redFlags.filter((alert) => alert.severity === 'critical');
  const replacementBatches = activeIds.filter(id => !!orders.get(id)?.supersedes_item_id);

  const actionable = !reviewTarget && !holdTarget && (mayConfirm || eligibleHoldIds.length > 0);
  const lineKeys = activeIds.flatMap((id) => (orders.get(id)?.entries ?? []).map((_, index) => `${id}:${index}`));
  const checkedCount = lineKeys.filter((line) => checked.has(line)).length;
  function lineChecks(id: string) {
    if (!actionable) return undefined;
    return {
      checked: (index: number) => checked.has(`${id}:${index}`),
      toggle: (index: number) => setChecked((old) => {
        const next = new Set(old);
        if (!next.delete(`${id}:${index}`)) next.add(`${id}:${index}`);
        return next;
      }),
      problem: hold && eligibleHoldIds.includes(id) ? (index: number) => {
        openHold(hold, id);
        setHoldReason(`${orders.get(id)?.entries?.[index]?.name ?? ''}: `);
        requestAnimationFrame(() => signoffRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' }));
      } : undefined,
    };
  }

  const actorLabel = (id: string | null | undefined) => staffName(id, t('Prescriber not recorded', 'ไม่ได้บันทึกผู้สั่งยา'));

  function holdRouting(orderId: string) {
    const work = workflow.work_items.find((item) => item.kind === 'order_revision' && item.order_item_id === orderId
      && (item.status === 'open' || item.status === 'blocked'));
    if (work?.assignee_id) return `${t('Assigned to', 'มอบหมายให้')} ${actorLabel(work.assignee_id)}`;
    if (work?.blocked_reason === 'prescriber_unavailable') return t('The prescriber is unavailable. This request is unassigned.', 'ผู้สั่งยาไม่พร้อมรับงาน คำขอนี้ยังไม่ได้มอบหมาย');
    return undefined;
  }

  function openHold(option: Option, orderId: string) {
    setRequestError(null); setHoldReason(''); setReviewTarget(null);
    setHoldTarget({ orderId, workId: option.work_item_id, revision: option.expected_revision });
  }

  async function holdOrder(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!holdIsCurrent || !holdTarget || busy) return;
    if (!holdReason.trim()) { setRequestError({ action: 'hold', message: t('Enter a reason for the revision.', 'ระบุเหตุผลที่ขอแก้ไข') }); return; }
    setBusy('hold'); setRequestError(null);
    try {
      setLastReceipt(await runCommand('hold_prescription', {
        work_item_id: holdTarget.workId, expected_revision: holdTarget.revision, order_item_id: holdTarget.orderId, reason: holdReason.trim(),
      }));
      setHoldTarget(null); setHoldReason('');
    } catch (error) { setRequestError({ action: 'hold', message: errorMessage(error, t) }); }
    finally { setBusy(null); }
  }

  async function recordReview(decision: Schema<'DecisionRequest'>) {
    if (!currentReviewForm || !reviewTarget || busy) throw new ApiError(409, 'stale_work_item', staleText);
    setBusy('review');
    try {
      setLastReceipt(await runCommand('record_pharmacy_review', {
        work_item_id: reviewTarget.workId, expected_revision: reviewTarget.revision, decision,
      }));
      setReviewTarget(null);
    } finally { setBusy(null); }
  }

  async function retryScreening() {
    if (!retry || busy) return;
    setBusy('retry'); setRequestError(null);
    try { await runCommand('retry_stage', { work_item_id: retry.work_item_id }); }
    catch (error) { setRequestError({ action: 'retry', message: errorMessage(error, t) }); }
    finally { setBusy(null); }
  }

  return <div className="stack pharmacy-workspace">
    <ClinicalContext timeline={timeline} encounterId={encounterId} snapshot={basis.data} t={t} />
    {isActiveClinicalVisit(workflow) && <MedicationEvidenceEditor />}
    <div className="panel rx-workflow" aria-label={t('Prescription progress', 'สถานะใบสั่งยา')}>
      <span className="rx-phase"><span className="rx-phase-number">1</span>{t('Medication screening', 'คัดกรองยา')}</span>
      <span className="rx-phase-divider" aria-hidden/>
      <span className="rx-phase"><span className="rx-phase-number">2</span>{t('Pharmacist review', 'เภสัชกรทบทวน')}</span>
      <span className={`badge${currentReceipt ? ' badge-success' : mayConfirm ? ' badge-mint' : ' rx-attention'}`} role="status">{statusLabel}</span>
    </div>
    {criticalAlerts.length > 0 && <div className="rx-hold-note rx-critical" role="status">
      <strong>{t('Critical alerts in the current report', 'สัญญาณวิกฤตในรายงานปัจจุบัน')}</strong>
      <ul className="rx-critical-summary">{criticalAlerts.map((alert, index) => <li key={`${alert.rule_id}-${index}`}>{alert.message}</li>)}</ul>
    </div>}
    {replacementBatches.length > 0 && <p className="rx-hold-note rx-revision-status">
      <strong>{t('Prescriber revised the order', 'ผู้สั่งยาแก้ไขใบสั่งยาแล้ว')}</strong> · {t('Compare versions in the prescription below.', 'ดูฉบับเปรียบเทียบในรายการใบสั่งยาด้านล่าง')}
    </p>}
    <div className="rx-work-columns">
      <section className="panel stack" aria-labelledby="rx-prescriptions">
        <header className="panel-header rx-row"><div><h2 id="rx-prescriptions">{t('Prescriptions', 'ใบสั่งยา')}</h2>
          <p className="muted">{t('Active order batches for this visit', 'ชุดใบสั่งยาปัจจุบันของการเข้ารับบริการครั้งนี้')}</p></div>
          {actionable && lineKeys.length > 0 ? <strong className="rx-checked" role="status">{t(`Checked ${checkedCount}/${lineKeys.length}`, `ตรวจสอบแล้ว ${checkedCount}/${lineKeys.length} รายการ`)}</strong>
            : <strong className="rx-count">{activeIds.length}</strong>}
        </header>
        <div className="rx-diagnosis">
          <h3>{t("Doctor's diagnosis", 'การวินิจฉัยของแพทย์')}</h3>
          <DiagnosisSummary records={diagnosisRecords(timeline, encounterId)} t={t} language={t('en', 'th')}
            since={activeIds.map((id) => orders.get(id)?.available_at).filter((at): at is string => !!at).sort().at(-1)} />
        </div>
        {!activeIds.length && <p className="muted">{t('No active prescription in this visit.', 'ยังไม่มีใบสั่งยาในครั้งนี้')}</p>}
        {activeIds.map((id) => {
          const batch = orders.get(id);
          const held = heldOrders.get(id) ?? (lastReceipt?.kind === 'hold_prescription' && lastReceipt.encounter_id === encounterId
            && lastReceipt.order_item_id === id ? lastReceipt : undefined);
          if (!batch) return <p className="rx-hold-note" key={id}>{t('Order details unavailable', 'ไม่พบรายละเอียดใบสั่งยา')} · <span className="rx-code">{id}</span></p>;
          const previousId = batch.supersedes_item_id;
          const replacement = records.find((action) => action.kind === 'order_revised' && action.replacement_item_id === id);
          const originalHold = records.find((action) => action.action_id === replacement?.related_action_id);
          return <div className="stack" key={id}>
            <PrescriptionBatch batch={batch} held={held} holdRouting={holdRouting(id)} prescriber={actorLabel(batch.ordered_by)} checks={lineChecks(id)}
              replacesAt={batch.supersedes_item_id ? orders.get(batch.supersedes_item_id)?.available_at : undefined} t={t} />
            {previousId && <RevisionComparison previousId={previousId} previous={orders.get(previousId)} replacement={batch} hold={originalHold} t={t} />}
          </div>;
        })}
      </section>
      <section className="panel stack" aria-labelledby="rx-screening">
        <header className="panel-header"><div><h2 id="rx-screening">{t('Medication screening', 'ผลคัดกรองยา')}</h2>
        </div></header>
        {!result && !review?.failure_code && <p className="muted" role="status">{review ? t('Screening in progress.', 'กำลังคัดกรองยา')
          : t('A screening report appears after an order is submitted.', 'ผลคัดกรองจะแสดงหลังส่งใบสั่งยา')}</p>}
        {currentGraphId && basis.isPending && <p className="muted" role="status">{t('Loading the screening evidence…', 'กำลังโหลดหลักฐานการคัดกรอง…')}</p>}
        {(graph.isError || basis.isError) && <div className="rx-hold-note" role="alert">
          <p>{errorMessage(graph.error ?? basis.error, t)}</p>
          <button className="btn btn-secondary" type="button" onClick={() => {
            if (graph.isError) void graph.refetch();
            if (basis.isError) void basis.refetch();
          }}>{t('Reload screening evidence', 'โหลดหลักฐานการคัดกรองอีกครั้ง')}</button>
        </div>}
        {!!redFlags.length && <div className="stack"><h3>{t('Red flags in this review', 'สัญญาณอันตรายในการทบทวนครั้งนี้')}</h3><AlertList alerts={redFlags} label={evidenceLabel} t={t} /></div>}
        {result && <ScreeningSummary result={result} t={t} />}
        {result && <ScreeningOutput result={result} label={evidenceLabel} t={t} />}
        {priorGraphId && <details className="rx-details">
          <summary>{t('Previous screening report', 'ผลคัดกรองก่อนหน้า')}</summary>
          <div className="stack rx-details-body">
            <p className="rx-hold-note">{t('This report is from an earlier assessment. Review requires the current screening.', 'ผลนี้มาจากการประเมินก่อนหน้า ต้องใช้ผลคัดกรองปัจจุบันในการทบทวน')}</p>
            <span className="rx-code muted">{priorGraphId}</span>
            {priorGraph.isError ? <p role="alert">{errorMessage(priorGraph.error, t)}</p>
              : previousResult ? <ScreeningOutput result={previousResult} label={evidenceLabel} t={t} />
                : <p className="muted">{priorGraph.isPending ? t('Loading previous report…', 'กำลังโหลดผลคัดกรองก่อนหน้า…')
                  : t('No medication screening found in this earlier assessment.', 'ไม่พบผลคัดกรองยาในการประเมินก่อนหน้านี้')}</p>}
          </div>
        </details>}
        {review && <details className="rx-details"><summary>{t('Screening graph reference', 'ข้อมูลอ้างอิงกราฟคัดกรอง')}</summary>
          <p className="rx-details-body muted rx-code">{review.graph_id}</p>
        </details>}
      </section>
    </div>
    {actionable && <div className="inline rx-controls rx-action-bar">
      {lineKeys.length > 0 && <span className="rx-bar-count muted">{t(`Checked ${checkedCount} of ${lineKeys.length} medicines`, `ตรวจสอบแล้ว ${checkedCount} จาก ${lineKeys.length} รายการ`)}</span>}
      {hold && eligibleHoldIds.length === 1 && <button className="btn btn-secondary rx-revise" type="button" disabled={!!busy} onClick={() => { openHold(hold, eligibleHoldIds[0]); requestAnimationFrame(() => signoffRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' })); }}>
        {t('Request revision', 'ขอแก้ไขใบสั่งยา')}
      </button>}
      {hold && eligibleHoldIds.length > 1 && <details className="rx-details rx-select-batch">
        <summary>{t('Request revision', 'ขอแก้ไขใบสั่งยา')}</summary>
        <ul className="clean-list rx-details-body">{eligibleHoldIds.map((id) => <li key={id}>
          <button className="btn btn-secondary" type="button" disabled={!!busy} onClick={() => openHold(hold, id)}>
            {orders.get(id)?.entries?.map((line) => line.name).join(', ') || t('Order batch', 'ชุดใบสั่งยา')}
          </button>
        </li>)}</ul>
      </details>}
      {mayConfirm && record && checkpoint && <button className="btn btn-primary" type="button" disabled={!!busy} onClick={() => {
        setRequestError(null); setReviewTarget({ workId: record.work_item_id, revision: record.expected_revision, checkpointId: checkpoint.checkpoint_id });
        requestAnimationFrame(() => signoffRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' }));
      }}>{t('Review screening results', 'ทบทวนผลคัดกรองยา')}</button>}
    </div>}
    <section ref={signoffRef} className="panel stack rx-review-panel" aria-labelledby="rx-signoff">
      <header className="panel-header"><h2 id="rx-signoff">{t('Clinical review', 'ทบทวนใบสั่งยาโดยเภสัชกร')}</h2>
      </header>
      {basis.data && <p className="muted rx-assessment">{t('Screening assessment', 'การประเมินที่ใช้คัดกรอง')} · {timeLabel(basis.data.assessment_time, t)}</p>}
      {currentReceipt && <ReviewReceipt action={currentReceipt} reviewer={actorLabel(currentReceipt.actor_id)} t={t} />}
      {heldOrders.size > 0 && <p className="rx-hold-note" role="status">{t('Waiting for the prescriber to revise the held batch. A replacement starts a new screening.', 'รอผู้สั่งยาแก้ไขชุดใบสั่งยาที่ส่งกลับ ฉบับแก้ไขจะเริ่มการคัดกรองใหม่')}</p>}
      {review?.failure_code && <div className="rx-hold-note" role="status">
        <p>{failureText(review.failure_code, t)}</p>
        {retry && <button className="btn btn-secondary" type="button" disabled={!!busy} onClick={() => void retryScreening()}>
          {busy === 'retry' ? t('Requesting retry…', 'กำลังขอลองใหม่…') : t('Retry screening', 'ลองคัดกรองอีกครั้ง')}
        </button>}
        {requestError?.action === 'retry' && <p className="notice notice-error" role="alert">{requestError.message}</p>}
      </div>}
      {holdTarget && <form onSubmit={holdOrder} className="stack rx-action" aria-labelledby="rx-hold-title">
        <h3 id="rx-hold-title">{t('Request prescription revision', 'ขอแก้ไขใบสั่งยา')}</h3>
        <p title={holdTarget.orderId}>{t('Order batch', 'ชุดใบสั่งยา')} · {selectedBatch?.entries?.map((line) => line.name).join(', ') || t('Order details unavailable', 'ไม่พบรายละเอียดใบสั่งยา')}</p>
        <p>{t('Recorded prescriber', 'ผู้สั่งยาที่บันทึกไว้')} · {actorLabel(selectedBatch?.ordered_by)}</p>
        {!holdIsCurrent && <p className="rx-hold-note" role="alert">{staleText}</p>}
        <label className="field" htmlFor={reasonId}>{t('Reason for revision', 'เหตุผลที่ขอแก้ไข')}
          <textarea id={reasonId} value={holdReason} onChange={(event) => setHoldReason(event.target.value)}
            autoFocus required maxLength={4000} rows={4} disabled={busy === 'hold'} />
        </label>
        {requestError?.action === 'hold' && <p className="notice notice-error" role="alert">{requestError.message}</p>}
        <div className="inline">
          <button className="btn btn-danger" type="submit" disabled={!holdIsCurrent || !!busy || !holdReason.trim()}>{busy === 'hold' ? t('Sending…', 'กำลังส่ง…') : t('Send revision request', 'ส่งคำขอแก้ไข')}</button>
          <button className="btn btn-secondary" type="button" disabled={!!busy} onClick={() => { setHoldTarget(null); setRequestError(null); }}>{t('Cancel', 'ยกเลิก')}</button>
        </div>
      </form>}
      {lastReceipt?.kind === 'hold_prescription' && lastReceipt.encounter_id === encounterId && lastReceipt.order_item_id
        && activeIds.includes(lastReceipt.order_item_id) && (
        <div className="rx-receipt" role="status">
          <strong>{t('Revision requested', 'ส่งคำขอแก้ไขแล้ว')}</strong>
          <p>{t('Order batch', 'ชุดใบสั่งยา')} · <span className="rx-code">{lastReceipt.order_item_id}</span></p>
          <p>{holdRouting(lastReceipt.order_item_id) || `${t('Recorded prescriber', 'ผู้สั่งยาที่บันทึกไว้')} · ${actorLabel(orders.get(lastReceipt.order_item_id)?.ordered_by)}`}</p>
          <p>{t('Reason', 'เหตุผล')} · {lastReceipt.reason}</p>
        </div>
      )}
      {reviewTarget && <div className="stack rx-action">
        {currentReviewForm && checkpoint && record ? <>
          <p><strong>{t('Batches covered by this review', 'ชุดใบสั่งยาที่อยู่ในการทบทวนนี้')}</strong> <span className="rx-code">{record.order_item_ids?.join(', ')}</span></p>
          <p className="muted">{t('Use the current report and screening snapshot to assess these results.', 'ใช้รายงานและหลักฐานการคัดกรองล่าสุดเพื่อประเมินผล')}</p>
          <ReviewForm key={`${reviewTarget.checkpointId}-${reviewTarget.revision}`} checkpoint={checkpoint} onSubmit={recordReview}
            submitLabel={t('Record pharmacy review', 'บันทึกการทบทวนใบสั่งยา')} disabled={!!busy} />
        </> : <p className="rx-hold-note" role="alert">{staleText}</p>}
        <div><button className="btn btn-secondary" type="button" disabled={!!busy} onClick={() => setReviewTarget(null)}>{t('Close review form', 'ปิดแบบทบทวน')}</button></div>
      </div>}
      {!mayConfirm && !currentReceipt && !heldOrders.size && !reviewTarget && !review?.failure_code && <p className="muted">{result
        ? !hasCurrentBasis ? t('Load the screening evidence before recording a review.', 'ต้องโหลดหลักฐานการคัดกรองก่อนบันทึกผล')
          : t('Review recording is currently unavailable for this visit.', 'ขณะนี้ยังบันทึกผลทบทวนใบสั่งยาสำหรับครั้งนี้ไม่ได้')
        : t('A current, reviewable screening is required to record this review.', 'ต้องมีผลคัดกรองล่าสุดที่พร้อมทบทวนก่อนบันทึกผล')}</p>}
      {!!priorReceipts.length && <details className="rx-details"><summary>{t('Previous pharmacy reviews', 'ประวัติการทบทวนโดยเภสัชกร')} ({priorReceipts.length})</summary>
        <div className="stack rx-details-body">{priorReceipts.map((action) => <ReviewReceipt key={action.action_id} action={action} reviewer={actorLabel(action.actor_id)} t={t} />)}</div>
      </details>}
    </section>
  </div>;
}
