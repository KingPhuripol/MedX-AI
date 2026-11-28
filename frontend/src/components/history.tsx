'use client';

import { useQueries, useQuery } from '@tanstack/react-query';
import { ArrowRight, CalendarDays, Search } from 'lucide-react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { useState, type FormEvent } from 'react';
import { api, key, type Schema, type Translate } from '@/lib/api';
import { displayDate, Failure, Loading } from './common';
import { useLocale } from './providers';
import { useStaff } from './staff-shell';
import { patientOptions, useWorklist, workflowOptions } from './worklist';
import styles from './history.module.css';

type Visit = Schema<'EncounterView'>;
type VisitGroup = 'open' | 'previous' | 'closed' | 'unknown';

function visitStatus(visit: Visit, workflow: Schema<'EncounterWorkflow'> | undefined, failed: boolean, t: Translate): { group: VisitGroup; label: string } {
  if (!workflow) return { group: 'unknown', label: failed ? t('Status unavailable', 'ไม่สามารถโหลดสถานะ') : t('Loading status…', 'กำลังโหลดสถานะ…') };
  if (workflow.work_items.some(work => work.status === 'open' || work.status === 'blocked')) {
    return { group: 'open', label: t('Work remains open', 'ยังมีงานคงค้าง') };
  }
  const disposition = workflow.actions.filter(action => ['completed_no_medication', 'pharmacy_review_recorded'].includes(action.kind)).at(-1)?.kind;
  if (disposition === 'completed_no_medication') return { group: 'closed', label: t('Completed without medication', 'เสร็จสิ้นโดยไม่สั่งยา') };
  if (disposition === 'pharmacy_review_recorded') return { group: 'closed', label: t('Pharmacy review recorded', 'บันทึกการทบทวนยาแล้ว') };
  return visit.retired_at
    ? { group: 'previous', label: t('Previous intake', 'การรับผู้ป่วยครั้งก่อน') }
    : { group: 'open', label: t('Current intake', 'การรับผู้ป่วยปัจจุบัน') };
}

function localDate(iso: string) {
  const date = new Date(iso);
  const month = String(date.getMonth() + 1).padStart(2, '0');
  const day = String(date.getDate()).padStart(2, '0');
  return `${date.getFullYear()}-${month}-${day}`;
}

const filters = ['all', 'open', 'closed'] as const;
type Filter = typeof filters[number];

