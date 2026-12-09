'use client';

import { useQueries, useQuery } from '@tanstack/react-query';
import { ArrowLeft, ArrowRight, CalendarDays, ChevronRight, Search } from 'lucide-react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { useMemo, useState, type FormEvent } from 'react';
import { api, key, type Schema, type Timeline, type Translate } from '@/lib/api';
import { caseCode, displayDate, Failure, Loading, WorkLabel } from './common';
import { EvidenceItem } from './encounter';
import { ArchivedCaseGraph } from './graph-detail';
import { useLocale } from './providers';
import { useStaff } from './staff-shell';
import { patientOptions, workflowOptions } from './worklist';
import styles from './history.module.css';

type Visit = Schema<'EncounterView'>;
type VisitGroup = 'open' | 'previous' | 'closed' | 'unknown' | 'historical';
type GraphSummary = Schema<'GraphSummary'>;
type Archive = { encounterId: string | null; recordedAt: string; items: Timeline; graphs: GraphSummary[] };

function historyUrl(patientId: string, encounterId?: string | null, graphId?: string) {
  return `/history?patient=${key(patientId)}${encounterId !== undefined ? `&archive=${key(encounterId ?? '')}` : ''}${graphId ? `&graph=${key(graphId)}` : ''}`;
}

function usePatientHistory(patientId: string) {
  const patient = useQuery({ ...patientOptions(patientId), enabled: !!patientId });
  const enabled = !!patientId && patient.data?.patient_id === patientId;
  const encounters = useQuery({ queryKey: ['patient-encounters', patientId], enabled,
    queryFn: () => api.get<Visit[]>(`/patients/${key(patientId)}/encounters`) });
  const timeline = useQuery({ queryKey: ['timeline', patientId], enabled,
    queryFn: () => api.get<Timeline>(`/patients/${key(patientId)}/timeline`) });
  const graphs = useQuery({ queryKey: ['patient-graphs', patientId], enabled,
    queryFn: () => api.get<GraphSummary[]>(`/patients/${key(patientId)}/graphs`) });
  return { patient, encounters, timeline, graphs };
}

function getArchives(patientId: string, visits: Visit[], items: Timeline, graphs: GraphSummary[]) {
  const managed = new Set(visits.map(visit => visit.encounter_id));
  const experiments = new Set(graphs.filter(graph => graph.experiment).map(graph => graph.graph_id));
  const archives = new Map<string | null, Archive>();
  function group(encounterId: string | null, recordedAt: string) {
    if (encounterId !== null && managed.has(encounterId)) return;
    let archive = archives.get(encounterId);
    if (!archive) {
      archive = { encounterId, recordedAt, items: [], graphs: [] };
      archives.set(encounterId, archive);
    }
    if (Date.parse(recordedAt) > Date.parse(archive.recordedAt)) archive.recordedAt = recordedAt;
    return archive;
  }
  for (const item of items) {
    if (item.patient_id !== patientId || (item.data_type === 'ConfirmedResult' && experiments.has(item.graph_id))) continue;
    group(item.encounter_id ?? null, item.available_at)?.items.push(item);
  }
  for (const graph of graphs) {
    if (graph.experiment === false && graph.reason === 'new_data' && graph.encounter_id !== undefined) {
      group(graph.encounter_id, graph.assessment_time)?.graphs.push(graph);
    }
  }
  return Array.from(archives.values());
}

function visitStatus(visit: Visit | undefined, workflow: Schema<'EncounterWorkflow'> | undefined, failed: boolean, t: Translate): { group: VisitGroup; label: string } {
  if (!workflow) return { group: 'unknown', label: failed ? t('Status unavailable', 'ไม่สามารถโหลดสถานะ') : t('Loading status…', 'กำลังโหลดสถานะ…') };
  if (workflow.work_items.some(work => work.status === 'open' || work.status === 'blocked')) {
    return { group: 'open', label: t('Work remains open', 'ยังมีงานคงค้าง') };
  }
  const disposition = workflow.actions.filter(action => ['completed_no_medication', 'pharmacy_review_recorded', 'dispensed'].includes(action.kind)).at(-1)?.kind;
  if (disposition === 'dispensed') return { group: 'closed', label: t('Dispensed / completed', 'จ่ายยาแล้ว / เสร็จสิ้น') };
  if (disposition === 'completed_no_medication') return { group: 'closed', label: t('Completed without medication', 'เสร็จสิ้นโดยไม่สั่งยา') };
  if (disposition === 'pharmacy_review_recorded') return { group: 'closed', label: t('Pharmacy review recorded', 'บันทึกการทบทวนยาแล้ว') };
  return visit?.retired_at
    ? { group: 'previous', label: t('Previous intake', 'การรับผู้ป่วยครั้งก่อน') }
    : { group: 'open', label: t('Current intake', 'การรับผู้ป่วยปัจจุบัน') };
}

