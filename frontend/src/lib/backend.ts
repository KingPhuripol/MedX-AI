import 'server-only';
import { type NextRequest, NextResponse } from 'next/server';

const backend = process.env.MEDX_BACKEND_URL || 'http://127.0.0.1:8000';
export const sessionCookie = 'medx-staff-session';
export const voiceEnabled = process.env.MEDX_UI_LIVE_VOICE === '1';

export function backendUrl(path: string) {
  return new URL(path, backend);
}

export function problem(status: number, code: string, detail: string) {
  return NextResponse.json({ status, code, detail }, { status, headers: { 'Cache-Control': 'no-store' } });
}

export function sameOrigin(request: NextRequest) {
  const origin = request.headers.get('origin');
  if (request.headers.get('sec-fetch-site') === 'cross-site') return false;
  if (!origin) return true;
  try {
    const parsed = new URL(origin);
    // Next can normalize the request URL's host even when the browser used a loopback IP.
    return parsed.origin === origin && parsed.host === request.headers.get('host')
      && parsed.protocol === request.nextUrl.protocol;
  } catch {
    return false;
  }
}

export function relay(response: Response) {
  const headers = new Headers({ 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff' });
  for (const name of ['content-type', 'content-disposition', 'retry-after']) {
    const value = response.headers.get(name);
    if (value) headers.set(name, value);
  }
  if (headers.get('content-type')?.startsWith('text/event-stream')) {
    headers.set('Cache-Control', 'no-cache, no-transform');
    headers.set('X-Accel-Buffering', 'no');
  }
  return new Response(response.body, { status: response.status, headers });
}
