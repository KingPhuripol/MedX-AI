'use client';

import { useQuery, useQueryClient } from '@tanstack/react-query';
import { ArrowLeft, ArrowRight, ChevronRight, Network, RotateCcw, TriangleAlert } from 'lucide-react';
import Link from 'next/link';
import { useRef, useState } from 'react';
import { api, ApiError, errorMessage, key, type Schema, type Timeline, type Translate } from '@/lib/api';
import { departmentLabel } from '@/lib/department';
import { EncounterProvider, type EncounterContext } from './case-context';
import { BlockedLabel, caseCode, displayDate, Failure, LabFlagLabel, labFlagTone, Loading, RoleLabel, WorkLabel } from './common';
import { AllergenList } from './allergen-list';
import { DiagnosisList } from './diagnosis';
import { DoctorPanel, MedicationContext, VisitVitals } from './doctor';
import { NursePanel } from './nurse';
import { PharmacyPanel } from './pharmacy';
import { recipientLabel } from './pharmacy/dispense';
import { useLocale } from './providers';
import { OutputDetails, OutputLabel } from './review-form';
import { useStaffName } from './staff-names';
import { useStaff } from './staff-shell';
import { patientOptions, useWorklist, workflowOptions } from './worklist';

const views = ['work', 'evidence', 'history'] as const;
export type View = typeof views[number];
const actionLabels: Record<string, [string, string]> = {
  encounter_opened: ['Encounter opened', 'เปิดการรับบริการ'], intake_retired: ['Intake moved to history', 'ย้ายการรับผู้ป่วยไปยังประวัติ'],
  nurse_handoff: ['Nurse handoff confirmed', 'ยืนยันส่งต่อโดยพยาบาล'], completed_no_medication: ['Completed without medication', 'เสร็จสิ้นโดยไม่สั่งยา'],
  hold_prescription: ['Sent for prescriber review', 'ส่งให้แพทย์ผู้สั่งยาทบทวน'], order_revised: ['Prescription revised', 'แก้ไขใบสั่งยาแล้ว'],
  pharmacy_review_recorded: ['Pharmacy review recorded', 'บันทึกการทบทวนยาแล้ว'], stage_retried: ['Processing retried', 'เริ่มประมวลผลใหม่'],
  patient_called: ['Patient called', 'เรียกผู้ป่วยแล้ว'], dispensed: ['Medicine handed over', 'ส่งมอบยาแล้ว'],
};
const stageLabels = (stage: string, t: Translate) => stage === 't1' ? t('Intake review', 'ทบทวนการคัดกรอง') : stage === 't2' ? t('Results review', 'ทบทวนผลตรวจ') : t('Pharmacy review', 'ทบทวนการสั่งยา');
const tabLabels: Record<View, [string, string]> = { work: ['Visit work', 'งานในเคส'], evidence: ['Clinical evidence', 'หลักฐานทางคลินิก'], history: ['Visit history', 'ประวัติเคส'] };
const itemLabels: Record<string, [string, string]> = {
  ClinicalText: ['Clinical note', 'บันทึกทางคลินิก'], Vitals: ['Vital signs', 'สัญญาณชีพ'],
  AllergyHistory: ['Allergy history', 'ประวัติการแพ้'], HomeMedicationReview: ['Home medication review', 'ทบทวนยาที่ใช้ประจำ'],
  MedicationList: ['Medication list', 'รายการยา'], LabSeries: ['Lab results', 'ผลตรวจทางห้องปฏิบัติการ'],
  CXRImage: ['Chest image', 'ภาพถ่ายทรวงอก'], ConfirmedResult: ['Staff review', 'การทบทวนโดยบุคลากร'],
  EncounterDiagnosis: ['Diagnosis', 'การวินิจฉัย'],
};

