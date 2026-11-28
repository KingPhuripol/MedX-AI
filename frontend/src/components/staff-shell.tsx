'use client';

import { useQuery, useQueryClient } from '@tanstack/react-query';
import { ClipboardList, History, LogOut, Radio, UserRound } from 'lucide-react';
import Link from 'next/link';
import { usePathname, useRouter, useSearchParams } from 'next/navigation';
import { createContext, useContext, useEffect, useState, type ReactNode } from 'react';
import { api, errorMessage, notifySessionChange, type Schema } from '@/lib/api';
import { Brand, Failure, isUnauthorized, LanguageSwitch, Loading, RoleLabel } from './common';
import { useLocale } from './providers';

const User = createContext<Schema<'User'> | null>(null);
export function useStaff() {
  const user = useContext(User);
  if (!user) throw new Error('Staff session is missing.');
  return user;
}

const streamEvents = ['item_added', 'workflow_updated', 'checkpoint_waiting', 'checkpoint_decided', 'graph_compiled'];

export function StaffShell({ children }: { children: ReactNode }) {
  const router = useRouter();
  const pathname = usePathname();
  const view = useSearchParams().get('view');
  const cache = useQueryClient();
  const { t } = useLocale();
  const session = useQuery({ queryKey: ['session'], queryFn: () => api.currentUser(), staleTime: 20_000, refetchInterval: 30_000 });
  const [connection, setConnection] = useState<'connecting' | 'live' | 'reconnecting'>('connecting');
  const [error, setError] = useState<unknown>();
  const staffId = session.data?.user_id;
  const unauthorized = isUnauthorized(session.error);

  useEffect(() => {
    if (unauthorized) {
      cache.clear();
      router.replace(`/login?next=${encodeURIComponent(pathname + window.location.search)}`);
    }
  }, [cache, pathname, router, unauthorized]);
  useEffect(() => {
    function expired() {
      cache.clear();
      router.replace(`/login?next=${encodeURIComponent(pathname + window.location.search)}`);
    }
    window.addEventListener('medx-session-expired', expired);
    return () => window.removeEventListener('medx-session-expired', expired);
  }, [cache, pathname, router]);
  useEffect(() => {
    if (typeof BroadcastChannel === 'undefined') return;
    const channel = new BroadcastChannel('medx-staff-session');
    channel.onmessage = () => { cache.clear(); window.location.reload(); };
    return () => channel.close();
  }, [cache]);
  useEffect(() => {
    if (!staffId) return;
    const stream = new EventSource('/api/medx/events?workflow=true');
    let timer: ReturnType<typeof setTimeout> | undefined;
    const refresh = () => {
      if (timer) clearTimeout(timer);
      timer = setTimeout(() => void cache.invalidateQueries({ predicate: query => query.queryKey[0] !== 'session' }), 160);
    };
    stream.onopen = () => { setConnection('live'); refresh(); };
    stream.onerror = () => {
      setConnection('reconnecting');
      void cache.invalidateQueries({ queryKey: ['session'] });
    };
    for (const name of streamEvents) stream.addEventListener(name, refresh);
    return () => { stream.close(); if (timer) clearTimeout(timer); };
  }, [cache, staffId]);

  async function logout() {
    try {
      await api.logout();
      cache.clear();
      notifySessionChange();
      router.replace('/login');
    } catch (reason) { setError(reason); }
  }

  if (session.isPending || unauthorized) return <Loading/>;
  if (!session.data) return <div className="guest center"><Failure error={session.error} retry={() => void session.refetch()}/></div>;
  const history = pathname === '/history' || (pathname.startsWith('/encounters/') && view === 'history');
  const queue = !history && (pathname === '/worklist' || pathname.startsWith('/encounters'));
  return <User.Provider value={session.data}>
    <div className="staff-app">
      <a className="skip-link" href="#main">{t('Skip to content', 'ข้ามไปยังเนื้อหา')}</a>
      <header className="staff-header">
        <div className="header-inner">
          <Link href="/worklist" className="staff-brand" aria-label="MedX AI"><Brand/></Link>
          <nav className="staff-nav" aria-label={t('Main navigation', 'เมนูหลัก')}>
            <Link className={queue ? 'selected' : ''} aria-current={queue ? 'page' : undefined} href="/worklist"><ClipboardList size={17} aria-hidden/>{t('Worklist', 'รายการงาน')}</Link>
            <Link className={history ? 'selected' : ''} aria-current={history ? 'page' : undefined} href="/history"><History size={17} aria-hidden/>{t('History', 'ประวัติ')}</Link>
          </nav>
          <div className="header-controls"><LanguageSwitch/><span className="staff-identity"><span className="staff-avatar"><UserRound size={16} aria-hidden/></span><span><strong>{session.data.display_name}</strong><small>{RoleLabel(session.data.role, t)}</small></span></span>
            <button className="btn btn-icon" type="button" onClick={logout} title={t('Sign out', 'ออกจากระบบ')} aria-label={t('Sign out', 'ออกจากระบบ')}><LogOut size={18} aria-hidden/></button>
          </div>
        </div>
        <div className="connection-strip" role="status"><Radio size={14} aria-hidden/><span>{connection === 'live' ? t('Live updates', 'อัปเดตสด') : connection === 'connecting' ? t('Connecting live updates…', 'กำลังเชื่อมต่อ…') : t('Live updates reconnecting. The page refreshes automatically.', 'กำลังเชื่อมต่อใหม่ ระบบจะรีเฟรชอัตโนมัติ')}</span></div>
      </header>
      <main id="main" className="content-shell" tabIndex={-1}>{error !== undefined && <p className="notice notice-error" role="alert">{errorMessage(error, t)}</p>}{children}</main>
    </div>
  </User.Provider>;
}
