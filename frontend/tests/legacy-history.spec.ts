import { expect, test, type APIResponse } from '@playwright/test';
import { randomUUID } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import type { Schema } from '../src/lib/api';
import { expectStaffLayout } from './shell';

async function json<T>(pending: Promise<APIResponse>, status = 200): Promise<T> {
  const response = await pending;
  expect(response.status(), response.ok() ? undefined : await response.text()).toBe(status);
  return response.json();
}

test('historical history preserves signed evidence and frozen graphs with their original ownership', async ({ page, request }) => {
  const backend = new URL(process.env.MEDX_UI_TEST_BACKEND_URL || 'http://127.0.0.1:8015');
  expect(['127.0.0.1', 'localhost', '[::1]']).toContain(backend.hostname);
  const password = process.env.MEDX_TEST_STAFF_PASSWORD || 'synthetic-staff-test';
  const username = 'nurse-demo';
  const login = await json<Schema<'TokenResponse'>>(request.post(new URL('/auth/login', backend).href, { data: { username, password } }));
  const headers = { authorization: `Bearer ${login.access_token}` };
  const post = <T,>(path: string, data: object) => json<T>(request.post(new URL(path, backend).href, { data, headers }), 201);
  const get = <T,>(path: string) => json<T>(request.get(new URL(path, backend).href, { headers }));
  const suffix = randomUUID().slice(0, 8);
  const legacyId = `legacy-${suffix}`;
  const patient = await post<Schema<'Patient'>>('/patients', { display_name: `Synthetic archive ${suffix}`, sex: 'unknown' });
  const patientUrl = `/patients/${patient.patient_id}`;
  const itemsUrl = `${patientUrl}/items`;
  const item = { patient_id: patient.patient_id, available_at: new Date().toISOString(), source: { kind: 'staff_entry' }, data_policy: 'local_only' };
  const note = 'Synthetic historical evidence without an encounter ID.';
  const complaint = 'Synthetic legacy chief complaint. Mild cough since yesterday.';
  const later = 'Synthetic note recorded after the original assessment.';
  const comment = 'Synthetic signed decision on the original legacy encounter.';
  await post<Schema<'ItemCreated'>>(itemsUrl, { ...item, item_id: `i-unattached-${suffix}`, data_type: 'ClinicalText', kind: 'clinical_note', language: 'en', text: note });
  await post<Schema<'ItemCreated'>>(itemsUrl, { ...item, encounter_id: legacyId, item_id: `i-legacy-${suffix}`, data_type: 'ClinicalText', kind: 'chief_complaint', language: 'en', text: complaint });
  const compiled = await post<Schema<'ItemCreated'>>(itemsUrl, { ...item, encounter_id: legacyId, item_id: `i-vitals-${suffix}`, data_type: 'Vitals', heart_rate: 74, sbp: 118, dbp: 78, spo2: 98 });
  const graphId = compiled.graph_id!;
  expect(graphId).toMatch(/^g-/u);
  let checkpoint: Schema<'Checkpoint'> | undefined;
  await expect.poll(async () => {
    const waiting = await get<Schema<'Checkpoint'>[]>(`/checkpoints?patient_id=${patient.patient_id}`);
    checkpoint = waiting.find(entry => entry.graph_id === graphId);
    return !!checkpoint;
  }).toBe(true);
  const decision = await post<Schema<'ConfirmedResult'>>(`/checkpoints/${checkpoint!.checkpoint_id}/decision`, {
    comment, reviews: checkpoint!.outputs.map(output => ({ output_id: output.output_id, decision: 'confirm' })),
  });
  await post<Schema<'ItemCreated'>>(itemsUrl, { ...item, encounter_id: legacyId, item_id: `i-later-${suffix}`, data_type: 'ClinicalText', kind: 'clinical_note', language: 'en', text: later });
  const experiment = await post<Schema<'GraphSummary'>>(`/graphs/${graphId}/regenerate`, { remove_node_ids: ['read_text'] });
  expect(experiment.experiment).toBe(true);
  const managed = await post<Schema<'EncounterView'>>(`${patientUrl}/encounters`, { command_id: randomUUID(), expected_current_encounter_id: null });
  const frozen = await get<Schema<'Snapshot'>>(`/graphs/${graphId}/snapshot`);

  await page.setViewportSize({ width: 390, height: 844 });
  const historyUrl = `/history?patient=${patient.patient_id}`;
  await page.goto(historyUrl);
  await page.getByRole('button', { name: 'English', exact: true }).click();
  await page.getByLabel('Username').fill(username);
  await page.getByLabel('Password').fill(password);
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`${historyUrl.replace('?', '\\?')}$`, 'u'));
  const filters = page.getByRole('group', { name: 'Filter visits' });
  await expect(filters.getByRole('button', { name: 'All 3' })).toBeVisible();
  await expect(filters.getByRole('button', { name: 'Open 1' })).toBeVisible();
  await expect(filters.getByRole('button', { name: 'Completed 0' })).toBeVisible();
  const archives = filters.getByRole('button', { name: 'Historical 2' });
  await archives.click();
  await expect(page.getByRole('link', { name: 'Open history' })).toHaveCount(0);
  await expect(page.getByRole('link', { name: 'Open archive' })).toHaveCount(2);
  await expectStaffLayout(page);

  await page.getByRole('row', { name: /No encounter ID/ }).getByRole('link', { name: 'Open archive' }).click();
  await expect(page.getByRole('region', { name: 'Archived evidence' }).getByText(note)).toBeVisible();
  await expect(page.getByText(complaint, { exact: true })).toHaveCount(0);
  await page.getByRole('link', { name: 'Back to visit history' }).click();
  const group = page.getByRole('row', { name: new RegExp(legacyId, 'u') });
  // The row's link covers the status column as well as the encounter label.
  await group.getByRole('cell', { name: 'Historical', exact: true }).click({ force: true });
  await expect(page.getByRole('region', { name: 'Archived evidence' }).getByText(later)).toBeVisible();
  const decisions = page.getByRole('region', { name: 'Archived staff decisions' });
  await expect(decisions.getByText(comment)).toBeVisible();
  await expect(decisions.getByText('Nurse · nurse-demo')).toBeVisible();
  await expect(page.getByRole('link', { name: `Open Case Graph ${experiment.graph_id}`, exact: true })).toHaveCount(0);
  await expect(page.getByRole('link', { name: 'Visit work', exact: true })).toHaveCount(0);

  await page.getByRole('link', { name: `Open Case Graph ${graphId}`, exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Archived Case Graph', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Evidence snapshot' }).click();
  await expect(page.getByRole('heading', { name: 'Evidence at assessment' })).toBeVisible();
  await expect(page.getByText(complaint, { exact: true })).toBeVisible();
  await expect(page.getByText(later, { exact: true })).toHaveCount(0);
  await expectStaffLayout(page);
  const [download] = await Promise.all([
    page.waitForEvent('download'), page.getByRole('button', { name: 'Export graph JSON' }).click(),
  ]);
  expect(download.suggestedFilename()).toBe(`${graphId}.json`);
  const exported = JSON.parse(await readFile((await download.path())!, 'utf8'));
  expect(exported.snapshot).toEqual(frozen);
  expect(exported.snapshot.items.some((entry: { item_id: string }) => entry.item_id === decision.item_id)).toBe(false);
  await page.reload();
  await expect(page.getByRole('heading', { name: 'Graph connections' })).toBeVisible();

  await page.getByRole('link', { name: 'Back to historical record' }).click();
  await expect(decisions.getByText(comment)).toBeVisible();
  await page.getByRole('link', { name: 'Back to visit history' }).click();
  await expect(page.getByRole('link', { name: 'Open history' })).toHaveAttribute('href', `/encounters/${managed.encounter_id}?view=history`);

  // Older managed records can have a retired date without active work or a recorded disposition.
  const workflowPath = `/encounters/${managed.encounter_id}/workflow`;
  const workflow = await get<Schema<'EncounterWorkflow'>>(workflowPath);
  const retired = { ...managed, retired_at: new Date().toISOString() };
  await page.route(`**/api/medx${patientUrl}/encounters`, route => route.fulfill({ json: [retired] }));
  await page.route(`**/api/medx${workflowPath}`, route => route.fulfill({ json: { ...workflow, encounter: retired, work_items: [] } }));
  await page.goto(historyUrl);
  await filters.getByRole('button', { name: 'Historical 3' }).click();
  await expect(page.getByText('Previous intake', { exact: true })).toBeVisible();
  await expect(page.getByRole('link', { name: 'Open history' })).toHaveAttribute('href', `/encounters/${managed.encounter_id}?view=history`);
  await expect(filters.getByRole('button', { name: 'Open 0' })).toBeVisible();
  await expect(filters.getByRole('button', { name: 'Completed 0' })).toBeVisible();
  await page.unrouteAll();

  const fetchedGraphDetails: string[] = [];
  page.on('request', outgoing => {
    const path = new URL(outgoing.url()).pathname;
    if (path.startsWith('/api/medx/graphs/')) fetchedGraphDetails.push(path);
  });
  for (const url of [
    `${historyUrl}&archive=&graph=${graphId}`,
    `${historyUrl}&archive=${legacyId}&graph=${experiment.graph_id}`,
    `/history?patient=p-demo-001&archive=e-demo-001&graph=${graphId}`,
  ]) {
    await page.goto(url);
    await expect(page.getByRole('main').getByRole('alert')).toContainText('This archived record is unavailable');
    await expect(page.getByRole('button', { name: 'Export graph JSON' })).toHaveCount(0);
  }
  await page.goto(`/encounters/${legacyId}/graph/${graphId}`);
  await expect(page.getByRole('main').getByRole('alert')).toContainText('This record is unavailable');
  await expect(page.getByRole('button', { name: 'Export graph JSON' })).toBeDisabled();
  expect(fetchedGraphDetails).toEqual([]);
});
