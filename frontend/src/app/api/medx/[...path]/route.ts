import type { NextRequest } from 'next/server';
import { backendUrl, problem, relay, sameOrigin, sessionCookie, upstreamHeaders, voiceEnabled } from '@/lib/backend';

export const dynamic = 'force-dynamic';
type Context = { params: Promise<{ path: string[] }> };

// Only staff routes used by this UI are proxied. Internal workers and account endpoints have separate boundaries.
const read = /^(?:work-items|queue|staff|checkpoints|events|medications\/catalogue|patients\/[\w.-]+(?:\/(?:encounters|timeline|confirmations|graphs|files\/[\w.-]+))?|encounters\/[\w.-]+\/workflow|graphs\/[\w.-]+(?:\/snapshot)?|voice\/sessions(?:\/[\w.-]+)?)$/u;
const write = /^(?:patients(?:\/[\w.-]+\/(?:encounters|items|files))?|encounters\/[\w.-]+\/(?:actions|voice\/sessions)|checkpoints\/[\w.:-]+\/decision|medications\/(?:screen|allergy-check))$/u;

async function proxy(request: NextRequest, context: Context) {
  const { path } = await context.params;
  const route = path.join('/');
  if (path.some(part => part === '.' || part === '..' || part.includes('/')) || !(request.method === 'GET' ? read : write).test(route)) {
    return problem(404, 'not_found', 'This route is unavailable.');
  }
  if (request.method !== 'GET' && !sameOrigin(request)) {
    return problem(403, 'invalid_origin', 'Submit from the staff application.');
  }
  const token = request.cookies.get(sessionCookie)?.value;
  if (!token) return problem(401, 'not_authenticated', 'Sign in to continue.');
  if (request.method === 'POST' && route.endsWith('/voice/sessions') && !voiceEnabled) {
    return problem(503, 'voice_unavailable', 'Voice intake is unavailable. Use manual intake.');
  }
  const url = backendUrl(`/${path.map(encodeURIComponent).join('/')}`);
  url.search = request.nextUrl.search;
  const headers = upstreamHeaders(request, { authorization: `Bearer ${token}` });
  for (const name of ['accept', 'content-type', 'if-none-match', 'last-event-id']) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  try {
    const options: RequestInit & { duplex?: 'half' } = {
      method: request.method, headers, cache: 'no-store', signal: request.signal,
    };
    if (request.method === 'POST' && request.body) {
      options.body = request.body;
      options.duplex = 'half';
    }
    return relay(await fetch(url, options));
  } catch {
    return problem(503, 'backend_unavailable', 'Unable to reach the MedX service.');
  }
}

export { proxy as GET, proxy as POST };
