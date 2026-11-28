import type { Schema, Translate } from './api';

export const nodeLabels = (t: Translate): Record<Schema<'NodeKind'>, string> => ({
  reader_text: t('Clinical text', 'อ่านข้อความทางคลินิก'),
  reader_vitals_labs: t('Vitals and lab results', 'อ่านสัญญาณชีพและผลตรวจ'),
  reader_cxr: t('Chest image', 'อ่านภาพถ่ายทรวงอก'),
  reader_ct_mri: t('CT and MRI', 'อ่านภาพ CT และ MRI'),
  red_flag: t('Red-flag rules', 'ตรวจสัญญาณอันตราย'),
  pharma_agent: t('Medication screening', 'คัดกรองยา'),
  reasoning: t('Clinical reasoning', 'ประมวลผลข้อมูลทางคลินิก'),
  human_checkpoint: t('Staff checkpoint', 'จุดทบทวนโดยบุคลากร'),
});

/** Vitals and labs share one reader kind; name each by its node. */
export function nodeTitle(node: { kind: Schema<'NodeKind'>; node_id: string }, labels: Record<Schema<'NodeKind'>, string>, t: Translate) {
  if (node.kind !== 'reader_vitals_labs') return labels[node.kind];
  if (node.node_id.includes('lab')) return t('Lab results', 'อ่านผลตรวจทางห้องปฏิบัติการ');
  if (node.node_id.includes('vital')) return t('Vital signs', 'อ่านสัญญาณชีพ');
  return labels[node.kind];
}

/** Names the nodes behind cited output ids, once each, in citation order. Unknown ids are left out. */
export function citedSources(cites: readonly string[], detail: Schema<'GraphDetail'>, t: Translate) {
  const labels = nodeLabels(t);
  const names = cites.flatMap(cite => {
    const output = detail.outputs.find(candidate => candidate.output_id === cite);
    const node = output && detail.graph.nodes.find(candidate => candidate.node_id === output.node_id);
    return node ? [nodeTitle(node, labels, t)] : [];
  });
  return [...new Set(names)];
}
