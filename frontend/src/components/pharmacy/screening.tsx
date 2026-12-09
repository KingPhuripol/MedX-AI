import { CircleAlert, CircleCheck } from 'lucide-react';
import type { Schema, Timeline, Translate } from '@/lib/api';
import { festRelevance } from '@/lib/fest';
import {
  allergyAssessmentTime, allergyEvidence, allergyEvidenceLabel, allergyStatusLabel,
  compareEvidenceTimes, homeMedicationUseLabel, latestVisitMedicationEvidence,
} from '@/lib/medication-evidence';
import { AllergenList } from '../allergen-list';
import { MedicineList, timeLabel } from './prescriptions';
import { alertMessage } from '@/lib/alerts';

type Report = Schema<'FestScreeningReport'>;
type Alert = Schema<'Alert'>;
export type EvidenceLabel = (id: string) => string;

/** Name a cited record by what it is and when it was saved, so staff never need to read item IDs. */
export function evidenceLabeler(items: Timeline, t: Translate): EvidenceLabel {
  const byId = new Map(items.map((item) => [item.item_id, item]));
  return (id) => {
    const item = byId.get(id);
    if (!item) return t('Earlier record', 'บันทึกก่อนหน้า');
    const kind = item.data_type === 'MedicationList'
      ? item.list_kind === 'new_order' ? t('Prescription', 'ใบสั่งยา') : t('Medication list', 'รายการยา')
      : item.data_type === 'AllergyHistory' ? t('Allergy history', 'ประวัติการแพ้ยา')
        : item.data_type === 'HomeMedicationReview' ? t('Home medication review', 'การทบทวนยาที่ใช้ประจำ')
          : item.data_type === 'ClinicalText' ? t('Clinical note', 'บันทึกทางคลินิก')
            : item.data_type === 'Vitals' ? t('Vital signs', 'สัญญาณชีพ')
              : item.data_type === 'LabSeries' ? t('Lab results', 'ผลตรวจทางห้องปฏิบัติการ')
                : item.data_type;
    return `${kind} · ${timeLabel(item.available_at, t)}`;
  };
}

function SourceDetails({ ruleId, evidence, label, t }: { ruleId: string; evidence?: string[] | null; label: EvidenceLabel; t: Translate }) {
  return <details className="rx-source-details">
    <summary>{evidence?.length ? `${t('Based on', 'อ้างอิงจาก')} ${evidence.map(label).join(', ')}` : t('Rule details', 'รายละเอียดกฎ')}</summary>
    <div className="muted rx-code">{ruleId}{evidence?.length ? ` · ${evidence.join(', ')}` : ''}</div>
  </details>;
}

const issueLabel = (kind: Schema<'MedicationIssueType'>, t: Translate) => ({
  duplicate_therapy: t('Possible duplicate therapy', 'อาจใช้ยาซ้ำซ้อน'),
  dose_mismatch: t('Dose discrepancy', 'ขนาดยาไม่ตรงกัน'),
  frequency_mismatch: t('Frequency discrepancy', 'ความถี่ไม่ตรงกัน'),
  omission: t('Possible omission', 'อาจมียาที่ตกหล่น'),
  allergy_conflict: t('Possible allergy conflict', 'อาจเกี่ยวข้องกับการแพ้ยา'),
  not_checked: t('Check incomplete', 'ตรวจสอบไม่ครบ'),
})[kind];

const coverageLabel = (status: Schema<'ScreenedMedicationPair'>['status'], t: Translate) => ({
  potential: t('Potential issue', 'อาจพบปัญหา'),
  lookup_complete: t('Lookup complete', 'ค้นข้อมูลครบแล้ว'),
  partial: t('Partial coverage', 'ครอบคลุมบางส่วน'),
  unassessed: t('Unassessed', 'ยังไม่ได้ประเมิน'),
})[status];

function referenceHref(value: string | null) {
  try {
    const url = value ? new URL(value) : null;
    return url && (url.protocol === 'https:' || url.protocol === 'http:') ? url.href : null;
  } catch {
    return null;
  }
}

