'use client';

import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query';
import { ArrowRight, ClipboardList, Clock3, FolderOpen, Plus, RefreshCw, Search } from 'lucide-react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { useMemo, useRef, useState, type FormEvent } from 'react';
import { api, ApiError, errorMessage, key, type Schema } from '@/lib/api';
import { BlockedLabel, displayDate, Failure, Loading, WorkLabel } from './common';
import { useLocale } from './providers';
import { useStaff } from './staff-shell';
import styles from './worklist.module.css';

export const patientOptions = (id: string) => ({ queryKey: ['patient', id], queryFn: () => api.get<Schema<'Patient'>>(`/patients/${key(id)}`) });
export const workflowOptions = (id: string) => ({ queryKey: ['workflow', id], queryFn: () => api.get<Schema<'EncounterWorkflow'>>(`/encounters/${key(id)}/workflow`) });
const groups = ['all', 'ready', 'blocked'] as const;
type Group = typeof groups[number];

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
    return { ...row, workflow, patient, ready: row.tasks.some(task => task.status === 'open') };
  });
  return { list, rows, detailsError: workflows.some(q => q.isError) || patients.some(q => q.isError) };
}

function StartVisit({ close }: { close: () => void }) {
  const { t } = useLocale();
  const [existing, setExisting] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [patient, setPatient] = useState<Schema<'Patient'>>();
  const [reloaded, setReloaded] = useState(false);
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
          setPatient(await api.get<Schema<'Patient'>>(`/patients/${key(selected.patient_id)}`));
          command.current = '';
          setReloaded(true);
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
      {reloaded && patient?.encounter_id && <Link className="text-link" href={`/encounters/${key(patient.encounter_id)}`}>{t('Open current encounter', 'เปิดการรับบริการปัจจุบัน')}</Link>}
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
  const startTrigger = useRef<HTMLButtonElement>(null);
  const canStart = ['nurse', 'doctor', 'admin'].includes(user.role);
  const heading = user.role === 'nurse' ? t('Nurse worklist', 'รายการงานพยาบาล') : user.role === 'doctor' ? t('Doctor worklist', 'รายการงานแพทย์') : user.role === 'pharmacist' ? t('Pharmacy worklist', 'รายการงานเภสัชกรรม') : t('Staff worklist', 'รายการงานบุคลากร');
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
  const labels: Record<Group, string> = { all: t('All work', 'งานทั้งหมด'), ready: t('Ready to act', 'พร้อมดำเนินการ'), blocked: t('Waiting or blocked', 'รอหรือยังดำเนินการไม่ได้') };
  const totals: Record<Group, number> = { all: rows.length, ready, blocked: rows.length - ready };
  const displayed = rows.filter(row => (filter === 'all' || (filter === 'ready') === row.ready)
    && [row.id, row.workflow?.encounter.patient_id, row.patient?.display_name, ...row.tasks.map(task => WorkLabel(task.kind, t))]
      .filter(Boolean).join(' ').toLocaleLowerCase().includes(search.trim().toLocaleLowerCase()));
  const count = displayed.length === rows.length
    ? t(`${rows.length} ${rows.length === 1 ? 'encounter' : 'encounters'}`, `${rows.length} การรับบริการ`)
    : t(`${displayed.length} of ${rows.length} ${rows.length === 1 ? 'encounter' : 'encounters'}`, `${displayed.length} จาก ${rows.length} การรับบริการ`);
  const startButton = <button ref={startTrigger} type="button" className="btn btn-primary" onClick={() => setStart(true)}><Plus size={18} aria-hidden/>{t('Start encounter', 'เริ่มการรับบริการ')}</button>;
  const clearFilters = () => { setFilter('all'); setSearch(''); };
  return <div className={`stack page-stack ${styles.page}`}>
    <section className="page-heading"><div><h1>{heading}</h1></div>
      {canStart && !start && rows.length > 0 && startButton}</section>
    {start && <StartVisit close={() => { setStart(false); requestAnimationFrame(() => startTrigger.current?.focus()); }}/>}
    {list.isPending ? <Loading/> : list.isError && !list.data ? <Failure error={list.error} retry={() => void list.refetch()}/> : rows.length === 0 ? !start && <section className={`panel ${styles.empty}`} aria-labelledby="worklist-empty-title">
      <span className={styles.emptyIcon}><ClipboardList size={24} aria-hidden/></span>
      <div className={styles.emptyCopy}><h2 id="worklist-empty-title">{empty.title}</h2><p>{empty.detail}</p></div>
      {canStart ? startButton : <Link className="btn btn-secondary" href="/history">{t('View visit history', 'ดูประวัติการรับบริการ')}<ArrowRight size={16} aria-hidden/></Link>}
    </section> : <>
      {list.isError && <Failure error={list.error} retry={() => void list.refetch()}/>}
      <div className="stat-grid">{groups.map((group, index) => {
        const Icon = [ClipboardList, FolderOpen, Clock3][index];
        return <button key={group} type="button" className={`stat-card stat-${group}`} aria-pressed={filter === group} onClick={() => setFilter(group)}>
          <span className="stat-icon"><Icon size={21} aria-hidden/></span><span><span className="stat-label">{labels[group]}</span><strong>{totals[group]}</strong></span>
        </button>;
      })}</div>
      <section className="panel queue-panel" aria-labelledby="queue-title">
        <div className="panel-header queue-header"><div><h2 id="queue-title">{t('Encounter work', 'งานตามการรับบริการ')}</h2><p className="muted">{count}</p></div>
          <div className="inline"><label className="search-control"><Search size={18} aria-hidden/><input type="search" aria-label={t('Search worklist', 'ค้นหารายการงาน')} placeholder={t('Search name or ID', 'ค้นหาชื่อหรือหมายเลข')} value={search} onChange={event => setSearch(event.target.value)}/></label>
            <button type="button" className="btn btn-icon" aria-label={t('Refresh worklist', 'รีเฟรชรายการงาน')} onClick={() => void list.refetch()}><RefreshCw size={17} className={list.isFetching ? 'spin' : ''} aria-hidden/></button></div></div>
        {detailsError && <p className="notice">{t('Some patient names could not be loaded. Encounters can still be opened by ID.', 'ไม่สามารถโหลดชื่อผู้ป่วยบางรายการ แต่ยังเปิดตามหมายเลขได้')}</p>}
        {displayed.length === 0 ? <div className={styles.noMatches}>
          <div className={styles.emptyCopy}><h3>{t('No matching work', 'ไม่พบงานที่ตรงกับการค้นหา')}</h3><p>{t('Change the search or filters to see other encounters.', 'ปรับคำค้นหรือตัวกรองเพื่อดูการรับบริการอื่น')}</p></div>
          <button type="button" className="btn btn-secondary" onClick={clearFilters}>{t('Reset search and filters', 'ล้างการค้นหาและตัวกรอง')}</button>
        </div> : <div className="queue-rows">
          {displayed.map(({ id, tasks, workflow, patient, ready: isReady }) => {
            const latest = [...tasks].sort((a,b) => b.updated_at.localeCompare(a.updated_at))[0];
            return <article className="queue-row" key={id}>
              <div className="queue-person"><span className="patient-mark" aria-hidden>{patient?.display_name.trim().slice(0, 2) || 'MX'}</span><div><h3>{patient?.display_name || workflow?.encounter.patient_id || id}</h3><small className="muted machine queue-encounter-id" title={id}>{id}</small></div></div>
              <div className="queue-tags">{tasks.map(task => <span className={`badge ${task.status === 'open' ? 'badge-mint' : 'badge-warm'}`} key={task.work_item_id}>{WorkLabel(task.kind, t)}{task.status === 'blocked' && <> · {BlockedLabel(task.blocked_reason, t)}</>}</span>)}</div>
              <div className="queue-meta"><time dateTime={latest.updated_at}>{displayDate(latest.updated_at, language)}</time>{workflow?.encounter.retired_at && <small>{t('Previous intake', 'การรับผู้ป่วยครั้งก่อน')}</small>}</div>
              <Link className={`btn ${isReady ? 'btn-primary' : 'btn-secondary'}`} href={`/encounters/${key(id)}`}>{t('Open visit', 'เปิดเคส')}<ArrowRight size={16} aria-hidden/></Link>
            </article>;
          })}
        </div>}
      </section>
    </>}
  </div>;
}