export function CaseHeading({ patient, workflow }: { patient: Schema<'Patient'>; workflow: Schema<'EncounterWorkflow'> }) {
  const { t, language } = useLocale();
  const { encounter } = workflow;
  const sex = { female: t('Female', 'หญิง'), male: t('Male', 'ชาย'), other: t('Other', 'อื่น ๆ'), unknown: null }[patient.sex];
  return <header className="case-heading">
    <span className="case-ref" title={encounter.encounter_id}>{caseCode(encounter.encounter_id)}</span>
    <h1>{patient.display_name}</h1>
    <p className="case-demographics">{[patient.age_years == null ? null : t(`${patient.age_years} years`, `${patient.age_years} ปี`), sex].filter(Boolean).join(' · ')}</p>
    <CaseStatus workflow={workflow} t={t}/>
    <div className="case-opened muted" title={`${t('Patient ID', 'เลขผู้ป่วย')} ${patient.patient_id}`}><span>{t('Opened', 'เปิดเคสเมื่อ')}</span><time dateTime={encounter.opened_at}>{displayDate(encounter.opened_at, language)}</time></div>
    <NextCase current={encounter.encounter_id}/>
  </header>;
}

/** Where the visit is now, named by who has it: the design's status chip next to the patient name. */
function CaseStatus({ workflow, t }: { workflow: Schema<'EncounterWorkflow'>; t: Translate }) {
  const active = workflow.work_items.filter(work => work.status === 'open' || work.status === 'blocked');
  const closed = workflow.actions.some(action => action.kind === 'completed_no_medication' || action.kind === 'pharmacy_review_recorded');
  const dispensed = workflow.actions.some(action => action.kind === 'dispensed');
  const kinds = new Set(active.map(work => work.kind));
  // A returned prescription leaves the pharmacy review blocked, so the open revision decides the label first.
  const [label, tone] = kinds.has('order_revision') ? [t('Prescription returned to doctor', 'ส่งกลับให้แพทย์แก้ไข'), 'badge-warm']
    : kinds.has('pharmacy_review') ? [t('Pharmacist reviewing', 'เภสัชกรกำลังตรวจ'), 'badge-info']
      : kinds.has('dispense') ? [t('Ready to dispense', 'รอจ่ายยา'), 'badge-info']
      : dispensed ? [t('Dispensed / completed', 'จ่ายยาแล้ว / เสร็จสิ้น'), 'badge-mint']
      : kinds.has('doctor_consult') || kinds.has('t2_review') ? [t('With the doctor', 'แพทย์กำลังตรวจ'), 'badge-info']
        : kinds.has('intake') || kinds.has('t1_review') ? [t('Nurse screening', 'พยาบาลกำลังคัดกรอง'), 'badge-info']
          : closed ? [t('Visit completed', 'เสร็จสิ้นแล้ว'), 'badge-mint']
            : workflow.encounter.retired_at ? [t('Previous intake', 'การรับผู้ป่วยครั้งก่อน'), 'badge-warm']
              : [t('Current intake', 'การรับผู้ป่วยปัจจุบัน'), 'badge-mint'];
  return <span className={`badge ${tone}`} role="status">{label}</span>;
}

/** The next encounter in the signed-in staff member's queue, in worklist order. */
function NextCase({ current }: { current: string }) {
  const { t } = useLocale();
  const { rows } = useWorklist();
  const index = rows.findIndex(row => row.id === current);
  const next = [...rows.slice(index + 1), ...rows.slice(0, Math.max(index, 0))].find(row => row.id !== current);
  if (!next) return null;
  const label = `${t('Next case', 'เคสถัดไป')} · ${caseCode(next.id)}`;
  return <Link className="btn btn-secondary case-next" href={`/encounters/${key(next.id)}`} aria-label={label}>
    {label}<ChevronRight size={16} aria-hidden/>
  </Link>;
}

export function CaseNavigation({ id, view, graphId }: { id: string; view: View | 'graph'; graphId?: string }) {
  const { t } = useLocale();
  const base = `/encounters/${key(id)}`;
  return <nav className="case-nav" aria-label={t('Encounter navigation', 'เมนูการรับบริการ')}>
    {views.map(tab => <Link key={tab} href={`${base}${tab === 'work' ? '' : `?view=${tab}`}`} aria-current={view === tab ? 'page' : undefined}>{t(...tabLabels[tab])}</Link>)}
    {graphId && <Link href={`${base}/graph/${key(graphId)}`} aria-current={view === 'graph' ? 'page' : undefined}>{t('Case Graph', 'Case Graph')}</Link>}
  </nav>;
}

