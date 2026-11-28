import { type NextRequest, NextResponse } from 'next/server';
import { backendUrl, problem, relay, sameOrigin, sessionCookie, staffOrigin, upstreamHeaders } from '@/lib/backend';
import type { Schema } from '@/lib/api';

export const dynamic = 'force-dynamic';

export async function POST(request: NextRequest) {
  if (!sameOrigin(request)) return problem(403, 'invalid_origin', 'Submit from the staff application.');
  try {
    const response = await fetch(backendUrl('/auth/login'), {
      method: 'POST', headers: upstreamHeaders(request, { 'content-type': 'application/json' }), body: await request.text(), cache: 'no-store',
      signal: request.signal,
    });
    if (!response.ok) return relay(response);
    const session = await response.json() as Schema<'TokenResponse'>;
    const result = NextResponse.json(session.user, { headers: { 'Cache-Control': 'no-store' } });
    const requestId = response.headers.get('x-request-id');
    if (requestId) result.headers.set('x-request-id', requestId);
    result.cookies.set(sessionCookie, session.access_token, {
      httpOnly: true, secure: staffOrigin(request)?.startsWith('https://'), sameSite: 'strict',
      path: '/', expires: new Date(session.expires_at),
    });
    return result;
  } catch {
    return problem(503, 'backend_unavailable', 'Unable to reach the MedX service.');
  }
}

export async function GET(request: NextRequest) {
  const token = request.cookies.get(sessionCookie)?.value;
  if (!token) return problem(401, 'not_authenticated', 'Sign in to continue.');
  try {
    return relay(await fetch(backendUrl('/me'), {
      headers: upstreamHeaders(request, { authorization: `Bearer ${token}` }), cache: 'no-store', signal: request.signal,
    }));
  } catch {
    return problem(503, 'backend_unavailable', 'Unable to reach the MedX service.');
  }
}

export function DELETE(request: NextRequest) {
  if (!sameOrigin(request)) return problem(403, 'invalid_origin', 'Submit from the staff application.');
  const result = new NextResponse(null, { status: 204, headers: { 'Cache-Control': 'no-store' } });
  result.cookies.set(sessionCookie, '', {
    path: '/', maxAge: 0, httpOnly: true, secure: staffOrigin(request)?.startsWith('https://'), sameSite: 'strict',
  });
  return result;
}
