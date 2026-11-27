'use client';

import { useQuery } from '@tanstack/react-query';
import { ArrowRight, History as HistoryIcon, Search } from 'lucide-react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import type { FormEvent } from 'react';
import { api, key, type Schema } from '@/lib/api';
import { displayDate, Failure, Loading } from './common';
import { useLocale } from './providers';
import { patientOptions, useWorklist, workflowOptions } from './worklist';

function VisitRow({ visit }: { visit: Schema<'EncounterView'> }) {
  const { t, language } = useLocale();
  const details = useQuery(workflowOptions(visit.encounter_id));
  const disposition = details.data?.actions.filter(action => ['completed_no_medication', 'pharmacy_review_recorded'].includes(action.kind)).at(-1)?.kind;
  const ongoing = details.data?.work_items.some(work => work.status === 'open' || work.status === 'blocked');
  const status = ongoing ? t('Work remains open', 'ยังมีงานคงค้าง') : disposition === 'completed_no_medication' ? t('Completed without medication', 'เสร็จสิ้นโดยไม่สั่งยา') : disposition === 'pharmacy_review_recorded' ? t('Pharmacy review recorded', 'บันทึกการทบทวนยาแล้ว') : visit.retired_at ? t('Previous intake', 'การรับผู้ป่วยครั้งก่อน') : t('Current intake', 'การรับผู้ป่วยปัจจุบัน');
  return <article className="queue-row history-row"><div><h3>{displayDate(visit.opened_at, language)}</h3><p className="muted machine">{visit.encounter_id}</p></div>
    <span className="badge badge-mint">{status}</span><Link href={`/encounters/${key(visit.encounter_id)}?view=history`} className="btn btn-secondary">{t('Open history', 'เปิดประวัติ')}<ArrowRight size={17} aria-hidden/></Link></article>;
}

export function History({ patientId }: { patientId: string }) {
  const { t } = useLocale();
  const router = useRouter();
  const { rows } = useWorklist();
  const patient = useQuery({ ...patientOptions(patientId), enabled: !!patientId });
  const encounters = useQuery({ queryKey: ['patient-encounters', patientId], queryFn: () => api.get<Schema<'EncounterView'>[]>(`/patients/${key(patientId)}/encounters`), enabled: !!patientId && !!patient.data });
  const known = Array.from(new Map(rows.flatMap(row => row.patient ? [[row.patient.patient_id, row.patient.display_name] as const] : [])).entries());
  function find(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const id = String(new FormData(event.currentTarget).get('patientId')).trim();
    if (id) router.push(`/history?patient=${key(id)}`);
  }
  return <div className="stack page-stack">
    <header className="page-heading"><div><h1>{t('Visit history', 'ประวัติการรับบริการ')}</h1><p>{t('Find prior visits by patient ID.', 'ค้นหาการรับบริการครั้งก่อนด้วยหมายเลขผู้ป่วย')}</p></div><HistoryIcon size={28} aria-hidden/></header>
    <section className="panel stack"><form className="inline history-find" onSubmit={find}>
      <label className="field">{t('Patient ID', 'หมายเลขผู้ป่วย')}<input key={patientId} name="patientId" defaultValue={patientId} maxLength={64} required/></label>
      <button type="submit" className="btn btn-primary"><Search size={17} aria-hidden/>{t('Find visits', 'ค้นหาการรับบริการ')}</button>
    </form>{!patientId && known.length > 0 && <div className="stack"><strong>{t('Patients in your worklist', 'ผู้ป่วยในรายการงานของคุณ')}</strong><ul className="clean-list">{known.map(([id, name]) => <li key={id}><Link className="text-link" href={`/history?patient=${key(id)}`}>{name} <small>({id})</small></Link></li>)}</ul></div>}</section>
    {patientId && (patient.isError ? <Failure error={patient.error} retry={() => void patient.refetch()}/> : patient.isPending || encounters.isPending ? <Loading/> : encounters.isError ? <Failure error={encounters.error} retry={() => void encounters.refetch()}/> :
      <section className="panel queue-panel"><div className="panel-header"><div><h2>{patient.data.display_name}</h2><p className="muted">{patient.data.patient_id}</p></div></div>
        {encounters.data.length === 0 ? <div className="empty-state">{t('No managed encounters for this patient.', 'ไม่มีการรับบริการในระบบสำหรับผู้ป่วยรายนี้')}</div> : encounters.data.map(visit => <VisitRow key={visit.encounter_id} visit={visit}/>)}</section>)}
  </div>;
}
