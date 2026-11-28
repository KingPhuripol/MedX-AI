import { CaseGraph } from '@/components/graph-detail';

export default async function Page({ params }: { params: Promise<{ encounterId: string; graphId: string }> }) {
  const { encounterId, graphId } = await params;
  return <CaseGraph encounterId={encounterId} graphId={graphId}/>;
}
