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

export function staffOrigin(request: NextRequest) {
  const host = request.headers.get('host');
  // The TLS proxy replaces X-Forwarded-Proto and preserves the browser's Host.
  const protocol = request.headers.get('x-forwarded-proto') ?? request.nextUrl.protocol.slice(0, -1);
  if (!host || !/^(?:[a-z\d._-]+|\[[\da-f:.]+\])(?::\d{1,5})?$/iu.test(host) || !['http', 'https'].includes(protocol)) return null;
  try {
    return new URL(`${protocol}://${host}`).origin;
  } catch {
    return null;
  }
}

export function sameOrigin(request: NextRequest) {
  const expected = staffOrigin(request);
  const origin = request.headers.get('origin');
  return !!expected && request.headers.get('sec-fetch-site') !== 'cross-site' && (origin === null || origin === expected);
}

export function upstreamHeaders(request: NextRequest, initial: HeadersInit) {
  const headers = new Headers(initial);
  const requestId = request.headers.get('x-request-id');
  if (requestId) headers.set('x-request-id', requestId);
  return headers;
}

export function relay(response: Response) {
  const headers = new Headers({ 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff' });
  for (const name of ['content-type', 'content-disposition', 'etag', 'retry-after', 'x-request-id']) {
    const value = response.headers.get(name);
    if (value) headers.set(name, value);
  }
  // Fetch may decompress a response, in which case the source byte count no longer applies.
  const size = response.headers.get('content-length');
  if (size && headers.has('content-disposition') && !response.headers.has('content-encoding')) headers.set('Content-Length', size);
  if (headers.get('content-type')?.startsWith('text/event-stream')) {
    headers.set('Cache-Control', 'no-cache, no-transform');
    headers.set('X-Accel-Buffering', 'no');
  }
  return new Response(response.body, { status: response.status, headers });
}