function reportedPairs(report: Report) {
  return report.pairs.filter((pair) => pair.status === 'potential' || pair.interactions.length > 0
    || (pair.ddinter?.interactions.length ?? 0) > 0 || Object.keys(pair.shared_substances).length > 0);
}

function Coverage({ report, t }: { report: Report; t: Translate }) {
  const byRow = new Map(report.rows.map((row) => [row.row_id, row.medication.name]));
  const potential = report.pairs.filter((pair) => pair.status === 'potential');
  const incomplete = report.pairs.filter((pair) => pair.status === 'partial' || pair.status === 'unassessed');
  const available = report.pairs.length - potential.length - incomplete.length;
  const reported = reportedPairs(report);
  return (
    <div className="stack rx-coverage">
      <h3>{t('Interaction screening', 'การตรวจอันตรกิริยาระหว่างยา')}</h3>
      {report.unavailable_reason && <p className="rx-hold-note">{report.unavailable_reason}</p>}
      {report.pairs.length > 0 && <ul className="clean-list rx-coverage-counts">
        {potential.length > 0 && <li className="badge rx-attention">{t('Potential issues', 'อาจพบปัญหา')} · {potential.length}</li>}
        {incomplete.length > 0 && <li className="badge rx-attention">{t('Incomplete or unassessed', 'ตรวจไม่ครบหรือยังไม่ได้ประเมิน')} · {incomplete.length}</li>}
        {available > 0 && <li className="badge">{t('Lookup complete', 'ค้นข้อมูลครบแล้ว')} · {available}</li>}
      </ul>}
      {reported.length > 0 && <ul className="rx-findings">{reported.map((pair) => <li key={pair.row_ids.join('|')} className="rx-potential">
        <div className="rx-row"><strong>{pair.row_ids.map((id) => byRow.get(id) ?? id).join(' + ')}</strong>
          <span className="badge rx-attention">{coverageLabel(pair.status, t)}</span></div>
        {pair.interactions.map((interaction, index) => <div key={`${interaction.rule_id}-${index}`}>
          <strong title={interaction.relevance}>FEST · {festRelevance(interaction.relevance, t)}</strong>
          <FestText texts={[interaction.consequence]} t={t}/>
        </div>)}
        {pair.ddinter?.interactions.map((interaction, index) => <p key={index}>
          <strong>DDInter · {interaction.severity}</strong> · {interaction.drug_names.join(' + ')}
        </p>)}
        {Object.keys(pair.shared_substances).length > 0 && <p>{t('Shared ingredients', 'ตัวยาที่ซ้ำกัน')} · {Object.values(pair.shared_substances).join(', ')}</p>}
      </li>)}</ul>}
      {report.pairs.length ? (
        <details className="rx-details">
          <summary>{t('Coverage by medication pair', 'ความครอบคลุมรายคู่ยา')} ({report.pairs.length})</summary>
          <ul className="rx-findings rx-details-body">
            {report.pairs.map((pair) => (
              <li key={pair.row_ids.join('|')}>
                <div className="rx-row">
                  <strong>{pair.row_ids.map((id) => byRow.get(id) ?? id).join(' + ')}</strong>
                  <span className={`badge${pair.status === 'lookup_complete' ? '' : ' rx-attention'}`}>{coverageLabel(pair.status, t)}</span>
                </div>
                {(pair.fest_status || pair.ddinter) && <p className="muted">{[
                  pair.fest_status && `FEST · ${coverageLabel(pair.fest_status, t)}`,
                  pair.ddinter && `DDInter · ${coverageLabel(pair.ddinter.status, t)}`,
                ].filter(Boolean).join(' / ')}</p>}
                {Object.keys(pair.shared_substances).length > 0 && <p>{t('Shared ingredients', 'ตัวยาที่ซ้ำกัน')} · {Object.values(pair.shared_substances).join(', ')}</p>}
                {pair.reasons.map((reason, i) => <p className="muted" key={i}>{reason}</p>)}
                {pair.interactions.map((interaction, i) => (
                  <div className="rx-source-result" key={`${interaction.rule_id}-${i}`}>
                    <strong title={interaction.relevance}>FEST · {festRelevance(interaction.relevance, t)}</strong>
                    <FestText texts={[interaction.consequence, interaction.condition, interaction.mechanism]} t={t}/>
                    {interaction.references.map((reference, i) => {
                      const href = referenceHref(reference.url);
                      return href ? <a key={i} href={href} target="_blank" rel="noreferrer">{reference.title || t('Source reference', 'แหล่งอ้างอิง')}</a>
                        : reference.title && <p key={i} className="muted">{reference.title}</p>;
                    })}
                  </div>
                ))}
                {pair.ddinter?.interactions.map((interaction, i) => (
                  <p className="rx-source-result" key={i}><strong>DDInter · {interaction.severity}</strong> {interaction.drug_names.join(' + ')}</p>
                ))}
                {pair.ddinter?.reasons.map((reason, i) => <p key={i} className="muted">{reason}</p>)}
              </li>
            ))}
          </ul>
        </details>
      ) : <p className="muted">{t('No medication pairs were assessed in this report.', 'รายงานนี้ไม่มีการประเมินคู่ยา')}</p>}
      <details className="rx-details">
        <summary>{t('Screening source versions', 'รุ่นของแหล่งข้อมูลคัดกรอง')}</summary>
        <dl className="rx-meta rx-details-body">
          <div><dt>TMT</dt><dd>{report.tmt_release}</dd></div>
          <div><dt>FEST</dt><dd>{report.fest_release || t('Unavailable', 'ไม่พร้อมใช้งาน')}</dd></div>
          <div><dt>DDInter</dt><dd>{report.ddinter_release || t('Unavailable', 'ไม่พร้อมใช้งาน')}</dd></div>
          {report.mapping_version && <div><dt>{t('Mapping', 'การจับคู่ข้อมูล')}</dt><dd>{report.mapping_version}</dd></div>}
        </dl>
      </details>
    </div>
  );
}