export function Encounter({ id, view }: { id: string; view: View }) {
  const user = useStaff();
  const { t, language } = useLocale();
  const cache = useQueryClient();
  const wf = useQuery({ ...workflowOptions(id), refetchInterval: 20_000 });
  const pid = wf.data?.encounter.patient_id || '';
  const patient = useQuery({ ...patientOptions(pid), enabled: !!pid });
  const timeline = useQuery({ queryKey: ['timeline', pid], enabled: !!pid, queryFn: ({ signal }) => api.get<Timeline>(`/patients/${key(pid)}/timeline`, signal) });
  const waiting = useQuery({ queryKey: ['checkpoints', pid], enabled: !!pid, queryFn: ({ signal }) => api.get<Schema<'Checkpoint'>[]>(`/checkpoints?patient_id=${key(pid)}&status=waiting`, signal) });
  const writes = useRef(new Map<string, Record<string, unknown>>());
  const [retryError, setRetryError] = useState<unknown>();
  const [retrying, setRetrying] = useState<string>();

  async function invalidateAndSettle(queryKey: readonly unknown[]) {
    await cache.invalidateQueries({ queryKey });
    for (let attempt = 0; attempt < 5; attempt++) {
      const fetching = cache.getQueryCache().findAll({ queryKey, fetchStatus: 'fetching' });
      if (!fetching.length) break;
      await Promise.allSettled(fetching.map(query => query.promise));
    }
  }

  async function refresh() {
    return Promise.all([
      invalidateAndSettle(['workflow', id]), invalidateAndSettle(['checkpoint']),
      invalidateAndSettle(['checkpoints', pid]), invalidateAndSettle(['timeline', pid]),
      invalidateAndSettle(['work-items']), invalidateAndSettle(['patient', pid]),
      invalidateAndSettle(['patient-encounters', pid]),
    ]);
  }

  async function mutate<T>(path: string, payload: Record<string, unknown>, mutationKey?: string): Promise<T> {
    try {
      const result = await api.post<T>(path, payload);
      if (mutationKey) writes.current.delete(mutationKey);
      await refresh();
      return result;
    } catch (error) {
      if (error instanceof ApiError && error.status >= 400 && error.status < 500) {
        if (mutationKey) writes.current.delete(mutationKey);
        if (error.status === 409) await refresh();
      }
      throw error;
    }
  }

  if (wf.isPending) return <Loading/>;
  if (wf.isError && !wf.data) return <Failure error={wf.error} retry={() => void wf.refetch()}/>;
  if (!wf.data) return <Loading/>;
  if (patient.isError && !patient.data) return <Failure error={patient.error} retry={() => void patient.refetch()}/>;
  if (!patient.data) return <Loading/>;
  const workflow = wf.data;
  const scoped = timeline.data?.filter(item => item.encounter_id === id) || [];
  const selectableStages = (workflow.reviews || []).map(review => [review.graph_id, review.checkpoint_node_id].join(':'));
  const checkpoints = (waiting.data || []).filter(cp => selectableStages.includes(cp.checkpoint_id));
  const openWork = workflow.work_items.filter(item => item.status === 'open' || item.status === 'blocked');
  const retries = (workflow.available_commands || []).filter(option => option.kind === 'retry_stage');
  const stages = { nurse: 't1', doctor: 't2', pharmacist: 't3' };
  const roleStage = stages[user.role as keyof typeof stages];
  const graphId = (workflow.reviews?.find(review => review.stage === roleStage) ?? workflow.reviews?.at(-1))?.graph_id;
  const context: EncounterContext = {
    user, patient: patient.data, workflow, timeline: timeline.data || [], checkpoints, t, refresh,
    saveItem(values, options) {
      const params = new URLSearchParams();
      if (options?.expectedLatestItemId !== undefined) params.set('expected_latest_item_id', options.expectedLatestItemId ?? '');
      if (options?.useServerLabReportTime) params.set('use_server_lab_report_time', 'true');
      const query = params.toString();
      const signature = JSON.stringify(['item', id, values, query]);
      let payload = writes.current.get(signature);
      if (!payload) {
        payload = { ...values, item_id: values.item_id || `i-${crypto.randomUUID()}`, patient_id: pid, encounter_id: id,
          available_at: new Date().toISOString(), source: { kind: 'staff_entry' }, data_policy: 'local_only' };
        writes.current.set(signature, payload);
      }
      return mutate(`/patients/${key(pid)}/items${query ? `?${query}` : ''}`, payload, signature);
    },
    runCommand(kind, details = {}) {
      const option = workflow.available_commands?.find(candidate => candidate.kind === kind
        && (!details.work_item_id || details.work_item_id === candidate.work_item_id)
        && (details.expected_revision === undefined || details.expected_revision === candidate.expected_revision)
        && (kind !== 'hold_prescription' || candidate.order_item_ids?.includes(String(details.order_item_id))));
      if (!option) return Promise.reject(new ApiError(409, 'stale_work_item', 'Refresh the encounter to find current work.'));
      const body = { ...details, kind, work_item_id: option.work_item_id, expected_revision: option.expected_revision };
      const signature = JSON.stringify(['command', id, body]);
      let payload = writes.current.get(signature);
      if (!payload) { payload = { ...body, command_id: crypto.randomUUID() }; writes.current.set(signature, payload); }
      return mutate(`/encounters/${key(id)}/actions`, payload, signature);
    },
    decide(checkpoint, body) { return mutate(`/checkpoints/${key(checkpoint.checkpoint_id)}/decision`, body); },
  };
  async function retry(workItemId: string) {
    setRetrying(workItemId); setRetryError(undefined);
    try { await context.runCommand('retry_stage', { work_item_id: workItemId }); }
    catch (error) { setRetryError(error); }
    finally { setRetrying(undefined); }
  }

  return <EncounterProvider value={context}><div className="stack page-stack case-page">
    <Link href={view === 'history' ? `/history?patient=${key(pid)}` : '/worklist'} className="back-link"><ArrowLeft size={16} aria-hidden/>{view === 'history' ? t('Back to visit history', 'กลับไปยังประวัติการรับบริการ') : t('Back to worklist', 'กลับไปยังรายการงาน')}</Link>
    <CaseHeading patient={patient.data} workflow={workflow}/>
    <CaseNavigation {...{ id, view, graphId }}/>
    {wf.isError && <Failure error={wf.error} retry={() => void refresh()}/>}
    {view !== 'work' && timeline.isPending ? <Loading/>
      : view !== 'work' && timeline.isError && !timeline.data ? <Failure error={timeline.error} retry={() => void timeline.refetch()}/>
      : view === 'history' ? <EncounterHistory {...{ workflow, timeline: scoped, id, t, language, pid }}/> : view === 'evidence' ? <ClinicalEvidence {...{ workflow, timeline: scoped, id }}/>
      : <div className="stack">
          <Alerts workflow={workflow} omitGraphId={user.role === 'pharmacist' ? workflow.reviews?.find(review => review.stage === 't3')?.graph_id : undefined}/>
          {(waiting.isError || timeline.isError) && <Failure error={waiting.error || timeline.error} retry={() => void refresh()}/>}
          {waiting.isPending || timeline.isPending ? <Loading/> : user.role === 'nurse' ? <NursePanel/> : user.role === 'doctor' ? <DoctorPanel/> : user.role === 'pharmacist' ? <PharmacyPanel/> : <section className="panel"><h2>{t('Staff assignments', 'งานที่ได้รับมอบหมาย')}</h2><p className="muted">{t('This account can inspect assignments and retry processing.', 'บัญชีนี้สามารถตรวจสอบการมอบหมายและเริ่มประมวลผลใหม่ได้')}</p></section>}
          {(openWork.length > 0 || retries.length > 0) && <details className="panel assignment-details"><summary>{t('Current work assignments', 'งานที่ได้รับมอบหมาย')} <span className="badge">{openWork.length}</span></summary>
            {openWork.length === 0 ? <p className="muted">{t('No open work for this encounter.', 'ไม่มีงานคงค้างสำหรับการรับบริการนี้')}</p> : <ul className="clean-list status-list">{openWork.map(item => <li key={item.work_item_id}><strong>{WorkLabel(item.kind, t)}</strong><span className="muted">{RoleLabel(item.owner_role, t)}{item.assignee_id && ` · ${item.assignee_id}`}</span><span className={`badge ${item.status === 'open' ? 'badge-mint' : 'badge-warm'}`}>{item.status === 'open' ? t('Ready', 'พร้อมดำเนินการ') : BlockedLabel(item.blocked_reason, t)}</span></li>)}</ul>}
            {retries.map(option => <button type="button" className="btn btn-secondary" key={option.work_item_id} onClick={() => void retry(option.work_item_id)} disabled={!!retrying}><RotateCcw size={16} aria-hidden/>{retrying === option.work_item_id ? t('Retrying…', 'กำลังลองใหม่…') : t('Retry processing', 'ประมวลผลใหม่')}</button>)}
            {retryError !== undefined && <p className="notice notice-error" role="alert">{errorMessage(retryError, t)}</p>}
          </details>}
      </div>}
  </div></EncounterProvider>;
}

