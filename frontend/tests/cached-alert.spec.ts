import { expect, test } from '@playwright/test';
import { randomUUID } from 'node:crypto';
import type { Schema } from '../src/lib/api';

test('the worklist and case keep a critical alert reused by the current graph', async ({ page, request }) => {
  const login = await request.post('/api/session', { data: {
    username: 'nurse-demo', password: process.env.MEDX_TEST_STAFF_PASSWORD || 'synthetic-staff-test',
  } });
  expect(login.status()).toBe(200);
  const name = `Synthetic cached alert ${randomUUID().slice(0, 8)}`;
  const api = '/api/medx';
  const created = await request.post(`${api}/patients`, { data: { display_name: name } });
  expect(created.status()).toBe(201);
  const patient = await created.json() as Schema<'Patient'>;
  const path = `${api}/patients/${patient.patient_id}`;
  const opened = await request.post(`${path}/encounters`, { data: { command_id: randomUUID() } });
  expect(opened.status()).toBe(201);
  const visit = await opened.json() as Schema<'EncounterView'>;
  async function save(data: Record<string, unknown>) {
    const response = await request.post(`${path}/items`, { data: {
      ...data, patient_id: patient.patient_id, encounter_id: visit.encounter_id,
      item_id: `i-${randomUUID()}`, available_at: new Date().toISOString(),
      source: { kind: 'staff_entry' }, data_policy: 'local_only',
    } });
    expect(response.status()).toBe(201);
    return await response.json() as Schema<'ItemCreated'>;
  }
  const first = await save({ data_type: 'Vitals', spo2: 84 });
  await expect.poll(async () => {
    const result = await request.get(`${api}/graphs/${first.graph_id}`);
    return result.ok() && (await result.json() as Schema<'GraphDetail'>).node_runs.find(run => run.node_id === 'red_flag')?.status;
  }).toBe('done');
  const second = await save({ data_type: 'ClinicalText', kind: 'clinical_note', language: 'en',
    text: 'Fictional observation entered while the intake review waits.' });
  await expect.poll(async () => {
    const result = await request.get(`${api}/graphs/${second.graph_id}`);
    return result.ok() && (await result.json() as Schema<'GraphDetail'>).node_runs.find(run => run.node_id === 'red_flag')?.status;
  }).toBe('cached');

  const state = await request.storageState();
  await page.context().addCookies(state.cookies);
  await page.goto('/worklist');
  await page.getByRole('button', { name: 'English', exact: true }).click();
  const row = page.getByRole('article').filter({ has: page.getByRole('heading', { name, exact: true }) });
  await expect(row.getByText('Critical alert', { exact: true })).toBeVisible();
  const code = visit.encounter_id.slice(2, 8).toUpperCase();
  await expect(row.getByTitle(visit.encounter_id)).toHaveText(code);
  const link = row.getByRole('link', { name: `${name} ${code}`, exact: true });
  await link.focus();
  await expect(link).toBeFocused();
  await page.keyboard.press('Enter');
  const alerts = page.locator('.case-alerts');
  await expect(alerts.getByRole('heading', { name: 'Red flag found' })).toBeVisible();
  await expect(alerts.getByRole('link', { name: /Assessment graph/ })).toHaveAttribute('href',
    `/encounters/${visit.encounter_id}/graph/${second.graph_id}`);
});
