'use client';

import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query';
import { ArrowRight, Plus, RefreshCw, Search } from 'lucide-react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { api, ApiError, errorMessage, key, type Schema } from '@/lib/api';
import { departmentLabel } from '@/lib/department';
import { ActionLabel, BlockedLabel, caseCode, displayDate, Failure, Loading, waitLabel, WorkLabel } from './common';
import { useLocale } from './providers';
import { useStaff } from './staff-shell';
import styles from './worklist.module.css';

export const patientOptions = (id: string) => ({ queryKey: ['patient', id], queryFn: ({ signal }: { signal: AbortSignal }) => api.get<Schema<'Patient'>>(`/patients/${key(id)}`, signal) });
export const workflowOptions = (id: string) => ({ queryKey: ['workflow', id], queryFn: ({ signal }: { signal: AbortSignal }) => api.get<Schema<'EncounterWorkflow'>>(`/encounters/${key(id)}/workflow`, signal) });
const groups = ['all', 'critical', 'ready', 'blocked'] as const;
type Group = typeof groups[number];
const metrics = ['critical', 'blocked', 'ready', 'all'] as const;

const stageByRole = { nurse: 't1', doctor: 't2', pharmacist: 't3' } as const;

function hasCriticalAlert(workflow: Schema<'EncounterWorkflow'> | undefined, tasks: Schema<'WorkItemView'>[]) {
  if (!workflow?.alerts?.length) return false;
  const stages = new Set(tasks.flatMap(task => task.owner_role === 'admin' ? [] : [stageByRole[task.owner_role]]));
  const graphs = new Set(workflow.reviews?.filter(review => stages.has(review.stage)).map(review => review.graph_id));
  for (const task of tasks) if (task.graph_id) graphs.add(task.graph_id);
  return workflow.alerts.some(output => (workflow.alert_graph_ids?.[output.output_id] ?? [output.graph_id]).some(id => graphs.has(id))
    && output.alerts?.some(alert => alert.severity === 'critical'));
}

/** The department the nurse handed off with: the current handoff, else the latest one (as the doctor's case page reads it). */
function handoffDepartment(workflow?: Schema<'EncounterWorkflow'>) {
  const handoffs = workflow?.actions.filter(action => action.kind === 'nurse_handoff') ?? [];
  return (handoffs.find(action => action.action_id === workflow?.current_handoff_action_id) ?? handoffs.at(-1))?.department;
}

export function useWorklist() {
  const user = useStaff();
  const list = useQuery({ queryKey: ['work-items', user.user_id], queryFn: () => api.get<Schema<'WorkItemView'>[]>('/work-items'), refetchInterval: 25_000 });
  const grouped = useMemo(() => {
    const byEncounter = new Map<string, Schema<'WorkItemView'>[]>();
    for (const task of list.data || []) {
      const current = byEncounter.get(task.encounter_id) || [];
      byEncounter.set(task.encounter_id, [...current, task]);
    }
    return Array.from(byEncounter, ([id, tasks]) => ({ id, tasks }));
  }, [list.data]);
  const workflows = useQueries({ queries: grouped.map(row => workflowOptions(row.id)) });
  const patientIds = Array.from(new Set(workflows.flatMap(entry => entry.data ? [entry.data.encounter.patient_id] : [])));
  const patients = useQueries({ queries: patientIds.map(patientOptions) });
  const byPatient = new Map(patientIds.map((id, index) => [id, patients[index].data]));
  const rows = grouped.map((row, index) => {
    const workflow = workflows[index].data;
    const patient = workflow ? byPatient.get(workflow.encounter.patient_id) : undefined;
    const open = row.tasks.filter(task => task.status === 'open');
    const next = open.find(task => task.owner_role === user.role) ?? open[0];
    return {
      ...row,
      workflow,
      patient,
      next,
      // Work arrives as items are created; the oldest one is how long this patient has waited.
      waitingSince: row.tasks.reduce((oldest, task) => !oldest || task.created_at < oldest ? task.created_at : oldest, ''),
      ready: open.length > 0,
      critical: hasCriticalAlert(workflow, row.tasks),
    };
  }).sort((a, b) => Number(b.critical) - Number(a.critical) || Number(b.ready) - Number(a.ready)
    || (a.waitingSince < b.waitingSince ? -1 : a.waitingSince > b.waitingSince ? 1 : 0));
  return { list, rows, detailsError: workflows.some(q => q.isError) || patients.some(q => q.isError) };
}