function GraphLinks({ workflow, id }: { workflow: Schema<'EncounterWorkflow'>; id: string }) {
  const { t } = useLocale();
  return <section className="panel stack"><div className="panel-header"><h2><Network size={19} aria-hidden/> {t('Case Graph', 'กราฟเคส')}</h2></div>
    {!workflow.reviews?.length && <p className="muted">{t('Processing attempts appear here after evidence is saved.', 'การประมวลผลจะแสดงที่นี่หลังบันทึกหลักฐาน')}</p>}
    {workflow.reviews?.map(review => <div className="stack compact" key={review.stage}>
      <Link className="text-link" href={`/encounters/${key(id)}/graph/${key(review.graph_id)}`}>{stageLabels(review.stage, t)} <ArrowRight size={15} aria-hidden/></Link>
      {review.failure_code && <span className="badge badge-warm">{BlockedLabel(review.failure_code, t)}</span>}
      {review.last_usable_graph_id && review.last_usable_graph_id !== review.graph_id && <Link className="text-link small" href={`/encounters/${key(id)}/graph/${key(review.last_usable_graph_id)}`}>{t('Previous review evidence', 'หลักฐานการทบทวนก่อนหน้า')}</Link>}
    </div>)}
  </section>;
}

function alertSignature(alert: Schema<'Alert'>) {
  return JSON.stringify([alert.rule_id, alert.severity, alert.message, [...(alert.evidence ?? [])].sort()]);
}

