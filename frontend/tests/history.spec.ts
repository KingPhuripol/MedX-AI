import { expect, test } from '@playwright/test';
import { randomUUID } from 'node:crypto';
import type { Schema } from '../src/lib/api';

test('history opens on recently finished cases and finds one by case code without a patient ID', async ({ page, request }) => {
  const login = await request.post('/api/session', { data: {
    username: 'nurse-demo', password: process.env.MEDX_TEST_STAFF_PASSWORD || 'synthetic-staff-test',
  } });
  expect(login.status()).toBe(200);
  const api = '/api/medx';
  const name = `Synthetic history ${randomUUID().slice(0, 8)}`;
  const created = await request.post(`${api}/patients`, { data: { display_name: name } });
  expect(created.status()).toBe(201);
  const patient = await created.json() as Schema<'Patient'>;
  const opened = await request.post(`${api}/patients/${patient.patient_id}/encounters`, { data: { command_id: randomUUID() } });
  expect(opened.status()).toBe(201);
  const visit = await opened.json() as Schema<'EncounterView'>;
  const workflow = await (await request.get(`${api}/encounters/${visit.encounter_id}/workflow`)).json() as Schema<'EncounterWorkflow'>;
  const refer = workflow.available_commands?.find(command => command.kind === 'refer_to_department');
  expect(refer).toBeDefined();
  const referred = await request.post(`${api}/encounters/${visit.encounter_id}/actions`, { data: {
    command_id: randomUUID(), kind: 'refer_to_department', work_item_id: refer!.work_item_id,
    expected_revision: refer!.expected_revision, department: 'internal_medicine',
  } });
  expect(referred.status(), await referred.text()).toBe(201);

  const finished = await request.get(`${api}/work-items?status=completed&limit=5`);
  expect(finished.status()).toBe(200);
  expect((await finished.json() as Schema<'WorkItemView'>[]).some(item => item.encounter_id === visit.encounter_id)).toBe(true);

  await page.context().addCookies((await request.storageState()).cookies);
  await page.goto('/history');
  await page.getByRole('button', { name: 'English', exact: true }).click();
  const code = visit.encounter_id.slice(2, 8).toUpperCase();
  const row = page.getByRole('row').filter({ hasText: name });
  await expect(row.getByTitle(visit.encounter_id)).toHaveText(code);
  await expect(row.getByText('Intake', { exact: true })).toBeVisible();
  await expect(row.getByText('Work remains open', { exact: true })).toBeVisible();

  const search = page.getByRole('searchbox', { name: 'Search by name, case code or patient ID' });
  await search.fill(code.toLowerCase());
  await expect(page.getByRole('row')).toHaveCount(2);
  await search.press('Enter');
  await expect(page).toHaveURL(new RegExp(`/history\\?patient=${patient.patient_id}$`, 'u'));
  await expect(page.getByRole('heading', { name, exact: true })).toBeVisible();
  await page.getByRole('link', { name: 'Back to recent cases' }).click();
  await expect(page).toHaveURL(/\/history$/u);
});