function localDate(iso: string) {
  const date = new Date(iso);
  const month = String(date.getMonth() + 1).padStart(2, '0');
  const day = String(date.getDate()).padStart(2, '0');
  return `${date.getFullYear()}-${month}-${day}`;
}

function DateRange({ start, end, setStart, setEnd }: { start: string; end: string; setStart: (value: string) => void; setEnd: (value: string) => void }) {
  const { t } = useLocale();
  return <details className={styles.dateRange}>
    <summary><CalendarDays size={16} aria-hidden/>{start || end ? [start, end].filter(Boolean).join(' – ') : t('Start date – End date', 'วันที่เริ่มต้น – วันที่สิ้นสุด')}</summary>
    <div className={styles.dateFields}>
      <label className="field">{t('Start date', 'วันที่เริ่มต้น')}<input type="date" value={start} max={end || undefined} onChange={event => setStart(event.target.value)}/></label>
      <label className="field">{t('End date', 'วันที่สิ้นสุด')}<input type="date" value={end} min={start || undefined} onChange={event => setEnd(event.target.value)}/></label>
      {(start || end) && <button type="button" className="btn btn-secondary" onClick={() => { setStart(''); setEnd(''); }}>{t('Clear dates', 'ล้างวันที่')}</button>}
    </div>
  </details>;
}

function historyHeading(role: string, t: Translate) {
  return role === 'nurse' ? t('Visit history', 'ประวัติการคัดกรอง')
    : role === 'doctor' ? t('Visit history', 'ประวัติการรักษา')
      : role === 'pharmacist' ? t('Visit history', 'ประวัติการตรวจใบสั่งยา') : t('Visit history', 'ประวัติการรับบริการ');
}

const filters = ['all', 'open', 'closed', 'historical'] as const;
type Filter = typeof filters[number];

function matchesFilter(group: VisitGroup, filter: Filter) {
  return filter === 'all' || filter === group || (filter === 'historical' && group === 'previous');
}

export function History({ patientId }: { patientId: string }) {
  return patientId ? <PatientHistory patientId={patientId}/> : <RecentWork/>;
}

const recentFilters = ['all', 'open', 'closed'] as const;
type RecentFilter = typeof recentFilters[number];