export function History({ patientId }: { patientId: string }) {
  const { t, language } = useLocale();
  const { role } = useStaff();
  const router = useRouter();
  const { rows } = useWorklist();
  const [filter, setFilter] = useState<Filter>('all');
  const [dateStart, setDateStart] = useState('');
  const [dateEnd, setDateEnd] = useState('');
  const patient = useQuery({ ...patientOptions(patientId), enabled: !!patientId });
  const encounters = useQuery({ queryKey: ['patient-encounters', patientId], queryFn: () => api.get<Visit[]>(`/patients/${key(patientId)}/encounters`), enabled: !!patientId && !!patient.data });
  const visits = encounters.data || [];
  const workflows = useQueries({ queries: visits.map(visit => workflowOptions(visit.encounter_id)) });
  const known = Array.from(new Map(rows.flatMap(row => row.patient ? [[row.patient.patient_id, row.patient.display_name] as const] : [])).entries());
  const heading = role === 'nurse' ? t('Visit history', 'ประวัติการคัดกรอง')
    : role === 'doctor' ? t('Visit history', 'ประวัติการรักษา')
      : role === 'pharmacist' ? t('Visit history', 'ประวัติการตรวจใบสั่งยา') : t('Visit history', 'ประวัติการรับบริการ');
  const labels = { all: t('All', 'ทั้งหมด'), open: t('Open', 'ยังมีงาน'), closed: t('Completed', 'เสร็จสิ้น') };
  const dated = visits.map((visit, index) => ({ visit, status: visitStatus(visit, workflows[index].data, workflows[index].isError, t) }))
    .filter(({ visit }) => {
      const date = localDate(visit.opened_at);
      return (!dateStart || date >= dateStart) && (!dateEnd || date <= dateEnd);
    });
  const displayed = dated.filter(({ status }) => filter === 'all' || filter === status.group);

  function find(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const id = String(new FormData(event.currentTarget).get('patientId')).trim();
    if (id) router.push(`/history?patient=${key(id)}`);
  }

  return <div className={`stack ${styles.page}`}>
    <header className={styles.heading}>
      <h1>{heading}</h1>
      <p>{t('Find prior visits by patient ID and check their recorded status.', 'ค้นหาการรับบริการด้วยหมายเลขผู้ป่วยและตรวจสอบสถานะที่บันทึกไว้')}</p>
    </header>
    <div className={styles.toolbar}>
      <form className={styles.lookup} onSubmit={find}>
        <input key={patientId} aria-label={t('Patient ID', 'หมายเลขผู้ป่วย')} placeholder={t('Search by patient ID', 'ค้นหาด้วยหมายเลขผู้ป่วย')} name="patientId" type="search" defaultValue={patientId} maxLength={64} required/>
        <button type="submit" aria-label={t('Find visits', 'ค้นหาการรับบริการ')}><Search size={16} aria-hidden/></button>
      </form>
      <div className={styles.filters} role="group" aria-label={t('Filter visits', 'กรองประวัติ')}>
        {filters.map(group => <button type="button" key={group} aria-pressed={filter === group} disabled={!visits.length} onClick={() => setFilter(group)}>
          {labels[group]} {group === 'all' ? dated.length : dated.filter(({ status }) => status.group === group).length}
        </button>)}
      </div>
      <details className={styles.dateRange}>
        <summary><CalendarDays size={16} aria-hidden/>{dateStart || dateEnd ? [dateStart, dateEnd].filter(Boolean).join(' – ') : t('Start date – End date', 'วันที่เริ่มต้น – วันที่สิ้นสุด')}</summary>
        <div className={styles.dateFields}>
          <label className="field">{t('Start date', 'วันที่เริ่มต้น')}<input type="date" value={dateStart} max={dateEnd || undefined} onChange={event => setDateStart(event.target.value)}/></label>
          <label className="field">{t('End date', 'วันที่สิ้นสุด')}<input type="date" value={dateEnd} min={dateStart || undefined} onChange={event => setDateEnd(event.target.value)}/></label>
          {(dateStart || dateEnd) && <button type="button" className="btn btn-secondary" onClick={() => { setDateStart(''); setDateEnd(''); }}>{t('Clear dates', 'ล้างวันที่')}</button>}
        </div>
      </details>
    </div>
    {patientId && patient.isError ? <Failure error={patient.error} retry={() => void patient.refetch()}/> : patientId && (patient.isPending || encounters.isPending) ? <Loading/> : encounters.isError ? <Failure error={encounters.error} retry={() => void encounters.refetch()}/> :
      <section className={styles.results} aria-label={t('Visit records', 'รายการการรับบริการ')}>
        {patient.data && patientId && <div className={styles.patient}><h2>{patient.data.display_name}</h2><p>{patient.data.patient_id}</p></div>}
        <table className={styles.table}>
          <thead><tr>
            <th scope="col">{t('Opened', 'เวลาเปิดเคส')}</th>
            <th scope="col">{t('Encounter', 'รหัสการรับบริการ')}</th>
            <th scope="col" className={styles.patientColumn}>{t('Patient', 'ผู้ป่วย')}</th>
            <th scope="col">{t('Status', 'สถานะ')}</th>
            <th scope="col" className={styles.actionColumn}><span className="sr-only">{t('Open visit', 'เปิดการรับบริการ')}</span></th>
          </tr></thead>
          <tbody>
            {displayed.map(({ visit, status }) => <tr key={visit.encounter_id}>
              <td><time dateTime={visit.opened_at}>{displayDate(visit.opened_at, language)}</time></td>
              <th scope="row"><span className={styles.reference} title={visit.encounter_id}>{visit.encounter_id}</span></th>
              <td className={styles.patientColumn}>{patient.data?.display_name || visit.patient_id}</td>
              <td><span className={styles.status} data-group={status.group}>{status.label}</span></td>
              <td className={styles.actionColumn}><Link href={`/encounters/${key(visit.encounter_id)}?view=history`} className={styles.open} aria-label={t('Open history', 'เปิดประวัติ')}>
                <span>{t('Open', 'เปิด')}</span><ArrowRight size={15} aria-hidden/>
              </Link></td>
            </tr>)}
            {!displayed.length && <tr><td colSpan={5} className={styles.empty}>
              {!patientId ? t('Enter a patient ID to see recorded visits.', 'ระบุหมายเลขผู้ป่วยเพื่อดูประวัติการรับบริการ')
                : !visits.length ? t('No managed encounters for this patient.', 'ไม่มีการรับบริการในระบบสำหรับผู้ป่วยรายนี้')
                  : t('No visits match the selected filters.', 'ไม่พบประวัติที่ตรงกับตัวกรอง')}
            </td></tr>}
          </tbody>
        </table>
      </section>}
    {!patientId && known.length > 0 && <div className={styles.known}>
      <h2>{t('Patients in your worklist', 'ผู้ป่วยในรายการงานของคุณ')}</h2>
      <ul>{known.map(([id, name]) => <li key={id}><Link className="text-link" href={`/history?patient=${key(id)}`}>{name} <small>({id})</small></Link></li>)}</ul>
    </div>}
  </div>;
}
