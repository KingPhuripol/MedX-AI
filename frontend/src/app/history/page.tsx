import { History } from '@/components/history';
import { StaffShell } from '@/components/staff-shell';

export default async function Page({ searchParams }: { searchParams: Promise<{ patient?: string }> }) {
  const { patient } = await searchParams;
  return <StaffShell><History patientId={typeof patient === 'string' ? patient : ''}/></StaffShell>;
}