/** Finished work for the caller's role, newest first, so staff can find a case without knowing the patient ID. */
function RecentWork() {
  const { t, language } = useLocale();
  const user = useStaff();
  const router = useRouter();
  const [search, setSearch] = useState('');
  const [filter, setFilter] = useState<RecentFilter>('all');
  const [dateStart, setDateStart] = useState('');
  const [dateEnd, setDateEnd] = useState('');
  const since = dateStart ? new Date(`${dateStart}T00:00:00`).toISOString() : '';
  const finished = useQuery({
    queryKey: ['work-items', 'completed', user.user_id, since],
    queryFn: () => api.get<Schema<'WorkItemView'>[]>(`/work-items?status=completed&limit=200${since ? `&updated_since=${encodeURIComponent(since)}` : ''}`),
  });
  // The list is newest first, so the first item seen for a visit is the latest step finished on it.
  const latest = useMemo(() => {
    const byVisit = new Map<string, Schema<'WorkItemView'>>();
    for (const item of finished.data ?? []) if (!byVisit.has(item.encounter_id)) byVisit.set(item.encounter_id, item);
    return Array.from(byVisit.values());
  }, [finished.data]);
  const workflows = useQueries({ queries: latest.map(item => workflowOptions(item.encounter_id)) });
  const patientIds = Array.from(new Set(workflows.flatMap(query => query.data ? [query.data.encounter.patient_id] : [])));
  const patients = useQueries({ queries: patientIds.map(patientOptions) });
  const names = new Map(patientIds.map((id, index) => [id, patients[index].data?.display_name]));
  const labels = { all: t('All', 'ทั้งหมด'), open: t('Still in progress', 'ยังดำเนินการอยู่'), closed: t('Visit completed', 'เสร็จสิ้นแล้ว') };
  const term = search.trim().toLowerCase();
  const rows = latest.map((item, index) => {
    const workflow = workflows[index].data;
    const patientId = workflow?.encounter.patient_id;
    const status = visitStatus(workflow?.encounter, workflow, workflows[index].isError, t);
    return { item, patientId, name: patientId ? names.get(patientId) : undefined, status };
  }).filter(({ item }) => !dateEnd || localDate(item.updated_at) <= dateEnd)
    .filter(({ item, name, patientId }) => !term || caseCode(item.encounter_id).toLowerCase().includes(term)
      || !!name?.toLowerCase().includes(term) || patientId?.toLowerCase() === term);
  const displayed = rows.filter(({ status }) => filter === 'all' || status.group === filter
    || (filter === 'closed' && status.group === 'previous'));
  const statusPending = workflows.some(query => query.isPending);

  function find(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const value = search.trim();
    if (!value) return;
    // A name or case code filters the list; anything else is looked up as a patient ID.
    if (!rows.length) router.push(historyUrl(value));
    else if (new Set(rows.map(row => row.patientId)).size === 1 && rows[0].patientId) router.push(historyUrl(rows[0].patientId));
  }

  return <div className={`stack ${styles.page}`}>
    <header className={styles.heading}>
      <h1>{historyHeading(user.role, t)}</h1>
      <p>{t(`Cases where ${user.role === 'admin' ? 'staff' : 'your team'} finished a step, newest first. Open one to see the full visit record.`, 'เคสที่ทีมของคุณดำเนินการเสร็จแล้ว เรียงจากล่าสุด เปิดเพื่อดูบันทึกการรับบริการทั้งหมด')}</p>
    </header>
    <div className={styles.toolbar}>
      <form className={styles.lookup} onSubmit={find} role="search">
        <input aria-label={t('Search by name, case code or patient ID', 'ค้นหาด้วยชื่อ รหัสเคส หรือหมายเลขผู้ป่วย')} placeholder={t('Name, case code or patient ID', 'ชื่อ รหัสเคส หรือหมายเลขผู้ป่วย')} type="search" value={search} maxLength={64} onChange={event => setSearch(event.target.value)}/>
        <button type="submit" aria-label={t('Find visits', 'ค้นหาการรับบริการ')}><Search size={16} aria-hidden/></button>
      </form>
      <div className={styles.filters} role="group" aria-label={t('Filter visits', 'กรองประวัติ')}>
        {recentFilters.map(group => {
          const count = rows.filter(({ status }) => group === 'all' || status.group === group || (group === 'closed' && status.group === 'previous')).length;
          return <button type="button" key={group} aria-pressed={filter === group} disabled={!latest.length} onClick={() => setFilter(group)}>
            {labels[group]} {statusPending && group !== 'all' ? '…' : count}
          </button>;
        })}
      </div>
      <DateRange start={dateStart} end={dateEnd} setStart={setDateStart} setEnd={setDateEnd}/>
    </div>
    {finished.isError ? <Failure error={finished.error} retry={() => void finished.refetch()}/> : finished.isPending ? <Loading/> :
      <section className={styles.results} aria-label={t('Recent cases', 'เคสล่าสุด')}>
        <table className={styles.table}>
          <thead><tr>
            <th scope="col">{t('Finished', 'เสร็จเมื่อ')}</th>
            <th scope="col">{t('Case', 'เคส')}</th>
            <th scope="col" className={styles.patientColumn}>{t('Patient', 'ผู้ป่วย')}</th>
            <th scope="col">{t('Status', 'สถานะ')}</th>
            <th className={styles.indicator} aria-hidden/>
          </tr></thead>
          <tbody>
            {displayed.map(({ item, name, patientId, status }) => {
              const code = caseCode(item.encounter_id);
              return <tr className={styles.visitRow} key={item.encounter_id}>
                <td><time dateTime={item.updated_at}>{displayDate(item.updated_at, language)}</time></td>
                <th scope="row"><Link href={`/encounters/${key(item.encounter_id)}?view=history`} className={styles.caseLink} aria-label={`${t('Open history', 'เปิดประวัติ')} · ${name ?? code}`}>
                  <span className={styles.reference} title={item.encounter_id}>{code}</span>
                  <span className={styles.step}>{WorkLabel(item.kind, t)}</span>
                </Link></th>
                <td className={styles.patientColumn}>{name ?? (patientId ? '' : '…')}</td>
                <td><span className={styles.status} data-group={status.group}>{status.label}</span></td>
                <td className={styles.indicator} aria-hidden><ChevronRight size={16}/></td>
              </tr>;
            })}
            {!displayed.length && <tr><td colSpan={5} className={styles.empty}>
              {!latest.length ? (dateStart ? t('Nothing was finished in this date range.', 'ไม่มีเคสที่เสร็จในช่วงวันที่นี้') : t('Nothing finished yet. Cases appear here once a step on them is done.', 'ยังไม่มีเคสที่เสร็จ เคสจะแสดงที่นี่เมื่อดำเนินการขั้นตอนเสร็จแล้ว'))
                : term && !rows.length ? t('No case matches. Press Enter to look the text up as a patient ID.', 'ไม่พบเคสที่ตรงกัน กด Enter เพื่อค้นหาเป็นหมายเลขผู้ป่วย')
                  : t('No visits match the selected filters.', 'ไม่พบประวัติที่ตรงกับตัวกรอง')}
            </td></tr>}
          </tbody>
        </table>
      </section>}
    {finished.data?.length === 200 && <p className="muted">{t('Showing the 200 most recent steps. Pick a start date to look further back.', 'แสดง 200 รายการล่าสุด เลือกวันที่เริ่มต้นเพื่อดูย้อนหลัง')}</p>}
  </div>;
}

