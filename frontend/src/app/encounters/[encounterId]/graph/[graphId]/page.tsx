import { CaseGraph } from '@/components/graph-detail';
import { StaffShell } from '@/components/staff-shell';

export default async function Page({ params }: { params: Promise<{ encounterId: string; graphId: string }> }) {
  const { encounterId, graphId } = await params;
  return <StaffShell><CaseGraph encounterId={encounterId} graphId={graphId}/></StaffShell>;
}
