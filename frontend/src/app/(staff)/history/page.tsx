import { ArchiveHistory, History } from '@/components/history';

export default async function Page({ searchParams }: { searchParams: Promise<{ patient?: string; archive?: string; graph?: string }> }) {
  const { patient, archive, graph } = await searchParams;
  const patientId = typeof patient === 'string' ? patient : '';
  if (patientId && typeof archive === 'string') {
    return <ArchiveHistory patientId={patientId} encounterId={archive || null} graphId={typeof graph === 'string' && graph ? graph : undefined}/>;
  }
  return <History key={patientId} patientId={patientId}/>;
}