function PatientHistory({ patientId }: { patientId: string }) {
  const { t, language } = useLocale();
  const { role } = useStaff();
  const router = useRouter();
  const [filter, setFilter] = useState<Filter>('all');
  const [dateStart, setDateStart] = useState('');
  const [dateEnd, setDateEnd] = useState('');
  const { patient, encounters, timeline, graphs } = usePatientHistory(patientId);
  const visits = encounters.data || [];
  const workflows = useQueries({ queries: visits.map(visit => workflowOptions(visit.encounter_id)) });
  const archives = encounters.data ? getArchives(patientId, visits, timeline.data || [], graphs.data || []) : [];
  const archivePending = (patient.isPending || (!!patient.data && (encounters.isPending || timeline.isPending || graphs.isPending)));
  const statusPending = workflows.some(query => query.isPending);
  const heading = historyHeading(role, t);
  const labels = { all: t('All', 'ทั้งหมด'), open: t('Open', 'ยังมีงาน'), closed: t('Completed', 'เสร็จสิ้น'), historical: t('Historical', 'ประวัติเดิม') };
  const entries = [
    ...visits.map((visit, index) => ({
      id: visit.encounter_id, date: visit.opened_at, href: `/encounters/${key(visit.encounter_id)}?view=history`,
      status: visitStatus(visit, workflows[index].data, workflows[index].isError, t),
    })),
    ...archives.map(archive => ({
      id: archive.encounterId, date: archive.recordedAt, href: historyUrl(patientId, archive.encounterId),
      status: { group: 'historical' as const, label: labels.historical },
    })),
  ];
  const dated = entries.filter(entry => {
    const date = localDate(entry.date);
    return (!dateStart || date >= dateStart) && (!dateEnd || date <= dateEnd);
  }).sort((first, second) => Date.parse(second.date) - Date.parse(first.date));
  const displayed = dated.filter(({ status }) => matchesFilter(status.group, filter));

  function find(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const id = String(new FormData(event.currentTarget).get('patientId')).trim();
    if (id) { setFilter('all'); router.push(historyUrl(id)); }
  }

  return <div className={`stack ${styles.page}`}>
    <Link href="/history" className="back-link"><ArrowLeft size={16} aria-hidden/>{t('Back to recent cases', 'กลับไปยังเคสล่าสุด')}</Link>
    <header className={styles.heading}>
      <h1>{heading}</h1>
      <p>{t('Every visit for this patient and its recorded status.', 'การรับบริการทั้งหมดของผู้ป่วยรายนี้และสถานะที่บันทึกไว้')}</p>
    </header>
    <div className={styles.toolbar}>
      <form className={styles.lookup} onSubmit={find}>
        <input key={patientId} aria-label={t('Patient ID', 'หมายเลขผู้ป่วย')} placeholder={t('Search by patient ID', 'ค้นหาด้วยหมายเลขผู้ป่วย')} name="patientId" type="search" defaultValue={patientId} maxLength={64} required/>
        <button type="submit" aria-label={t('Find visits', 'ค้นหาการรับบริการ')}><Search size={16} aria-hidden/></button>
      </form>
      <div className={styles.filters} role="group" aria-label={t('Filter visits', 'กรองประวัติ')}>
        {filters.map(group => {
          const pending = (archivePending && (group === 'all' || group === 'historical')) || (statusPending && group !== 'all');
          const count = dated.filter(({ status }) => matchesFilter(status.group, group)).length;
          return <button type="button" key={group} aria-pressed={filter === group} disabled={!entries.length} onClick={() => setFilter(group)}>
            {labels[group]} {pending ? '…' : count}
          </button>;
        })}
      </div>
      <DateRange start={dateStart} end={dateEnd} setStart={setDateStart} setEnd={setDateEnd}/>
    </div>
    {timeline.isError && <Failure error={timeline.error} retry={() => void timeline.refetch()}/>}
    {graphs.isError && <Failure error={graphs.error} retry={() => void graphs.refetch()}/>}
    {patient.isError ? <Failure error={patient.error} retry={() => void patient.refetch()}/> : patient.isPending || encounters.isPending ? <Loading/> : encounters.isError ? <Failure error={encounters.error} retry={() => void encounters.refetch()}/> :
      <section className={styles.results} aria-label={t('Visit records', 'รายการการรับบริการ')}>
        {patient.data && <div className={styles.patient}><h2>{patient.data.display_name}</h2><p>{patient.data.patient_id}</p></div>}
        <table className={styles.table}>
          <thead><tr>
            <th scope="col">{t('Date', 'วันที่')}</th>
            <th scope="col">{t('Case', 'เคส')}</th>
            <th scope="col" className={styles.patientColumn}>{t('Patient', 'ผู้ป่วย')}</th>
            <th scope="col">{t('Status', 'สถานะ')}</th>
            <th className={styles.indicator} aria-hidden/>
          </tr></thead>
          <tbody>
            {displayed.map(({ id, date, status, href }) => {
              const reference = id ?? t('No encounter ID', 'ไม่มีรหัสการรับบริการ');
              const action = status.group === 'historical' ? t('Open archive', 'เปิดประวัติเดิม') : t('Open history', 'เปิดประวัติ');
              return <tr className={styles.visitRow} key={href}>
                <td><time dateTime={date}>{displayDate(date, language)}</time></td>
                <th scope="row"><Link href={href} className={styles.caseLink} aria-label={`${action} · ${reference}`}>
                  <span className={styles.reference} data-unassigned={id === null || undefined} title={id || undefined}>{id && status.group !== 'historical' ? caseCode(id) : reference}</span>
                </Link></th>
                <td className={styles.patientColumn}>{patient.data?.display_name || patientId}</td>
                <td><span className={styles.status} data-group={status.group}>{status.label}</span></td>
                <td className={styles.indicator} aria-hidden><ChevronRight size={16}/></td>
              </tr>;
            })}
            {!displayed.length && <tr><td colSpan={5} className={styles.empty}>
              {archivePending && (filter === 'all' || filter === 'historical') ? t('Loading archived records…', 'กำลังโหลดประวัติเดิม…')
                  : !entries.length ? t('No visit or archive records for this patient.', 'ไม่มีข้อมูลการรับบริการหรือประวัติเดิมสำหรับผู้ป่วยรายนี้')
                  : t('No visits match the selected filters.', 'ไม่พบประวัติที่ตรงกับตัวกรอง')}
            </td></tr>}
          </tbody>
        </table>
      </section>}
  </div>;
}

