import type { Metadata } from 'next';
import { cookies } from 'next/headers';
import { Providers } from '@/components/providers';
import { voiceEnabled } from '@/lib/backend';
import '@fontsource/ibm-plex-sans-thai/400.css';
import '@fontsource/ibm-plex-sans-thai/500.css';
import '@fontsource/ibm-plex-sans-thai/600.css';
import '@fontsource/ibm-plex-sans-thai/700.css';
import './globals.css';

export const metadata: Metadata = { title: 'MedX AI · Staff workspace', description: 'MedX staff clinical workflow', robots: { index: false, follow: false } };

export default async function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  const preference = (await cookies()).get('medx-language')?.value.toLowerCase().split('-')[0];
  const language = preference === 'en' ? 'en' : 'th';
  return <html lang={language}><body><Providers initialLanguage={language} voiceEnabled={voiceEnabled}>{children}</Providers></body></html>;
}