/** A short summary of the screening, as in the design: one line per check, with a tick or a flag. */
export function ScreeningSummary({ result, t }: { result: Schema<'MedicationIssues'>; t: Translate }) {
  const issues = result.issues ?? [];
  // Every allergy rule (conflicts and incomplete checks such as undocumented history) belongs on the allergy line.
  const isAllergy = (issue: Schema<'MedicationIssue'>) => issue.issue_type === 'allergy_conflict'
    || issue.rule_id.startsWith('pharma.allergy') || issue.rule_id === 'pharma.tmt.allergy_not_checked';
  const conflicts = issues.filter((issue) => issue.issue_type === 'allergy_conflict').length;
  const allergyChecks = issues.filter((issue) => isAllergy(issue) && issue.issue_type !== 'allergy_conflict');
  const allergy = conflicts + allergyChecks.length;
  const undocumented = allergyChecks.some((issue) => issue.rule_id === 'pharma.allergy_history_undocumented');
  const other = issues.length - allergy;
  const report = result.fest_screening;
  // A pair with a listed FEST or DDInter interaction is a finding even when its coverage is only partial.
  const listed = (pair: Schema<'ScreenedMedicationPair'>) => pair.interactions.length > 0 || (pair.ddinter?.interactions.length ?? 0) > 0;
  const found = report?.pairs.filter((pair) => listed(pair) || pair.status === 'potential') ?? [];
  const potential = found.length;
  const severities = [...new Set(found.flatMap((pair) => [
    ...pair.interactions.map((finding) => `FEST ${festRelevance(finding.relevance, t)}`),
    ...(pair.ddinter?.interactions ?? []).map((finding) => `DDInter ${finding.severity}`),
  ]))].join(', ');
  const incomplete = report?.pairs.filter((pair) => !found.includes(pair) && (pair.status === 'partial' || pair.status === 'unassessed')).length ?? 0;
  const lines: { ok: boolean; text: string }[] = [
    { ok: !allergy, text: conflicts ? t(`${conflicts} possible allergy conflict${conflicts > 1 ? 's' : ''}`, `อาจแพ้ยา ${conflicts} รายการ`)
      : undocumented ? t('Allergy history not documented', 'ยังไม่ได้บันทึกประวัติแพ้ยา')
        : allergy ? t(`Allergy check incomplete (${allergy})`, `ตรวจประวัติแพ้ยาไม่ครบ (${allergy})`)
          : t('No allergy conflict found', 'ไม่พบความเสี่ยงจากประวัติแพ้ยา') },
    { ok: !!report && !report.unavailable_reason && !potential && !incomplete, text: !report || report.unavailable_reason
      ? t('Interaction check not available', 'ตรวจอันตรกิริยาระหว่างยาไม่ได้')
      : potential ? t(`${potential} possible interaction${potential > 1 ? 's' : ''}`, `อาจมีอันตรกิริยาระหว่างยา ${potential} คู่`) + (severities ? ` (${severities})` : '')
        : incomplete ? t(`${incomplete} drug pair${incomplete > 1 ? 's' : ''} only partly covered`, `ตรวจคู่ยาได้บางส่วน ${incomplete} คู่`)
          : t('No drug interaction found', 'ไม่พบปฏิกิริยาระหว่างยา') },
    { ok: !other, text: other ? t(`${other} reconciliation finding${other > 1 ? 's' : ''}`, `พบประเด็นการทบทวนรายการยา ${other} รายการ`)
      : t('No duplicate, dose or omission issue found', 'ไม่พบยาซ้ำซ้อน ขนาดยา หรือยาที่ตกหล่น') },
  ];
  return <div className="rx-summary">
    <ul className="clean-list">{lines.map((line) => <li key={line.text} data-ok={line.ok || undefined}>
      {line.ok ? <CircleCheck size={18} aria-hidden /> : <CircleAlert size={18} aria-hidden />}<span>{line.text}</span>
    </li>)}</ul>
    <p className="muted small">{t('The system result is advice only. Check it and use your own judgement before deciding.', 'ผลประเมินจากระบบเป็นเพียงข้อมูลแนะนำ โปรดตรวจสอบและใช้วิจารณญาณก่อนพิจารณา')}</p>
  </div>;
}

