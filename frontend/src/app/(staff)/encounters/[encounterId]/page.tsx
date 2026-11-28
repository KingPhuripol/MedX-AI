import { Encounter, type View } from '@/components/encounter';

export default async function Page({ params, searchParams }: { params: Promise<{ encounterId: string }>; searchParams: Promise<{ view?: string }> }) {
  const [{ encounterId }, search] = await Promise.all([params, searchParams]);
  const view: View = search.view === 'history' || search.view === 'evidence' ? search.view : 'work';
  return <Encounter key={encounterId} id={encounterId} view={view}/>;
}