function news2Signature(score: Schema<'EarlyWarningScore'>) {
  return JSON.stringify([score.vitals_item_id, score.score, score.complete]);
}

function Alerts({ workflow, omitGraphId }: { workflow: Schema<'EncounterWorkflow'>; omitGraphId?: string }) {
  const { t, language } = useLocale();
  const graphs = (output: Schema<'Alerts'>) => workflow.alert_graph_ids?.[output.output_id] ?? [output.graph_id];
  const stageRank: Record<string, number> = { t1: 1, t2: 2, t3: 3 };
  const liveRank = new Map<string, number>();
  for (const review of workflow.reviews ?? []) {
    if (review.graph_id) liveRank.set(review.graph_id, stageRank[review.stage] ?? 0);
  }
  const newestGraphId = (output: Schema<'Alerts'>) => {
    const ids = graphs(output);
    const live = ids.filter(id => liveRank.has(id)).sort((a, b) => (liveRank.get(b) ?? 0) - (liveRank.get(a) ?? 0));
    return live[0] ?? ids.at(-1) ?? output.graph_id;
  };
  const compareNewest = (a: Schema<'Alerts'>, b: Schema<'Alerts'>) =>
    Date.parse(b.produced_at) - Date.parse(a.produced_at)
    || (liveRank.get(newestGraphId(b)) ?? 0) - (liveRank.get(newestGraphId(a)) ?? 0)
    || b.output_id.localeCompare(a.output_id);

  const seenAlerts = new Set<string>();
  const seenNews2 = new Set<string>();
  if (omitGraphId) {
    for (const output of workflow.alerts || []) {
      if (!graphs(output).includes(omitGraphId)) continue;
      for (const alert of output.alerts ?? []) seenAlerts.add(alertSignature(alert));
      if (output.early_warning) seenNews2.add(news2Signature(output.early_warning));
    }
  }
  const dedupe = (list: Schema<'Alerts'>[]) => {
    const kept: { output: Schema<'Alerts'>; graphId: string }[] = [];
    for (const output of [...list].sort(compareNewest)) {
      const remaining = (output.alerts ?? []).filter(alert => {
        const sig = alertSignature(alert);
        if (seenAlerts.has(sig)) return false;
        seenAlerts.add(sig);
        return true;
      });
      if (!remaining.length) continue;
      const news2 = output.early_warning && !seenNews2.has(news2Signature(output.early_warning))
        ? output.early_warning : undefined;
      if (news2) seenNews2.add(news2Signature(news2));
      kept.push({ output: { ...output, alerts: remaining, early_warning: news2 }, graphId: newestGraphId(output) });
    }
    return kept;
  };

  const groups = (workflow.alerts || []).filter(output => (!omitGraphId || !graphs(output).includes(omitGraphId)) && !!output.alerts?.length);
  const currentRaw = groups.filter(output => graphs(output).some(id => liveRank.has(id)));
  const previousRaw = groups.filter(output => !currentRaw.includes(output));
  const current = dedupe(currentRaw);
  const previous = dedupe(previousRaw);
  if (!current.length && !previous.length) return null;

  const previousCritical = previous.reduce((count, { output }) => count + (output.alerts || []).filter(alert => alert.severity === 'critical').length, 0);
  const render = ({ output, graphId }: { output: Schema<'Alerts'>; graphId: string }) => <div className="evidence-card" key={output.output_id}>
    <OutputDetails output={output} compactNews2/>
    <Link className="text-link small" href={`/encounters/${key(workflow.encounter.encounter_id)}/graph/${key(graphId)}`}>{t('Assessment graph', 'กราฟการประเมิน')} · {displayDate(output.produced_at, language)}</Link>
  </div>;
  const critical = current.some(({ output }) => output.alerts?.some(alert => alert.severity === 'critical'));
  // Only non-critical alerts from earlier assessments: say the latest one is clear instead of a warning banner.
  const quiet = !current.length && !previousCritical;
  return <section className={`notice case-alerts ${critical || previousCritical ? 'notice-error' : quiet ? '' : 'notice-warn'}`}>
    <h2><TriangleAlert size={18} aria-hidden/>{critical ? t('Red flag found', 'พบสัญญาณอันตราย') : quiet ? t('No alerts in the latest assessment', 'ไม่มีสัญญาณเตือนในการประเมินล่าสุด') : t('Clinical alerts', 'สัญญาณเตือนทางคลินิก')}</h2>
    {current.length > 0 && <div className="stack compact">{current.map(render)}</div>}
    {previous.length > 0 && <details open={current.length === 0 && previousCritical > 0}>
      <summary>{t('Earlier or awaiting reassessment', 'ก่อนหน้าหรือรอการประเมินใหม่')}{previousCritical > 0 && <span className="badge badge-danger">{t(`${previousCritical} critical`, `วิกฤต ${previousCritical} รายการ`)}</span>}</summary>
      <div className="stack compact">{previous.map(render)}</div>
    </details>}
  </section>;
}