export function ScreeningOutput({ result, label, t }: { result: Schema<'MedicationIssues'>; label: EvidenceLabel; t: Translate }) {
  const issues = result.issues ?? [];
  const isAllergyCheck = (issue: Schema<'MedicationIssue'>) => issue.rule_id === 'pharma.tmt.allergy_not_checked';
  const isAllergyIssue = (issue: Schema<'MedicationIssue'>) => issue.issue_type === 'allergy_conflict' || isAllergyCheck(issue);
  const allergyIssues = issues.filter(isAllergyIssue);
  const checks = new Map<string, typeof issues>();
  for (const issue of issues) {
    if (isAllergyIssue(issue)) continue;
    const label = issueLabel(issue.issue_type, t);
    const group = checks.get(label) ?? [];
    group.push(issue);
    checks.set(label, group);
  }
  const findings = (group: typeof issues) => <ul className="rx-findings">
    {group.map((issue, index) => <li key={`${issue.rule_id}-${index}`}>
      <div className="rx-row"><strong>{isAllergyCheck(issue) ? t('Allergy check incomplete', 'ตรวจสอบการแพ้ยาไม่ครบ') : issueLabel(issue.issue_type, t)}</strong></div>
      <p className="rx-drugs">{issue.drugs.map(drug => drug.name).join(', ')}</p>
      {issue.explanation && <p>{issue.explanation}</p>}
      <SourceDetails ruleId={issue.rule_id} evidence={issue.conflicting_sources} label={label} t={t} />
    </li>)}
  </ul>;
  return (
    <div className="stack">
      {!!allergyIssues.length && findings(allergyIssues)}
      {[...checks].map(([label, group]) => <details className="rx-details" key={label}>
        <summary>{label} ({group.length})</summary><div className="rx-details-body">{findings(group)}</div>
      </details>)}
      {!issues.length && <p className="muted">{t('Reconciliation rules reported no issues for this screening.', 'กฎการตรวจสอบรายการยาไม่พบประเด็นในผลตรวจครั้งนี้')}</p>}
      {result.fest_screening ? <Coverage report={result.fest_screening} t={t} />
        : <p className="rx-hold-note">{t('This report has no interaction-source coverage data.', 'รายงานนี้ไม่มีข้อมูลความครอบคลุมของแหล่งตรวจอันตรกิริยาระหว่างยา')}</p>}
    </div>
  );
}