function StartVisit({ close }: { close: () => void }) {
  const { t } = useLocale();
  const [existing, setExisting] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [patient, setPatient] = useState<Schema<'Patient'>>();
  const [currentVisitId, setCurrentVisitId] = useState<string>();
  const command = useRef('');
  const router = useRouter();
  const cache = useQueryClient();

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    setBusy(true); setError('');
    let selected = patient;
    try {
      const found = selected = patient || (existing
        ? await api.get<Schema<'Patient'>>(`/patients/${key(String(form.get('patientId')).trim())}`)
        : await api.post<Schema<'Patient'>>('/patients', {
            display_name: String(form.get('name')).trim(), sex: form.get('sex'),
            age_years: form.get('age') ? Number(form.get('age')) : null,
          }));
      setPatient(found);
      const started = await api.post<Schema<'EncounterView'>>(`/patients/${key(found.patient_id)}/encounters`, {
        command_id: command.current || (command.current = crypto.randomUUID()),
        expected_current_encounter_id: found.encounter_id ?? null,
      });
      void cache.invalidateQueries({ queryKey: ['work-items'] });
      router.push(`/encounters/${key(started.encounter_id)}`);
    } catch (cause) {
      if (selected && cause instanceof ApiError && cause.code === 'stale_encounter') {
        try {
          const patientPath = `/patients/${key(selected.patient_id)}`;
          const [updated, visits] = await Promise.all([
            api.get<Schema<'Patient'>>(patientPath), api.get<Schema<'EncounterView'>[]>(`${patientPath}/encounters`),
          ]);
          setPatient(updated);
          command.current = '';
          setCurrentVisitId(visits.find(visit => visit.encounter_id === updated.encounter_id)?.encounter_id);
        } catch (refreshError) { setError(errorMessage(refreshError, t)); return; }
      }
      setError(errorMessage(cause, t));
    }
    finally { setBusy(false); }
  }
  return <section className={`panel stack ${styles.startPanel}`} aria-labelledby="start-visit-title" aria-busy={busy}><div className="panel-header">
    <div><h2 id="start-visit-title">{t('Start an encounter', 'เริ่มการรับบริการ')}</h2>
      <p className="muted">{t('Use an existing patient ID or create a patient record for this visit.', 'ใช้หมายเลขผู้ป่วยเดิมหรือสร้างข้อมูลผู้ป่วยสำหรับการรับบริการครั้งนี้')}</p></div>
    <button type="button" className="btn btn-secondary" onClick={close} disabled={busy}>{t('Cancel', 'ยกเลิก')}</button>
  </div>
    {!patient && <div className="segments" role="group" aria-label={t('Patient selection', 'เลือกผู้ป่วย')}>
      <button type="button" aria-pressed={!existing} onClick={() => { setExisting(false); setError(''); }}>{t('New patient', 'ผู้ป่วยใหม่')}</button>
      <button type="button" aria-pressed={existing} onClick={() => { setExisting(true); setError(''); }}>{t('Existing patient ID', 'หมายเลขผู้ป่วยเดิม')}</button>
    </div>}
    <form className={`stack ${styles.startForm}`} onSubmit={submit}>
      {patient ? <p className="notice"><strong>{patient.display_name}</strong> <span className="machine">{patient.patient_id}</span></p> : existing ?
        <label className="field">{t('Patient ID', 'หมายเลขผู้ป่วย')}<input name="patientId" required maxLength={64} autoFocus/></label> :
        <div className="form-grid">
          <label className="field">{t('Patient display name', 'ชื่อที่แสดงของผู้ป่วย')}<input name="name" required maxLength={200} autoFocus/></label>
          <label className="field">{t('Age (optional)', 'อายุ (ไม่บังคับ)')}<input name="age" type="number" min={18} max={120}/></label>
          <label className="field">{t('Sex', 'เพศ')}<select name="sex" defaultValue="unknown"><option value="unknown">{t('Unknown', 'ไม่ระบุ')}</option><option value="female">{t('Female', 'หญิง')}</option><option value="male">{t('Male', 'ชาย')}</option><option value="other">{t('Other', 'อื่น ๆ')}</option></select></label>
        </div>}
      {error && <div className="notice notice-error" role="alert"><div>{error}</div>{patient && <Link className="text-link" href={`/history?patient=${key(patient.patient_id)}`}>{t('Open visit history', 'เปิดประวัติการรับบริการ')}</Link>}</div>}
      {currentVisitId && <Link className="text-link" href={`/encounters/${key(currentVisitId)}`}>{t('Open current encounter', 'เปิดการรับบริการปัจจุบัน')}</Link>}
      <div className="inline"><button type="submit" disabled={busy} className="btn btn-primary">{busy ? t('Opening…', 'กำลังเปิด…') : t('Open encounter', 'เปิดการรับบริการ')}<ArrowRight size={16} aria-hidden/></button></div>
    </form>
  </section>;
}