function ClinicalEvidence({ workflow, timeline, id }: { workflow: Schema<'EncounterWorkflow'>; timeline: Timeline; id: string }) {
  const { t } = useLocale();
  return <div className="encounter-grid"><section className="panel stack"><h2>{t('Encounter evidence', 'หลักฐานการรับบริการ')}</h2>
    {!timeline.length && <p className="muted">{t('No evidence saved yet.', 'ยังไม่มีหลักฐานที่บันทึก')}</p>}
    {timeline.map(item => <EvidenceItem item={item} key={item.item_id}/>)}
  </section><div className="stack"><GraphLinks {...{ workflow, id }}/><Alerts workflow={workflow}/></div></div>;
}

export function EvidenceItem({ item }: { item: Timeline[number] }) {
  const { t, language } = useLocale();
  const staffName = useStaffName();
  const label = itemLabels[item.data_type] ? t(...itemLabels[item.data_type]) : item.data_type;
  return <article className="evidence-card"><div className="panel-header"><h3>{label}</h3><time dateTime={item.available_at}>{displayDate(item.available_at, language)}</time></div>
    {item.data_type === 'ClinicalText' && <p className="source-text" lang={item.language || undefined}>{item.text}</p>}
    {item.data_type === 'Vitals' && <dl className="facts">{([['heart_rate', 'HR'], ['spo2', 'SpO₂'], ['sbp', 'SBP'], ['dbp', 'DBP'], ['temp_c', '°C'], ['resp_rate', 'RR']] as const).map(([name, short]) => name in item && item[name as keyof typeof item] != null && <div key={name}><dt>{short}</dt><dd>{String(item[name as keyof typeof item])}</dd></div>)}</dl>}
    {item.data_type === 'LabSeries' && <ul className="clean-list">{item.results.map((lab, i) => <li key={i} className="inline">
      <span>{lab.name} · {[lab.value ?? lab.value_text, lab.unit].filter(part => part != null && part !== '').join(' ')}</span>
      {lab.flag && <span className={`badge ${labFlagTone(lab.flag)}`}>{LabFlagLabel(lab.flag, t)}</span>}
    </li>)}</ul>}
    {item.data_type === 'MedicationList' && <ul className="clean-list">{item.entries?.map((entry, i) => <li key={i}>{entry.name} {entry.dose_value} {entry.dose_unit} {entry.route} {entry.frequency}</li>)}</ul>}
    {item.data_type === 'HomeMedicationReview' && <ul className="clean-list">{item.entries.map((entry, i) => <li key={i}>{entry.medication.name} · {entry.current_use}</li>)}</ul>}
    {item.data_type === 'EncounterDiagnosis' && <><DiagnosisList record={item} t={t}/><p className="muted small">{staffName(item.recorded_by, t('Doctor', 'แพทย์'))}</p></>}
    {item.data_type === 'AllergyHistory' && (item.allergens?.length ? <AllergenList item={item} t={t}/>
      : <p>{item.status === 'confirmed_none' ? t('Confirmed no known allergies', 'ยืนยันว่าไม่มีประวัติการแพ้') : t('Allergies unknown', 'ไม่ทราบประวัติการแพ้')}</p>)}
    {item.data_type === 'ConfirmedResult' && <div className="stack compact"><p>{RoleLabel(item.actor_role, t)} · {staffName(item.actor_id)}</p>{item.comment && <p>{item.comment}</p>}{item.reviews.map(review => <div key={review.output_id}><span className="badge">{review.decision}</span> {review.final_output && <><strong>{OutputLabel(review.final_output, t)}</strong><OutputDetails output={review.final_output}/></>}</div>)}</div>}
    {item.data_type === 'CXRImage' && <><p>{item.view || t('Chest radiograph', 'ภาพรังสีทรวงอก')} · {item.format}</p>
      <a className="text-link" href={`/api/medx/patients/${key(item.patient_id)}/files/${key(item.file.sha256)}`} download>{t('Download saved chest image', 'ดาวน์โหลดภาพทรวงอกที่บันทึก')}</a></>}
    <small className="muted machine">{item.item_id}</small>
  </article>;
}

