'use client';

import { useQuery, useQueryClient } from '@tanstack/react-query';
import { ClipboardList, History, LogOut, Radio } from 'lucide-react';
import Link from 'next/link';
import { usePathname, useRouter, useSearchParams } from 'next/navigation';
import { createContext, useContext, useEffect, useState, type ReactNode } from 'react';
import { api, errorMessage, notifySessionChange, type Schema } from '@/lib/api';
import { Brand, Failure, isUnauthorized, LanguageSwitch, Loading, RoleLabel } from './common';
import { useLocale } from './providers';

const User = createContext<Schema<'User'> | null>(null);
type Connection = 'connecting' | 'live' | 'reconnecting';
const Updates = createContext<{ connection: Connection; events: EventTarget } | null>(null);

export function useStaff() {
  const user = useContext(User);
  if (!user) throw new Error('Staff session is missing.');
  return user;
}

export function useStaffUpdates() {
  const updates = useContext(Updates);
  if (!updates) throw new Error('Staff updates provider is missing.');
  return updates;
}

const streamEvents = ['item_added', 'workflow_updated', 'checkpoint_waiting', 'checkpoint_decided', 'graph_compiled'];

function readEvent(event: MessageEvent<string>): Schema<'Event'> | undefined {
  try { return JSON.parse(event.data) || undefined; }
  catch { return undefined; }
}

export function StaffShell({ children }: { children: ReactNode }) {
  const router = useRouter();
  const pathname = usePathname();
  const view = useSearchParams().get('view');
  const cache = useQueryClient();
  const { t } = useLocale();
  const session = useQuery({ queryKey: ['session'], queryFn: () => api.currentUser(), staleTime: 20_000, refetchInterval: 30_000 });
  const [connection, setConnection] = useState<Connection>('connecting');
  const [events] = useState(() => new EventTarget());
  const [error, setError] = useState<unknown>();
  const staffId = session.data?.user_id;
  const unauthorized = isUnauthorized(session.error);
  const work = useQuery({
    queryKey: ['work-items', staffId],
    queryFn: () => api.get<Schema<'WorkItemView'>[]>('/work-items'),
    enabled: !!staffId && !unauthorized,
  });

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
    if (!staffId || unauthorized) return;
    const stream = new EventSource('/api/medx/events?workflow=true');
    let timer: ReturnType<typeof setTimeout> | undefined;
    let refreshAll = false;
    const graphs = new Set<string>();
    function scheduleRefresh() {
      if (timer !== undefined) return;
      timer = setTimeout(() => {
        timer = undefined;
        const refreshMutable = refreshAll;
        const changedGraphs = new Set(graphs);
        refreshAll = false;
        graphs.clear();
        void cache.invalidateQueries({ predicate: ({ queryKey: [scope, id, category, graphId] }) => {
          if (scope === 'session' || scope === 'snapshot' || (scope === 'pharmacy' && category === 'snapshot')) return false;
          if (refreshMutable) return true;
          const target = scope === 'graph' ? id : scope === 'pharmacy' ? graphId : undefined;
          return typeof target === 'string' && changedGraphs.has(target);
        } });
      }, 160);
    }
    const refresh = () => {
      refreshAll = true;
      scheduleRefresh();
    };
    stream.onopen = () => { setConnection('live'); refresh(); };
    stream.onerror = () => {
      setConnection('reconnecting');
      void cache.invalidateQueries({ queryKey: ['session'] });
    };
    for (const name of streamEvents) stream.addEventListener(name, refresh);
    stream.addEventListener('node_updated', (message: MessageEvent<string>) => {
      const id = readEvent(message)?.graph_id;
      if (typeof id !== 'string') return;
      graphs.add(id);
      scheduleRefresh();
    });
    stream.addEventListener('voice_session_updated', (message: MessageEvent<string>) => {
      const event = readEvent(message);
      if (typeof event?.session_id === 'string' && typeof event.patient_id === 'string') {
        events.dispatchEvent(new CustomEvent('voice_session_updated', { detail: event }));
      }
    });
    return () => { stream.close(); if (timer !== undefined) clearTimeout(timer); };
  }, [cache, events, staffId, unauthorized]);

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
  const user = session.data;
  const roleNames = {
    nurse: ['Screening', 'งานของพยาบาล', 'คิวคัดกรอง', 'ประวัติการคัดกรอง'],
    doctor: ['Consultation', 'งานของแพทย์', 'คิวผู้ป่วย', 'ประวัติการรักษา'],
    pharmacist: ['Pharmacy review', 'งานของเภสัชกร', 'คิวใบสั่งยา', 'ประวัติใบสั่งยา'],
    admin: ['Staff workspace', 'งานของบุคลากร', 'รายการงาน', 'ประวัติ'],
  }[user.role];
  const initials = user.display_name.split(/\s+/u).filter(Boolean).slice(0, 2).map(name => Array.from(name)[0]).join('');
  const queueSize = new Set(work.data?.map(task => task.encounter_id)).size;
  return <User.Provider value={session.data}><Updates.Provider value={{ connection, events }}>
    <div className="staff-app">
      <a className="skip-link" href="#main">{t('Skip to content', 'ข้ามไปยังเนื้อหา')}</a>
      <header className="staff-header">
        <div className="header-inner">
          <Link href="/worklist" className="staff-brand" aria-label="MedX"><Brand/></Link>
          <p className="staff-role-caption">{t(roleNames[0], roleNames[1])}</p>
          <nav className="staff-nav" aria-label={t('Main navigation', 'เมนูหลัก')}>
            <Link className={queue ? 'selected' : ''} aria-current={queue ? 'page' : undefined} href="/worklist"><ClipboardList size={18} aria-hidden/>{t('Worklist', roleNames[2])}{queueSize > 0 && <span className="staff-nav-count" aria-hidden>{queueSize}</span>}</Link>
            <Link className={history ? 'selected' : ''} aria-current={history ? 'page' : undefined} href="/history"><History size={18} aria-hidden/>{t('History', roleNames[3])}</Link>
          </nav>
          <div className="header-controls"><span className="staff-identity"><span className="staff-avatar" aria-hidden>{initials}</span><span><strong>{user.display_name}</strong><small>{RoleLabel(user.role, t)}</small></span></span>
            <button className="btn btn-icon" type="button" onClick={logout} title={t('Sign out', 'ออกจากระบบ')} aria-label={t('Sign out', 'ออกจากระบบ')}><LogOut size={18} aria-hidden/></button>
          </div>
          <div className={`connection-strip${connection === 'live' ? ' sr-only' : ''}`} role="status"><Radio size={14} aria-hidden/><span>{connection === 'live' ? t('Live updates', 'อัปเดตสด') : connection === 'connecting' ? t('Connecting live updates…', 'กำลังเชื่อมต่อ…') : t('Reconnecting live updates…', 'กำลังเชื่อมต่อใหม่…')}</span></div>
        </div>
      </header>
      <div className="staff-pane">
        <div className="pane-toolbar"><LanguageSwitch/></div>
        <main id="main" className="content-shell" tabIndex={-1}>{error !== undefined && <p className="notice notice-error" role="alert">{errorMessage(error, t)}</p>}{children}</main>
      </div>
    </div>
  </Updates.Provider></User.Provider>;
}
