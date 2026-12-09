'use client';

import { useQueryClient } from '@tanstack/react-query';
import { useRouter } from 'next/navigation';
import { useState, type FormEvent } from 'react';
import { api, ApiError, errorMessage, notifySessionChange } from '@/lib/api';
import { Brand, LanguageSwitch } from '@/components/common';
import { useLocale } from '@/components/providers';

export default function Login() {
  const { t } = useLocale();
  const router = useRouter();
  const cache = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    setBusy(true); setError('');
    try {
      const user = await api.login({ username: String(form.get('username')).trim(), password: String(form.get('password')) });
      cache.clear(); cache.setQueryData(['session'], user);
      notifySessionChange();
      const next = new URL(window.location.href).searchParams.get('next');
      router.replace(next && /^\/(?:worklist|encounters|history)(?:\/|\?|$)/u.test(next) && !next.includes('\\') ? next : '/worklist');
    } catch (cause) {
      setError(cause instanceof ApiError && cause.status === 401
        ? t('The username or password is incorrect.', 'ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง')
        : errorMessage(cause, t));
    } finally { setBusy(false); }
  }

  return <main className="login-page"><div className="login-top"><Brand/><LanguageSwitch/></div>
    <form className="panel stack login-form" onSubmit={submit}>
      <header><h1>{t('Staff sign in', 'เข้าสู่ระบบบุคลากร')}</h1>
        <p className="muted">{t('AI Clinical Front Door for nurses, doctors and pharmacists. Demo with synthetic data only.', 'AI Clinical Front Door สำหรับพยาบาล แพทย์ และเภสัชกร เดโมนี้ใช้ข้อมูลสมมติเท่านั้น')}</p></header>
      <label className="field">{t('Username', 'ชื่อผู้ใช้')}<input name="username" autoComplete="username" required autoFocus/></label>
      <label className="field">{t('Password', 'รหัสผ่าน')}<input name="password" type="password" autoComplete="current-password" required/></label>
      {error && <p className="notice notice-error" role="alert">{error}</p>}
      <button className="btn btn-primary" type="submit" disabled={busy}>{busy ? t('Signing in…', 'กำลังเข้าสู่ระบบ…') : t('Sign in', 'เข้าสู่ระบบ')}</button>
    </form>
  </main>;
}
