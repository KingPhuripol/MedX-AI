'use client';

import { useQuery } from '@tanstack/react-query';
import { ArrowLeft, ArrowRight, Download, FileText, List, Network } from 'lucide-react';
import Link from 'next/link';
import { useState } from 'react';
import { api, ApiError, key, type Schema, type Translate } from '@/lib/api';
import { displayDate, Failure, Loading } from './common';
import { CaseHeading, CaseNavigation, EvidenceItem } from './encounter';
import { useLocale } from './providers';
import { OutputDetails, OutputLabel } from './review-form';
import { nodeLabels, nodeTitle } from '@/lib/graph-labels';
import { patientOptions, workflowOptions } from './worklist';
import { alertMessage } from '@/lib/alerts';

const runLabels = (t: Translate): Record<Schema<'NodeStatus'> | Schema<'GraphStatus'>, string> => ({
  pending: t('Pending', 'รอประมวลผล'), running: t('Running', 'กำลังประมวลผล'),
  done: t('Completed', 'เสร็จแล้ว'), completed: t('Completed', 'เสร็จแล้ว'),
  compiled: t('Compiled', 'สร้างกราฟแล้ว'), cached: t('Cached', 'ใช้ผลที่บันทึกไว้'),
  waiting_confirmation: t('Awaiting confirmation', 'รอยืนยัน'), failed: t('Failed', 'ไม่สำเร็จ'),
  skipped: t('Skipped', 'ข้ามขั้นตอน'),
});

type GraphScope = { kind: 'managed'; encounterId: string }
  | { kind: 'archive'; encounterId: string | null; patient: Schema<'Patient'>; backHref: string };

export function CaseGraph({ encounterId, graphId }: { encounterId: string; graphId: string }) {
  return <GraphView graphId={graphId} scope={{ kind: 'managed', encounterId }}/>;
}

export function ArchivedCaseGraph({ encounterId, graphId, patient, backHref }: { encounterId: string | null; graphId: string; patient: Schema<'Patient'>; backHref: string }) {
  return <GraphView graphId={graphId} scope={{ kind: 'archive', encounterId, patient, backHref }}/>;
}