function EncounterHistory({ workflow, timeline, id, pid, t, language }: { workflow: Schema<'EncounterWorkflow'>; timeline: Timeline; id: string; pid: string; t: Translate; language: string }) {
  const staffName = useStaffName();
  const observations = timeline.filter(item => item.data_type === 'ClinicalText');
  const complaint = observations.findLast(item => item.kind === 'chief_complaint' || item.kind === 'intake_conversation');
  const recordedCare = timeline.filter(item => item.data_type === 'LabSeries' || item.data_type === 'CXRImage'
    || item.data_type === 'ConfirmedResult' || (item.data_type === 'MedicationList' && item.list_kind === 'new_order'));
  return <div className="stack">
    <MedicationContext/>
    <VisitVitals/>
    <div className="encounter-grid">
      <aside className="stack">
        <section className="panel stack"><h2>{t('Patient summary', 'สรุปข้อมูลผู้ป่วย')}</h2>
          {complaint ? <div><h3>{t('Chief complaint', 'อาการสำคัญ')}</h3><p className="source-text" lang={complaint.language}>{complaint.extracted?.chief_complaint || complaint.text}</p></div>
            : <p className="muted">{t('No complaint recorded for this visit.', 'ยังไม่บันทึกอาการสำคัญในการรับบริการครั้งนี้')}</p>}
          {observations.length > 0 && <details><summary>{t('Visit notes', 'บันทึกการรับบริการ')} ({observations.length})</summary>
            <div className="stack compact">{[...observations].reverse().map(item => <EvidenceItem key={item.item_id} item={item}/>)}</div>
          </details>}
          <Link className="text-link" href={`/history?patient=${key(pid)}`}>{t('All visits for this patient', 'การรับบริการทั้งหมดของผู้ป่วย')}</Link>
        </section>
        <Alerts workflow={workflow}/>
        <GraphLinks {...{ workflow, id }}/>
      </aside>
      <section className="panel stack visit-record"><h2>{t('Recorded care', 'การดูแลที่บันทึกไว้')}</h2>
        {recordedCare.length ? [...recordedCare].reverse().map(item => <EvidenceItem key={item.item_id} item={item}/>)
          : <p className="muted">{t('No reviews, prescriptions or tests saved for this visit.', 'ยังไม่มีผลทบทวน ใบสั่งยา หรือผลตรวจที่บันทึกไว้ในการรับบริการครั้งนี้')}</p>}
      </section>
    </div>
    <section className="panel stack visit-audit"><h2>{t('Recorded actions', 'รายการที่บันทึก')}</h2>
      {[...workflow.actions].reverse().map(action => <article className="evidence-card" key={action.action_id}>
        <div className="panel-header"><h3>{actionLabels[action.kind] ? t(...actionLabels[action.kind]) : action.kind}</h3><time dateTime={action.created_at}>{displayDate(action.created_at, language)}</time></div>
        <p className="muted">{staffName(action.actor_id)}</p>
        {action.department && <p>{t('Department', 'แผนก')} · {departmentLabel(action.department, t)}
          {action.handoff_source === 'manual' && ` · ${t('Nurse-selected', 'พยาบาลเลือก')}`}</p>}
        {action.received_by && <p>{t('Received by', 'ผู้รับยา')} · {recipientLabel(action, t)}</p>}
        {action.reason && <p>{action.reason}</p>}{action.order_item_id && <p>{t('Order', 'ใบสั่งยา')} {action.order_item_id}{action.replacement_item_id && ` → ${action.replacement_item_id}`}</p>}
        {!!action.reviewed_order_ids?.length && <p>{t('Reviewed orders', 'ใบสั่งยาที่ทบทวน')} {action.reviewed_order_ids.join(', ')}</p>}
        {action.graph_id && <Link className="text-link" href={`/encounters/${key(id)}/graph/${key(action.graph_id)}`}>{t('Review evidence', 'หลักฐานการทบทวน')}</Link>}
      </article>)}
    </section>
  </div>;
}