export function Worklist() {
  const { t, language } = useLocale();
  const user = useStaff();
  const { list, rows, detailsError } = useWorklist();
  const [filter, setFilter] = useState<Group>('all');
  const [search, setSearch] = useState('');
  const [start, setStart] = useState(false);
  const [now, setNow] = useState(() => Date.now());
  const startTrigger = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 60_000);
    return () => window.clearInterval(timer);
  }, []);

  const canStart = ['nurse', 'doctor', 'admin'].includes(user.role);
  const heading = user.role === 'nurse' ? t('Nurse worklist', 'คิวคัดกรอง') : user.role === 'doctor' ? t('Doctor worklist', 'คิวผู้ป่วย') : user.role === 'pharmacist' ? t('Pharmacy worklist', 'คิวใบสั่งยา') : t('Staff worklist', 'คิวงานบุคลากร');
  const subheading = user.role === 'nurse'
    ? t('Review the intake queue and prepare handoffs to the doctor.', 'จัดลำดับการคัดกรองและติดตามการส่งต่อให้แพทย์')
    : user.role === 'doctor'
      ? t('Review handoffs, results, and prescriptions returned for revision.', 'ตรวจรายการส่งต่อ ผลตรวจ และใบสั่งยาที่ส่งกลับมาแก้ไข')
      : user.role === 'pharmacist'
        ? t('Track prescriptions and revisions ready for pharmacy review.', 'ติดตามใบสั่งยาใหม่และใบสั่งยาที่รอทบทวน')
        : t('Track active encounters and review their current status.', 'ติดตามการรับบริการและสถานะล่าสุด');
  const empty = user.role === 'nurse' ? {
    title: t('No patients awaiting intake', 'ไม่มีผู้ป่วยรอคัดกรอง'),
    detail: t('Start an encounter to record symptoms and vital signs and prepare the handoff.', 'เริ่มการรับบริการเพื่อบันทึกอาการและสัญญาณชีพก่อนส่งต่อให้แพทย์'),
  } : user.role === 'doctor' ? {
    title: t('No encounters awaiting review', 'ไม่มีเคสรอแพทย์ทบทวน'),
    detail: t('Nurse handoffs, results to review, and prescription revision requests appear here.', 'รายการส่งต่อจากพยาบาล ผลตรวจที่ต้องทบทวน และคำขอแก้ไขใบสั่งยาจะแสดงที่นี่'),
  } : user.role === 'pharmacist' ? {
    title: t('No prescriptions awaiting review', 'ไม่มีใบสั่งยารอทบทวน'),
    detail: t('New prescriptions and revisions from the prescriber appear here for pharmacy review.', 'ใบสั่งยาใหม่และใบสั่งยาที่แพทย์แก้ไขแล้วจะแสดงที่นี่เพื่อให้เภสัชกรทบทวน'),
  } : {
    title: t('No work assigned yet', 'ยังไม่มีงานในรายการ'),
    detail: t('Active work from the care team appears here.', 'งานที่ทีมดูแลกำลังดำเนินการจะแสดงที่นี่'),
  };
  const ready = rows.filter(row => row.ready).length;
  const labels: Record<Group, string> = {
    all: t('All', 'ทั้งหมด'), critical: t('Critical alerts', 'สัญญาณเตือนวิกฤต'),
    ready: t('Ready', 'พร้อมดำเนินการ'), blocked: t('Waiting', 'กำลังรอ'),
  };
  const summaries: Record<Group, string> = {
    all: t('All active encounters', 'การรับบริการที่อยู่ในคิวทั้งหมด'),
    critical: t('Critical flags in the current work', 'พบสัญญาณวิกฤตในงานปัจจุบัน'),
    ready: t('Can be handled now', 'สามารถดำเนินการได้ทันที'),
    blocked: t('Processing or awaiting a required step', 'กำลังประมวลผลหรือรอขั้นตอนที่จำเป็น'),
  };
  const totals: Record<Group, number> = { all: rows.length, critical: rows.filter(row => row.critical).length, ready, blocked: rows.length - ready };
  const displayed = rows.filter(row => (filter === 'all' || (filter === 'critical' ? row.critical : (filter === 'ready') === row.ready))
    && [row.id, caseCode(row.id), row.workflow?.encounter.patient_id, row.patient?.display_name, ...row.tasks.map(task => WorkLabel(task.kind, t))]
      .filter(Boolean).join(' ').toLocaleLowerCase().includes(search.trim().toLocaleLowerCase()));
  const startButton = <button ref={startTrigger} type="button" className="btn btn-primary" onClick={() => setStart(true)}><Plus size={18} aria-hidden/>{t('Start encounter', 'เริ่มการรับบริการ')}</button>;
  const clearFilters = () => { setFilter('all'); setSearch(''); };
  return <div className={`stack ${styles.page}`}>
    <header className={styles.heading}><div><h1>{heading}</h1><p>{subheading}</p></div>
      {canStart && !start && startButton}</header>
    {start && <StartVisit close={() => { setStart(false); requestAnimationFrame(() => startTrigger.current?.focus()); }}/>}
    {list.isPending ? <Loading/> : list.isError && !list.data ? <Failure error={list.error} retry={() => void list.refetch()}/> : <>
      {list.isError && <Failure error={list.error} retry={() => void list.refetch()}/>}
      <dl className={styles.metrics} aria-label={t('Worklist summary', 'สรุปรายการในคิว')}>
        {metrics.map(group => <div key={group} className={styles.metric} data-tone={group} data-alert={group === 'critical' && totals.critical > 0 || undefined}>
          <dt>{group === 'all' ? t('In the queue', 'ในคิวทั้งหมด') : labels[group]}</dt>
          <dd className={styles.metricNumber}>{totals[group]}</dd>
          <dd className={styles.metricSummary}>{summaries[group]}</dd>
        </div>)}
      </dl>
      <section className={styles.queue} aria-label={t('Encounter work', 'งานตามการรับบริการ')}>
        <div className={styles.toolbar}>
          <label className={styles.search}>
            <input type="search" aria-label={t('Search worklist', 'ค้นหารายการงาน')} placeholder={t('Search name or ID', 'ค้นหาชื่อหรือหมายเลข')} value={search} onChange={event => setSearch(event.target.value)}/>
            <Search size={16} aria-hidden/>
          </label>
          <div className={styles.filters} role="group" aria-label={t('Filter worklist', 'ตัวกรองคิว')}>
            {groups.map(group => <button key={group} type="button" aria-pressed={filter === group} onClick={() => setFilter(group)}>{labels[group]} {totals[group]}</button>)}
          </div>
          <button type="button" className={styles.refresh} aria-label={t('Refresh worklist', 'รีเฟรชรายการงาน')} onClick={() => void list.refetch()}><RefreshCw size={16} className={list.isFetching ? 'spin' : ''} aria-hidden/></button>
        </div>
        {detailsError && <p className="notice">{t('Some patient names could not be loaded. Encounters can still be opened by ID.', 'ไม่สามารถโหลดชื่อผู้ป่วยบางรายการ แต่ยังเปิดตามหมายเลขได้')}</p>}
        {rows.length === 0 ? <div className={styles.empty}>
          <div className={styles.emptyCopy}><h2>{empty.title}</h2><p>{empty.detail}</p></div>
          {!canStart && <Link className="btn btn-secondary" href="/history">{t('View visit history', 'ดูประวัติการรับบริการ')}<ArrowRight size={16} aria-hidden/></Link>}
        </div> : displayed.length === 0 ? <div className={styles.empty}>
          <div className={styles.emptyCopy}><h3>{t('No matching work', 'ไม่พบงานที่ตรงกับการค้นหา')}</h3><p>{t('Change the search or filters to see other encounters.', 'ปรับคำค้นหรือตัวกรองเพื่อดูการรับบริการอื่น')}</p></div>
          <button type="button" className="btn btn-secondary" onClick={clearFilters}>{t('Reset search and filters', 'ล้างการค้นหาและตัวกรอง')}</button>
        </div> : <div className={styles.rows}>
          {displayed.map(({ id, tasks, workflow, patient, critical, next, waitingSince }) => {
            const waited = waitLabel(waitingSince, now, t);
            const department = handoffDepartment(workflow);
            const nameId = `queue-name-${id}`;
            const referenceId = `queue-id-${id}`;
            const statusId = `queue-status-${id}`;
            return <article className="queue-row" key={id}>
              <Link className={styles.row} href={`/encounters/${key(id)}`} aria-labelledby={`${nameId} ${referenceId}`} aria-describedby={statusId} data-critical={critical || undefined}>
                <div className={styles.rowDetails}>
                  <div className={styles.rowTitle}>
                    <span className={styles.reference} id={referenceId} title={id}>{caseCode(id)}</span>
                    <h3 id={nameId}>{patient?.display_name || workflow?.encounter.patient_id || t('Patient name loading', 'กำลังโหลดชื่อผู้ป่วย')}</h3>
                    <div className={styles.status} id={statusId}>
                      {critical && <span className={styles.pill} data-tone="critical">{t('Critical alert', 'สัญญาณเตือนวิกฤต')}</span>}
                      {tasks.map(task => <span className={styles.pill} data-tone={task.status} key={task.work_item_id}>{WorkLabel(task.kind, t)}{task.status === 'blocked' && <> · {BlockedLabel(task.blocked_reason, t)}</>}</span>)}
                    </div>
                  </div>
                  {workflow && <div className={styles.meta}>
                    <span>{workflow.encounter.retired_at ? t('Previous intake', 'การรับผู้ป่วยครั้งก่อน') : t('Opened', 'เปิดเคสเมื่อ')}</span>
                    <time dateTime={workflow.encounter.opened_at}>{displayDate(workflow.encounter.opened_at, language)}</time>
                    {department && tasks.some(task => task.owner_role === 'doctor') && <span>{t('Department', 'แผนก')} · {departmentLabel(department, t)}</span>}
                  </div>}
                </div>
                <div className={styles.rowEnd}>
                  {waited && <time className={styles.elapsed} dateTime={waitingSince} title={displayDate(waitingSince, language)} data-critical={critical || undefined}>
                    {t(`Waiting ${waited}`, `รอ ${waited}`)}
                  </time>}
                  <span className={styles.action} data-ready={!!next || undefined}>{next ? ActionLabel(next.kind, t) : t('View case', 'ดูเคส')}</span>
                </div>
              </Link>
            </article>;
          })}
        </div>}
      </section>
    </>}
  </div>;
}
