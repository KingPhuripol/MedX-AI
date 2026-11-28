import { History } from '@/components/history';

export default async function Page({ searchParams }: { searchParams: Promise<{ patient?: string }> }) {
  const { patient } = await searchParams;
  return <History patientId={typeof patient === 'string' ? patient : ''}/>;
}
