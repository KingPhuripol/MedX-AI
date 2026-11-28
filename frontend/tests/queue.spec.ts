import { expect, test } from '@playwright/test';
import { randomUUID } from 'node:crypto';
import type { Schema } from '../src/lib/api';

test('queue rows show the case code, wait and next step, and a case links to the next one', async ({ page, request }) => {
  const login = await request.post('/api/session', { data: {
    username: 'nurse-demo', password: process.env.MEDX_TEST_STAFF_PASSWORD || 'synthetic-staff-test',
  } });
  expect(login.status()).toBe(200);
  const api = '/api/medx';
  const staff = await request.get(`${api}/staff`);
  expect(staff.status()).toBe(200);
  expect((await staff.json() as Schema<'User'>[]).find(user => user.user_id === 'nurse-demo')?.display_name).toBe('Demo Nurse');

  const visits: { name: string; visit: Schema<'EncounterView'> }[] = [];
  for (const label of ['first', 'second']) {
    const name = `Synthetic queue ${label} ${randomUUID().slice(0, 8)}`;
    const created = await request.post(`${api}/patients`, { data: { display_name: name } });
    expect(created.status()).toBe(201);
    const patient = await created.json() as Schema<'Patient'>;
    const opened = await request.post(`${api}/patients/${patient.patient_id}/encounters`, { data: { command_id: randomUUID() } });
    expect(opened.status()).toBe(201);
    visits.push({ name, visit: await opened.json() as Schema<'EncounterView'> });
  }

  await page.context().addCookies((await request.storageState()).cookies);
  await page.goto('/worklist');
  await page.getByRole('button', { name: 'English', exact: true }).click();
  const [first] = visits;
  const row = page.getByRole('article').filter({ has: page.getByRole('heading', { name: first.name, exact: true }) });
  await expect(row.getByTitle(first.visit.encounter_id)).toHaveText(first.visit.encounter_id.slice(2, 8).toUpperCase());
  await expect(row.getByText(/^Waiting \d+ min$/u)).toBeVisible();
  await expect(row.getByText('Start screening', { exact: true })).toBeVisible();

  await row.getByRole('link').click();
  const next = page.getByRole('link', { name: /^Next case · / });
  await expect(next).toBeVisible();
  await expect(next).toHaveAccessibleName(/^Next case · [0-9A-F]{6}$/u);
  await expect(next).not.toHaveAttribute('title');
  await expect(next).not.toHaveAttribute('href', `/encounters/${first.visit.encounter_id}`);
  await expect(next).toHaveAttribute('href', /^\/encounters\/e-/u);
});