export function ArchiveHistory({ patientId, encounterId, graphId }: { patientId: string; encounterId: string | null; graphId?: string }) {
  const { t, language } = useLocale();
  const { patient, encounters, timeline, graphs } = usePatientHistory(patientId);
  const back = patientId ? historyUrl(patientId) : '/history';
  const sources = [patient, encounters, timeline, graphs];
  const failed = sources.find(query => query.isError && !query.data);
  const loading = !!patientId && sources.some(query => query.isPending);
  const archive = encounters.data && getArchives(patientId, encounters.data, timeline.data || [], graphs.data || [])
    .find(record => record.encounterId === encounterId);
  const graph = graphId && archive?.graphs.find(source => source.graph_id === graphId);
  if (patient.data?.patient_id === patientId && archive && graph) {
    return <ArchivedCaseGraph key={graph.graph_id} graphId={graph.graph_id} patient={patient.data} encounterId={encounterId} backHref={historyUrl(patientId, encounterId)}/>;
  }

  const heading = graphId ? t('Archived Case Graph', 'กราฟเคสในประวัติเดิม') : t('Historical record', 'ข้อมูลในประวัติเดิม');
  const evidence = archive?.items.filter(item => item.data_type !== 'ConfirmedResult').reverse() ?? [];
  const decisions = archive?.items.filter(item => item.data_type === 'ConfirmedResult').reverse() ?? [];
  return <div className={`stack ${styles.page}`}>
    <Link href={back} className="back-link"><ArrowLeft size={16} aria-hidden/>{t('Back to visit history', 'กลับไปยังประวัติการรับบริการ')}</Link>
    <header className={styles.heading}><h1>{heading}</h1>
      {patient.data?.patient_id === patientId && <p>{patient.data.display_name} · {patientId}</p>}
    </header>
    {failed ? <Failure error={failed.error} retry={() => void failed.refetch()}/> : loading ? <Loading/>
      : !archive || graphId ? <p role="alert" className="notice notice-error">{t('This archived record is unavailable for the selected patient and encounter.', 'ไม่พบข้อมูลในประวัติเดิมของผู้ป่วยและการรับบริการที่เลือก')}</p>
        : <>
          <div className={styles.archiveContext}><strong>{encounterId ?? t('No encounter ID', 'ไม่มีรหัสการรับบริการ')}</strong>
            <span className={styles.status} data-group="historical">{t('Read-only', 'ดูได้อย่างเดียว')}</span></div>
          <div className={`encounter-grid ${styles.archiveLayout}`}>
            <section className="panel stack" aria-label={t('Archived evidence', 'หลักฐานในประวัติเดิม')}>
              <h2>{t('Archived evidence', 'หลักฐานในประวัติเดิม')}</h2>
              {evidence.length ? evidence.map(item => <EvidenceItem key={item.item_id} item={item}/>)
                : <p className="muted">{t('No evidence entries are linked to this archive.', 'ไม่มีรายการหลักฐานที่เชื่อมกับประวัตินี้')}</p>}
            </section>
            <div className="stack">
              <section className="panel stack" aria-label={t('Archived staff decisions', 'ผลตัดสินโดยบุคลากรในประวัติเดิม')}>
                <h2>{t('Archived staff decisions', 'ผลตัดสินโดยบุคลากรในประวัติเดิม')}</h2>
                {decisions.length ? decisions.map(item => <EvidenceItem key={item.item_id} item={item}/>)
                  : <p className="muted">{t('No staff decisions are linked to this archive.', 'ไม่มีผลตัดสินโดยบุคลากรที่เชื่อมกับประวัตินี้')}</p>}
              </section>
              <section className="panel stack" aria-label={t('Archived Case Graphs', 'กราฟเคสในประวัติเดิม')}>
                <h2>{t('Archived Case Graphs', 'กราฟเคสในประวัติเดิม')}</h2>
                {archive.graphs.length ? <ul className={`clean-list ${styles.archiveGraphs}`}>
                  {[...archive.graphs].reverse().map(source => <li key={source.graph_id}>
                    <div><strong>{t(`Version ${source.version}`, `เวอร์ชัน ${source.version}`)}</strong><p className="muted">{source.graph_id} · <time dateTime={source.assessment_time}>{displayDate(source.assessment_time, language)}</time></p></div>
                    <Link className="text-link" href={historyUrl(patientId, encounterId, source.graph_id)} aria-label={t(`Open Case Graph ${source.graph_id}`, `เปิดกราฟเคส ${source.graph_id}`)}>{t('Open Case Graph', 'เปิดกราฟเคส')}<ArrowRight size={16} aria-hidden/></Link>
                  </li>)}
                </ul> : <p className="muted">{t('No Case Graphs are linked to this archive.', 'ไม่มีกราฟเคสที่เชื่อมกับประวัตินี้')}</p>}
              </section>
            </div>
          </div>
        </>}
  </div>;
}