function GraphView({ scope, graphId }: { scope: GraphScope; graphId: string }) {
  const { t, language } = useLocale();
  const labels = nodeLabels(t);
  const statuses = runLabels(t);
  const [view, setView] = useState<'connections' | 'nodes' | 'evidence'>('connections');
  const archived = scope.kind === 'archive';
  const { encounterId } = scope;
  const workflow = useQuery({ ...workflowOptions(encounterId ?? ''), enabled: !archived });
  const patientId = archived ? scope.patient.patient_id : workflow.data?.encounter.patient_id;
  const patient = useQuery({ ...patientOptions(patientId || ''), enabled: !archived && !!patientId });
  const allowed = archived || workflow.data?.encounter.encounter_id === encounterId;
  const graph = useQuery({ queryKey: ['graph', graphId], enabled: allowed, queryFn: () => api.get<Schema<'GraphDetail'>>(`/graphs/${key(graphId)}`) });
  const source = graph.data;
  const belongs = source?.graph.graph_id === graphId && (source.graph.encounter_id ?? null) === encounterId
    && source.graph.patient_id === patientId
    && (archived ? source.graph.reason === 'new_data' : allowed);
  const snapshot = useQuery({ queryKey: ['snapshot', graphId], enabled: belongs, queryFn: () => api.get<Schema<'Snapshot'>>(`/graphs/${key(graphId)}/snapshot`) });
  const frozen = snapshot.data && (!archived || (snapshot.data.patient_id === patientId
    && (snapshot.data.encounter_id ?? null) === encounterId
    && Date.parse(snapshot.data.assessment_time) === Date.parse(source?.graph.assessment_time ?? '')
    && snapshot.data.items?.every(item => item.patient_id === patientId) !== false)) ? snapshot.data : undefined;
  function download() {
    if (!belongs || !source || !frozen) return;
    const file = new Blob([JSON.stringify({ ...source, snapshot: frozen }, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(file);
    const link = document.createElement('a'); link.href = url; link.download = `${graphId}.json`; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  const unavailable = graph.error instanceof ApiError ? graph.error.code : '';
  const alerts = source?.outputs.flatMap(output => output.output_type === 'Alerts' ? output.alerts ?? [] : []) || [];
  const critical = alerts.filter(alert => alert.severity === 'critical');
  const checkpointIds = new Set(source?.graph.nodes.filter(node => node.kind === 'human_checkpoint').map(node => node.node_id));
  const workItems = workflow.data?.work_items ?? [];
  const activeWork = workItems.some(item => item.graph_id === graphId && (item.status === 'open' || item.status === 'blocked'));
  const supersededWork = workItems.some(item => item.graph_id === graphId && item.status === 'superseded');
  const replacement = workflow.data?.reviews?.find(review =>
    review.graph_id && review.graph_id !== graphId && review.checkpoint_node_id && checkpointIds.has(review.checkpoint_node_id),
  );
  const replaced = !archived && !!source && source.status === 'waiting_confirmation' && !activeWork && (supersededWork || !!replacement);
  const statusLabel = (status: Schema<'NodeStatus'> | Schema<'GraphStatus'> | undefined) =>
    replaced && status === 'waiting_confirmation'
      ? t('Replaced by a newer assessment', 'แทนที่ด้วยการประเมินใหม่แล้ว')
      : statuses[status ?? 'pending'];
  return <div className="stack page-stack case-page">
    {archived ? <Link href={scope.backHref} className="back-link"><ArrowLeft size={16} aria-hidden/>{t('Back to historical record', 'กลับไปยังข้อมูลในประวัติเดิม')}</Link> : <>
      <Link href={`/encounters/${key(scope.encounterId)}?view=evidence`} className="back-link"><ArrowLeft size={16} aria-hidden/>{t('Back to encounter evidence', 'กลับไปยังหลักฐานการรับบริการ')}</Link>
      {patient.data && workflow.data && <CaseHeading patient={patient.data} workflow={workflow.data}/>}
      <CaseNavigation id={scope.encounterId} view="graph" graphId={graphId}/>
    </>}
    <header className="graph-heading"><div>{archived ? <>
      <h1>{t('Archived Case Graph', 'กราฟเคสในประวัติเดิม')}</h1>
      <p className="muted">{scope.patient.display_name} · {encounterId ?? t('No encounter ID', 'ไม่มีรหัสการรับบริการ')}</p>
    </> : <h2>{t('Case Graph', 'กราฟเคส')}</h2>}{source && belongs && <p className="muted">{t('Assessment', 'การประเมิน')} · {displayDate(source.graph.assessment_time, language)}</p>}</div>
      <button type="button" className="btn graph-export" onClick={download} disabled={!frozen || !belongs}><Download size={17} aria-hidden/>{t('Export graph JSON', 'ส่งออกกราฟ JSON')}</button></header>
    {!archived && workflow.isError && !workflow.data ? <Failure error={workflow.error} retry={() => void workflow.refetch()}/>
      : (!archived && workflow.isPending) || (allowed && graph.isPending) ? <Loading/>
      : graph.isError && !source ? unavailable === 'graph_pending' || unavailable === 'compile_failed' ? <div className="panel stack" role="status"><strong>{unavailable === 'graph_pending' ? t('Graph is processing', 'กำลังสร้างกราฟ') : t('Graph processing failed', 'สร้างกราฟไม่สำเร็จ')}</strong><button className="btn btn-secondary" type="button" onClick={() => void graph.refetch()}>{t('Refresh', 'รีเฟรช')}</button></div> : <Failure error={graph.error} retry={() => void graph.refetch()}/>
      : !source || !belongs ? <div className="notice notice-error" role="alert">{t('This graph does not belong to the selected encounter.', 'กราฟนี้ไม่อยู่ในการรับบริการที่เลือก')}</div> : <>
        <dl className="graph-counts">
          {[
            [t('Total nodes', 'โหนดทั้งหมด'), source.graph.nodes.length],
            [t('Runs completed', 'ประมวลผลแล้ว'), source.node_runs.filter(run => run.status === 'done' || run.status === 'cached').length],
            [t('Runs failed', 'ประมวลผลไม่สำเร็จ'), source.node_runs.filter(run => run.status === 'failed').length],
            [t('Staff checkpoints', 'จุดทบทวนโดยบุคลากร'), source.graph.nodes.filter(node => node.kind === 'human_checkpoint').length],
          ].map(([label, count]) => <div className="panel" key={label}><dt>{label}</dt><dd>{count}</dd></div>)}
        </dl>
        {replaced && !archived && <div className="notice" role="status">
          <span>{t('This assessment was replaced by a newer assessment.', 'การประเมินนี้ถูกแทนที่ด้วยการประเมินใหม่แล้ว')}</span>
          {replacement?.graph_id && <Link className="text-link" href={`/encounters/${key(scope.encounterId)}/graph/${key(replacement.graph_id)}`}>{t('Open latest assessment', 'เปิดการประเมินล่าสุด')}</Link>}
        </div>}
        {!!critical.length && <div className="notice notice-error graph-alerts">
          <strong>{t('Critical alerts in this assessment', 'สัญญาณวิกฤตในการประเมินนี้')}</strong>
          <ul>{critical.map((alert, index) => <li key={`${alert.rule_id}-${index}`}>{alertMessage(alert, t)}</li>)}</ul>
        </div>}
        <div className="panel graph-canvas">
        <div className="segments graph-toggle" role="group" aria-label={t('Graph display', 'การแสดงกราฟ')}>
          <button type="button" aria-pressed={view === 'connections'} onClick={() => setView('connections')}><Network size={16} aria-hidden/>{t('Connections', 'การเชื่อมต่อ')}</button>
          <button type="button" aria-pressed={view === 'nodes'} onClick={() => setView('nodes')}><List size={16} aria-hidden/>{t('Node runs', 'การประมวลผลโหนด')}</button>
          <button type="button" aria-pressed={view === 'evidence'} onClick={() => setView('evidence')}><FileText size={16} aria-hidden/>{t('Evidence snapshot', 'หลักฐาน ณ เวลาประมวลผล')}</button>
        </div>
        {view === 'connections' ? <Connections key={graphId} detail={source} replaced={replaced}/> : view === 'nodes' ? <section className="stack"><div className="panel-header"><h2>{t('Recorded node runs', 'การประมวลผลโหนดที่บันทึก')}</h2><span className={`badge${replaced && source.status === 'waiting_confirmation' ? '' : ' badge-mint'}`}>{statusLabel(source.status)}</span></div>
          <p className="muted">{t('Assessment time', 'เวลาประเมิน')} · {displayDate(source.graph.assessment_time, language)}</p>
          <ol className="graph-runs clean-list">{source.graph.nodes.map(node => {
            const run = source.node_runs.find(candidate => candidate.node_id === node.node_id);
            const outputs = source.outputs.filter(output => run?.output_ids?.includes(output.output_id));
            const inputs = (source.graph.edges || []).filter(edge => edge.target === node.node_id);
            return <li key={node.node_id} className="evidence-card"><div className="panel-header"><h3>{nodeTitle(node, labels, t)}</h3><span className={`badge ${run?.status === 'failed' ? 'badge-danger' : ''}`}>{statusLabel(run?.status)}</span></div>
              <p className="muted">{node.node_id} · {node.provider.name}{node.provider.model_version && ` · ${node.provider.model_version}`}</p>
              {run?.error && <p className="notice notice-error">{run.error}</p>}
              {!!inputs.length && <p className="muted">{t('From', 'จาก')} {inputs.map(edge => edge.source).join(', ')}</p>}
              {outputs.map(output => <div key={output.output_id} className="review-output"><h4>{OutputLabel(output, t)}</h4><OutputDetails output={output}/></div>)}
            </li>;
          })}</ol></section> : snapshot.isPending ? <Loading/> : snapshot.isError ? <Failure error={snapshot.error} retry={() => void snapshot.refetch()}/>
          : !frozen ? <p className="notice notice-error" role="alert">{t('The saved Snapshot does not match this record.', 'Snapshot ที่บันทึกไว้ไม่ตรงกับข้อมูลนี้')}</p> : <section className="stack">
          <div className="panel-header"><h2>{t('Evidence at assessment', 'หลักฐาน ณ เวลาประเมิน')}</h2><span className="badge">{frozen.items?.length || 0}</span></div>
          {frozen.items?.map(item => <EvidenceItem key={item.item_id} item={item}/>)}</section>}
        </div>
      </>}
  </div>;
}

function Connections({ detail, replaced }: { detail: Schema<'GraphDetail'>; replaced: boolean }) {
  const { t } = useLocale();
  const labels = nodeLabels(t);
  const statuses = runLabels(t);
  const statusLabel = (status: Schema<'NodeStatus'> | undefined) =>
    replaced && status === 'waiting_confirmation'
      ? t('Replaced by a newer assessment', 'แทนที่ด้วยการประเมินใหม่แล้ว')
      : statuses[status ?? 'pending'];
  const nodes = detail.graph.nodes;
  const edges = detail.graph.edges || [];
  const [selectedId, setSelectedId] = useState(nodes[0]?.node_id);
  const selected = nodes.find(node => node.node_id === selectedId);
  const selectedRun = detail.node_runs.find(run => run.node_id === selectedId);
  const layers = new Map<string, number>(nodes.map(node => [node.node_id, 0]));
  // Each layer is the longest path from a source in the compiler's directed acyclic graph.
  for (let i = 1; i < nodes.length; i++) {
    for (const edge of edges) layers.set(edge.target, Math.max(layers.get(edge.target) || 0, (layers.get(edge.source) || 0) + 1));
  }
  const stages = Array.from(new Set(layers.values())).sort((a, b) => a - b);
  return <section className="stack" aria-labelledby="connections-title">
    <h2 id="connections-title">{t('Graph connections', 'การเชื่อมต่อกราฟ')}</h2>
    {stages.length > 1 && <p className="graph-scroll-hint muted">{t('Scroll sideways to see all steps.', 'เลื่อนด้านข้างเพื่อดูทุกขั้นตอน')}</p>}
    <div className="graph-columns" role="group" tabIndex={0} aria-label={t('Graph stages', 'ลำดับขั้นของกราฟ')}>{stages.map(stage => <div className="graph-lane stack compact" key={stage}>
      <span className="graph-stage">{t(`Step ${stage + 1}`, `ขั้นที่ ${stage + 1}`)}</span>
      {nodes.filter(node => layers.get(node.node_id) === stage).map(node => {
        const targets = edges.filter(edge => edge.source === node.node_id);
        const status = detail.node_runs.find(run => run.node_id === node.node_id)?.status;
        return <article className="evidence-card" key={node.node_id}>
          <button type="button" className="graph-node" aria-pressed={node.node_id === selectedId} onClick={() => setSelectedId(node.node_id)}>
            <strong>{nodeTitle(node, labels, t)}</strong><small className="muted">{node.node_id}</small>
          </button>
          {status && <span className={`badge ${status === 'failed' ? 'badge-danger' : ''}`}>{statusLabel(status)}</span>}
          {!!targets.length && <ul className="clean-list graph-edges">{targets.map(edge => <li key={`${edge.source}-${edge.target}-${edge.type}`}><ArrowRight size={14} aria-hidden/><span>{edge.target} <small>· {edge.type}</small></span></li>)}</ul>}
        </article>;
      })}
    </div>)}</div>
    {selected && <section className="graph-selection" aria-live="polite">
      <h3>{t('Node details', 'รายละเอียดโหนด')} · {selected.node_id}</h3>
      <dl className="facts">
        <div><dt>{t('Provider', 'ผู้ประมวลผล')}</dt><dd>{selected.provider.name}</dd></div>
        <div><dt>{t('Run status', 'สถานะการประมวลผล')}</dt><dd>{statusLabel(selectedRun?.status)}</dd></div>
        <div><dt>{t('Evidence inputs', 'จำนวนหลักฐานที่ใช้')}</dt><dd>{selected.input_item_ids?.length ?? 0}</dd></div>
      </dl>
    </section>}
  </section>;
}
