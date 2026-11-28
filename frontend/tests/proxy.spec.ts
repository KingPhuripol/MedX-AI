import { expect, test } from '@playwright/test';
import { randomUUID } from 'node:crypto';

test('TLS proxy protects the session and relays staff file validators', async ({ request, baseURL }) => {
  const target = new URL(baseURL || 'http://127.0.0.1:3015');
  const requestId = randomUUID();
  const browser = { origin: `https://${target.host}`, 'x-forwarded-proto': 'https', 'x-request-id': requestId };
  const credentials = { username: 'nurse-demo', password: process.env.MEDX_TEST_STAFF_PASSWORD || 'synthetic-staff-test' };

  const foreign = await request.post('/api/session', {
    data: credentials, headers: { ...browser, origin: 'https://other.example', 'x-forwarded-host': 'other.example' },
  });
  expect(foreign.status()).toBe(403);
  if (target.protocol === 'http:') {
    const invalid = await request.post('/api/session', {
      data: credentials, headers: { ...browser, 'x-forwarded-proto': 'https, http' },
    });
    expect(invalid.status()).toBe(403);
  }

  const login = await request.post('/api/session', { data: credentials, headers: browser });
  expect(login.status()).toBe(200);
  const setCookie = login.headers()['set-cookie'];
  expect(setCookie).toMatch(/; Secure/i);
  expect(setCookie).toMatch(/; HttpOnly/i);
  expect(setCookie).toMatch(/; SameSite=Strict/i);
  expect(login.headers()['x-request-id']).toBe(requestId);
  expect(await login.json()).not.toHaveProperty('access_token');
  const auth = { ...browser, cookie: setCookie.split(';')[0] };

  const created = await request.post('/api/medx/patients', { data: { display_name: `TLS proxy fixture ${requestId}` }, headers: auth });
  expect(created.status()).toBe(201);
  const patientId = encodeURIComponent((await created.json()).patient_id);
  const file = Buffer.from(`Synthetic attachment ${requestId}`);
  const uploaded = await request.post(`/api/medx/patients/${patientId}/files`, {
    headers: auth, multipart: { file: { name: 'fixture.bin', mimeType: 'application/octet-stream', buffer: file } },
  });
  expect(uploaded.status()).toBe(201);
  const digest = (await uploaded.json()).sha256;
  const filePath = `/api/medx/patients/${patientId}/files/${digest}`;
  const downloaded = await request.get(filePath, { headers: auth });
  expect(downloaded.status()).toBe(200);
  expect(downloaded.headers()).toMatchObject({
    etag: `"${digest}"`, 'x-request-id': requestId, 'content-disposition': 'inline', 'cache-control': 'no-store',
  });
  expect(await downloaded.body()).toEqual(file);

  const unchanged = await request.get(filePath, { headers: { ...auth, 'if-none-match': `"${digest}"` } });
  expect(unchanged.status()).toBe(304);
  expect(unchanged.headers()['etag']).toBe(`"${digest}"`);
  expect(await unchanged.body()).toHaveLength(0);

  const foreignLogout = await request.delete('/api/session', { headers: { ...auth, 'sec-fetch-site': 'cross-site' } });
  expect(foreignLogout.status()).toBe(403);
  const logout = await request.delete('/api/session', { headers: auth });
  expect(logout.status()).toBe(204);
  expect(logout.headers()['set-cookie']).toMatch(/; Secure/i);
  expect(logout.headers()['set-cookie']).toMatch(/; Max-Age=0/i);
});
