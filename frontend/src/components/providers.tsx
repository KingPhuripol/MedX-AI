'use client';

import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';
import { ApiError, type Language, type Translate } from '@/lib/api';
import { FormCheck } from './form-check';

const Locale = createContext<{ language: Language; setLanguage: (language: Language) => void; t: Translate; voiceEnabled: boolean } | null>(null);

export function Providers({ children, initialLanguage, voiceEnabled }: { children: ReactNode; initialLanguage: Language; voiceEnabled: boolean }) {
  const [client] = useState(() => new QueryClient({ defaultOptions: { queries: {
    staleTime: 10_000,
    retry: (count, error) => count < 1 && (!(error instanceof ApiError) || error.status === 0 || error.status >= 500),
  } } }));
  const [language, changeLanguage] = useState(initialLanguage);
  const t = useCallback<Translate>((en, th) => language === 'en' ? en : th, [language]);
  const setLanguage = useCallback((next: Language) => {
    changeLanguage(next);
    document.cookie = `medx-language=${next}; Path=/; Max-Age=31536000; SameSite=Lax`;
  }, []);
  useEffect(() => { document.documentElement.lang = language; }, [language]);
  const locale = useMemo(() => ({ language, setLanguage, t, voiceEnabled }), [language, setLanguage, t, voiceEnabled]);
  return <QueryClientProvider client={client}><Locale.Provider value={locale}>{children}<FormCheck/></Locale.Provider></QueryClientProvider>;
}

export function useLocale() {
  const locale = useContext(Locale);
  if (!locale) throw new Error('Locale provider is missing.');
  return locale;
}
