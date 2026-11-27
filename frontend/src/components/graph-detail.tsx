'use client';

import { useQuery } from '@tanstack/react-query';
import { ArrowLeft, ArrowRight, Download, FileText, List, Network } from 'lucide-react';
import Link from 'next/link';
import { useState } from 'react';
import { api, ApiError, key, type Schema } from '@/lib/api';
import { displayDate, Failure, Loading } from './common';
import { EvidenceItem } from './encounter';
import { useLocale } from './providers';
import { OutputDetails, OutputLabel } from './review-form';

export function CaseGraph({ encounterId, graphId }: { encounterId: string; graphId: string }) {
  const { t, language } = useLocale();
  const [view, setView] = useState<'connections' | 'nodes' | 'evidence'>('connections');
  const graph = useQuery({ queryKey: ['graph', graphId], queryFn: () => api.get<Schema<'GraphDetail'>>(`/graphs/${key(graphId)}`) });
  const belongs = graph.data?.graph.encounter_id === encounterId;
  const snapshot = useQuery({ queryKey: ['snapshot', graphId], enabled: !!graph.data && belongs, queryFn: () => api.get<Schema<'Snapshot'>>(`/graphs/${key(graphId)}/snapshot`) });
  function download() {
    if (!graph.data || !snapshot.data) return;
    const file = new Blob([JSON.stringify({ ...graph.data, snapshot: snapshot.data }, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(file);
    const link = document.createElement('a'); link.href = url; link.download = `${graphId}.json`; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  const source = graph.data;
  const unavailable = graph.error instanceof ApiError ? graph.error.code : '';
  return <div className="stack page-stack">
    <Link href={`/encounters/${key(encounterId)}?view=evidence`} className="back-link"><ArrowLeft size={16} aria-hidden/>{t('Back to encounter evidence', 'กลับไปยังหลักฐานการรับบริการ')}</Link>
    <header className="page-heading"><div><h1>{t('Case Graph', 'กราฟเคส')}</h1><p className="machine">{graphId}</p></div>
      <button type="button" className="btn btn-secondary" onClick={download} disabled={!snapshot.data || !belongs}><Download size={17} aria-hidden/>{t('Export graph JSON', 'ส่งออกกราฟ JSON')}</button></header>
    {graph.isPending ? <Loading/> : graph.isError && !source ? unavailable === 'graph_pending' || unavailable === 'compile_failed' ? <div className="panel stack" role="status"><strong>{unavailable === 'graph_pending' ? t('Graph is processing', 'กำลังสร้างกราฟ') : t('Graph processing failed', 'สร้างกราฟไม่สำเร็จ')}</strong><button className="btn btn-secondary" type="button" onClick={() => void graph.refetch()}>{t('Refresh', 'รีเฟรช')}</button></div> : <Failure error={graph.error} retry={() => void graph.refetch()}/>
      : !source || !belongs ? <div className="notice notice-error" role="alert">{t('This graph does not belong to the selected encounter.', 'กราฟนี้ไม่อยู่ในการรับบริการที่เลือก')}</div> : <>
        <div className="segments" role="group" aria-label={t('Graph display', 'การแสดงกราฟ')}>
          <button type="button" aria-pressed={view === 'connections'} onClick={() => setView('connections')}><Network size={16} aria-hidden/>{t('Connections', 'การเชื่อมต่อ')}</button>
          <button type="button" aria-pressed={view === 'nodes'} onClick={() => setView('nodes')}><List size={16} aria-hidden/>{t('Node runs', 'การประมวลผลโหนด')}</button>
          <button type="button" aria-pressed={view === 'evidence'} onClick={() => setView('evidence')}><FileText size={16} aria-hidden/>{t('Evidence snapshot', 'หลักฐาน ณ เวลาประมวลผล')}</button>
        </div>
        {view === 'connections' ? <Connections detail={source}/> : view === 'nodes' ? <section className="panel stack"><div className="panel-header"><h2>{t('Recorded node runs', 'การประมวลผลโหนดที่บันทึก')}</h2><span className="badge badge-mint">{source.status.replaceAll('_', ' ')}</span></div>
          <p className="muted">{t('Assessment time', 'เวลาประเมิน')} · {displayDate(source.graph.assessment_time, language)}</p>
          <ol className="graph-runs clean-list">{source.graph.nodes.map(node => {
            const run = source.node_runs.find(candidate => candidate.node_id === node.node_id);
            const outputs = source.outputs.filter(output => run?.output_ids?.includes(output.output_id));
            const inputs = (source.graph.edges || []).filter(edge => edge.target === node.node_id);
            return <li key={node.node_id} className="evidence-card"><div className="panel-header"><h3>{node.kind.replaceAll('_', ' ')}</h3><span className={`badge ${run?.status === 'failed' ? 'badge-danger' : ''}`}>{run?.status.replaceAll('_', ' ') || t('Pending', 'รอประมวลผล')}</span></div>
              <p className="muted">{node.node_id} · {node.provider.name}{node.provider.model_version && ` · ${node.provider.model_version}`}</p>
              {run?.error && <p className="notice notice-error">{run.error}</p>}
              {!!inputs.length && <p className="muted">{t('From', 'จาก')} {inputs.map(edge => edge.source).join(', ')}</p>}
              {outputs.map(output => <div key={output.output_id} className="review-output"><h4>{OutputLabel(output, t)}</h4><OutputDetails output={output}/></div>)}
            </li>;
          })}</ol></section> : snapshot.isPending ? <Loading/> : snapshot.isError ? <Failure error={snapshot.error} retry={() => void snapshot.refetch()}/> : <section className="panel stack">
          <div className="panel-header"><h2>{t('Evidence at assessment', 'หลักฐาน ณ เวลาประเมิน')}</h2><span className="badge">{snapshot.data.items?.length || 0}</span></div>
          {snapshot.data.items?.map(item => <EvidenceItem key={item.item_id} item={item}/>)}</section>}
      </>}
  </div>;
}

function Connections({ detail }: { detail: Schema<'GraphDetail'> }) {
  const { t } = useLocale();
  const nodes = detail.graph.nodes;
  const edges = detail.graph.edges || [];
  const layers = new Map<string, number>(nodes.map(node => [node.node_id, 0]));
  // Each layer is the longest path from a source in the compiler's directed acyclic graph.
  for (let i = 1; i < nodes.length; i++) {
    for (const edge of edges) layers.set(edge.target, Math.max(layers.get(edge.target) || 0, (layers.get(edge.source) || 0) + 1));
  }
  const stages = Array.from(new Set(layers.values())).sort((a, b) => a - b);
  return <section className="panel stack" aria-labelledby="connections-title">
    <h2 id="connections-title">{t('Graph connections', 'การเชื่อมต่อกราฟ')}</h2>
    <div className="graph-columns">{stages.map(stage => <div className="graph-lane stack compact" key={stage}>
      {nodes.filter(node => layers.get(node.node_id) === stage).map(node => {
        const targets = edges.filter(edge => edge.source === node.node_id);
        const status = detail.node_runs.find(run => run.node_id === node.node_id)?.status;
        return <article className="evidence-card" key={node.node_id}>
          <div className="panel-header"><h3>{node.kind.replaceAll('_', ' ')}</h3>{status && <span className="badge">{status.replaceAll('_', ' ')}</span>}</div>
          <small className="muted machine">{node.node_id}</small>
          {!!targets.length && <ul className="clean-list graph-edges">{targets.map(edge => <li key={`${edge.source}-${edge.target}-${edge.type}`}><ArrowRight size={14} aria-hidden/><span>{edge.target} <small>· {edge.type}</small></span></li>)}</ul>}
        </article>;
      })}
    </div>)}</div>
  </section>;
}