export function AlertList({ alerts, label, t }: { alerts: Alert[]; label: EvidenceLabel; t: Translate }) {
  const severity = { critical: t('Critical', 'วิกฤต'), warning: t('Warning', 'เฝ้าระวัง'), info: t('Information', 'ข้อมูล') };
  return <ul className="rx-findings">{alerts.map((alert, index) => (
    <li className={alert.severity === 'critical' ? 'rx-critical' : undefined} key={`${alert.rule_id}-${index}`}>
      <span className={`badge${alert.severity === 'info' ? '' : ' rx-attention'}`}>{severity[alert.severity]}</span>
      <p>{alertMessage(alert, t)}</p>
      <SourceDetails ruleId={alert.rule_id} evidence={alert.evidence} label={label} t={t} />
    </li>
  ))}</ul>;
}

export function ClinicalContext({ timeline, encounterId, snapshot, t }: {
  timeline: Timeline; encounterId: string; snapshot?: Schema<'Snapshot'>; t: Translate;
}) {
  const items = snapshot ? snapshot.items ?? [] : timeline;
  const ordered = [...items].sort((a, b) => compareEvidenceTimes(a.available_at, b.available_at)
    || (a.item_id < b.item_id ? -1 : a.item_id > b.item_id ? 1 : 0));
  const allergies = allergyEvidence(items);
  const assessments = [...allergies.latest, ...allergies.carried];
  const earlierAllergies = allergies.ordered.filter((item) => !assessments.includes(item));
  const earlierAllergens = [...new Set(earlierAllergies.flatMap((item) => item.allergens ?? []))];
  const reviewed = latestVisitMedicationEvidence(ordered, encounterId, 'HomeMedicationReview');
  const lists = ordered.filter((item): item is Schema<'MedicationList'> => item.data_type === 'MedicationList' && (item.list_kind === 'prior'
    || (item.list_kind === 'patient_reported' && item.encounter_id === encounterId)));
  const homeSummary = reviewed ? reviewed.entries.map(entry => `${entry.medication.name} (${homeMedicationUseLabel(t, entry.current_use)})`).join(', ')
    || t('Reviewed, none listed', 'ทบทวนแล้ว ไม่มีรายการ') : t('No verified review', 'ยังไม่ได้ยืนยัน');
  return <section className="panel stack rx-context" aria-labelledby="rx-clinical-context">
    <h2 id="rx-clinical-context" className="rx-hidden">{snapshot ? t('Medication evidence in the screening snapshot', 'ข้อมูลการใช้ยาในสแนปช็อตการคัดกรอง')
      : t('Current medication evidence', 'ข้อมูลการใช้ยาปัจจุบัน')}</h2>
    <dl className="rx-context-summary">
      <div><dt>{t('Allergies', 'ประวัติแพ้ยา')}</dt>
        <dd>{assessments.length ? assessments.map((item) => <span key={item.item_id} className={item.status === 'present' ? 'badge badge-danger' : 'badge'}>
          {allergyEvidenceLabel(item, encounterId, t)}
        </span>) : t('No assessment recorded', 'ยังไม่ได้บันทึก')}</dd>
      </div>
      <div><dt>{t('Home medicines', 'ยาที่ใช้ประจำ')}</dt><dd>{reviewed?.entries.length
        ? reviewed.entries.map((entry, index) => <span className="badge rx-chip" key={index}>{entry.medication.name} · {homeMedicationUseLabel(t, entry.current_use)}</span>)
        : <span className="badge rx-chip">{homeSummary}</span>}</dd></div>
    </dl>
    <details className="rx-context-source">
      <summary>{snapshot ? `${t('Screening snapshot', 'ข้อมูลที่ใช้คัดกรอง')} · ${timeLabel(snapshot.assessment_time, t)}` : t('Patient timeline', 'ประวัติของผู้ป่วย')}
        {!!earlierAllergens.length && <span className="rx-allergen-summary">{t('Earlier documented allergens', 'สารก่อภูมิแพ้ที่บันทึกไว้ก่อนหน้า')} · {earlierAllergens.join(', ')}</span>}
      </summary>
    <div className="rx-context-grid">
      <div className="stack">
        <h3>{t('Documented allergies', 'ประวัติแพ้ยาที่บันทึกไว้')}</h3>
        {assessments.length ? assessments.map((item) => <div className="rx-context-record" key={item.item_id}>
          <strong>{allergyEvidenceLabel(item, encounterId, t)}</strong>
          <div className="muted">{timeLabel(allergyAssessmentTime(item), t)}</div>
          <div className="rx-code muted rx-reference">{item.item_id}</div>
        </div>) : <p className="muted">{t('No structured allergy assessment recorded.', 'ยังไม่มีการบันทึกการประเมินประวัติแพ้ยา')}</p>}
        {earlierAllergies.length > 0 && <details className="rx-details">
          <summary>{t('Earlier allergy assessments', 'ประวัติการประเมินการแพ้ยาก่อนหน้า')} ({earlierAllergies.length})
            {earlierAllergens.length > 0 && <span className="rx-allergen-summary">{earlierAllergens.join(', ')}</span>}
          </summary>
          <ul className="rx-findings rx-details-body">{earlierAllergies.map((item) => <li key={item.item_id}>
            <strong>{allergyStatusLabel(t, item.status)}</strong>
            {!!item.allergens?.length && <AllergenList item={item} t={t}/>}
            <div className="muted">{timeLabel(allergyAssessmentTime(item), t)}{item.encounter_id !== encounterId && ` · ${t('Other visit', 'การรับบริการครั้งอื่น')}`}</div>
            <div className="rx-code muted rx-reference">{item.item_id}</div>
          </li>)}</ul>
        </details>}
      </div>
      <div className="stack">
        <h3>{t('Home medication review', 'การทบทวนยาที่ใช้ประจำ')}</h3>
        {reviewed ? <>
          <p className="muted">{timeLabel(reviewed.available_at, t)}</p>
          {reviewed.entries.length ? <details className="rx-details"><summary>
            {t('Reviewed home medicines', 'ยาที่ใช้ประจำวันที่ทบทวนแล้ว')} ({reviewed.entries.length})
          </summary><div className="stack rx-details-body">
            <div className="rx-code muted rx-reference">{reviewed.item_id}</div>
            <ul className="rx-findings">{reviewed.entries.map((entry, i) => <li key={i}>
              <MedicineList lines={[entry.medication]} t={t} />
              <div className="muted">{homeMedicationUseLabel(t, entry.current_use)}{entry.expected_order ? ` · ${t('Order planned', 'มีแผนสั่งยา')}` : ''}</div>
            </li>)}</ul>
          </div></details> : <p className="muted">{t('Reviewed with no home medicines listed.', 'ทบทวนแล้วและไม่พบรายการยาที่ใช้ประจำ')}</p>}
        </> : <p className="muted">{t('No verified home medication review is recorded for this visit.', 'ยังไม่มีการยืนยันรายการยาที่ใช้ประจำสำหรับครั้งนี้')}</p>}
        {!!lists.length && <details className="rx-details"><summary>{t('Other recorded medication lists', 'รายการยาอื่นที่บันทึกไว้')} ({lists.length})</summary>
          <div className="stack rx-details-body">{lists.map((list) => <div key={list.item_id}>
            <strong>{list.list_kind === 'patient_reported' ? t('Patient reported', 'ผู้ป่วยแจ้ง') : t('Prior medication list', 'รายการยาก่อนเข้ารับบริการ')}</strong>
            <div className="rx-code muted">{list.item_id}</div>
            <MedicineList lines={list.entries ?? []} t={t} />
          </div>)}</div>
        </details>}
      </div>
    </div>
    </details>
  </section>;
}

/** FEST is the Norwegian interaction source: its free text is Norwegian, so keep it folded behind the translated severity. */
function FestText({ texts, t }: { texts: (string | null | undefined)[]; t: Translate }) {
  const shown = texts.filter(Boolean);
  if (!shown.length) return null;
  return <details className="rx-fest-text">
    <summary className="muted">{t('Original FEST note (Norwegian)', 'ข้อความต้นฉบับจาก FEST (ภาษานอร์เวย์)')}</summary>
    {shown.map((text, i) => <p key={i} lang="no">{text}</p>)}
  </details>;
}
