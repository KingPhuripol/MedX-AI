import { expect, test, type Browser, type Page } from '@playwright/test';
import { randomUUID } from 'node:crypto';
import type { Schema, Timeline } from '../src/lib/api';

type Visit = { patientId: string; encounterId: string };
type StaffRole = 'nurse' | 'doctor' | 'pharmacist';

async function staff(browser: Browser, baseURL: string | undefined, role: StaffRole, width = 1440) {
  const page = await browser.newPage({ baseURL, viewport: { width, height: 900 } });
  await page.goto('/login');
  await page.getByRole('button', { name: 'English', exact: true }).click();
  await page.getByRole('textbox', { name: 'Username' }).fill(`${role}-demo`);
  await page.getByLabel('Password').fill(process.env.MEDX_TEST_STAFF_PASSWORD || 'synthetic-staff-test');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page).toHaveURL(/\/worklist$/);
  return page;
}

async function post<T>(page: Page, path: string, data: unknown): Promise<T> {
  const response = await page.request.post(`/api/medx${path}`, { data });
  expect(response.ok(), await response.text()).toBe(true);
  return response.json();
}

async function timeline(page: Page, visit: Visit): Promise<Timeline> {
  const response = await page.request.get(`/api/medx/patients/${visit.patientId}/timeline`);
  expect(response.ok()).toBe(true);
  return response.json();
}

async function startVisit(page: Page, previous?: Visit): Promise<Visit> {
  const patientId = previous?.patientId ?? (await post<Schema<'Patient'>>(page, '/patients', {
    display_name: `Synthetic medication evidence ${randomUUID().slice(0, 8)}`,
  })).patient_id;
  const visit = await post<Schema<'EncounterView'>>(page, `/patients/${patientId}/encounters`, {
    command_id: randomUUID(), expected_current_encounter_id: previous?.encounterId ?? null,
  });
  return { patientId, encounterId: visit.encounter_id };
}

function addItem(page: Page, visit: Visit, values: Record<string, unknown>) {
  return post<Schema<'ItemCreated'>>(page, `/patients/${visit.patientId}/items`, {
    item_id: `synthetic-${randomUUID()}`, patient_id: visit.patientId, encounter_id: visit.encounterId,
    available_at: new Date().toISOString(), source: { kind: 'staff_entry' }, data_policy: 'local_only', ...values,
  });
}

async function handoff(nurse: Page, visit: Visit) {
  await addItem(nurse, visit, { data_type: 'ClinicalText', kind: 'chief_complaint', language: 'en', text: 'Synthetic evidence editor fixture. Mild cough.' });
  const { graph_id } = await addItem(nurse, visit, { data_type: 'Vitals', heart_rate: 79, sbp: 114 });
  expect(graph_id).toBeTruthy();
  let checkpoint: Schema<'Checkpoint'> | undefined;
  await expect.poll(async () => {
    const response = await nurse.request.get(`/api/medx/checkpoints?status=waiting&patient_id=${visit.patientId}`);
    expect(response.ok()).toBe(true);
    const checkpoints: Schema<'Checkpoint'>[] = await response.json();
    checkpoint = checkpoints.find((review) => review.graph_id === graph_id && review.reviewer_role === 'nurse');
    return checkpoint?.checkpoint_id;
  }).toBeTruthy();
  await post(nurse, `/checkpoints/${encodeURIComponent(checkpoint!.checkpoint_id)}/decision`, {
    reviews: checkpoint!.outputs.map((output) => ({ output_id: output.output_id, decision: 'confirm' })),
  });
}

test('a new medication name clears the previous identity and a concurrent draft needs an explicit reload', async ({ browser, baseURL }) => {
  const nurse = await staff(browser, baseURL, 'nurse', 390);
  const other = await staff(browser, baseURL, 'nurse');
  try {
    const visit = await startVisit(nurse);
    const path = `/encounters/${visit.encounterId}`;
    await nurse.goto(path);
    const home = nurse.getByRole('region', { name: 'Home medications', exact: true });
    const name = home.getByRole('textbox', { name: 'Medication name' });
    await name.fill('Fixture Alpha');
    await home.getByRole('button', { name: 'Search TMT' }).click();
    await home.getByRole('button', { name: /Fixture Alpha/ }).click();
    await home.getByRole('spinbutton', { name: 'Dose', exact: true }).fill('12.5');
    await home.getByRole('textbox', { name: 'Dose unit' }).fill('mg');
    await home.getByRole('textbox', { name: 'Route' }).fill('oral');
    await home.getByRole('textbox', { name: 'Frequency' }).fill('daily');
    await home.getByRole('combobox', { name: 'Current use' }).selectOption('taking');
    await home.getByRole('checkbox', { name: 'A medication order is documented for this visit' }).check();
    await home.getByRole('button', { name: 'Save home medication review' }).click();
    await expect(home.getByText('Home medication review saved.')).toBeVisible();

    await other.goto(path);
    const concurrent = other.getByRole('region', { name: 'Home medications', exact: true });
    await concurrent.getByRole('button', { name: 'Edit home medication review' }).click();
    const concurrentDose = concurrent.getByRole('spinbutton', { name: 'Dose', exact: true });
    await expect(concurrentDose).toHaveValue('12.5');
    await concurrentDose.fill('25');
    const olderTimeline = await timeline(other, visit);
    await other.route('**/timeline', (route) => route.fulfill({ json: olderTimeline }));

    await home.getByRole('button', { name: 'Edit home medication review' }).click();
    await name.fill('Synthetic new medication');
    await expect(home.getByText(/^TMT /)).toHaveCount(0);
    await expect(home.getByRole('spinbutton', { name: 'Dose', exact: true })).toHaveValue('');
    await expect(home.getByRole('textbox', { name: 'Dose unit' })).toHaveValue('');
    await expect(home.getByRole('textbox', { name: 'Route' })).toHaveValue('');
    await expect(home.getByRole('textbox', { name: 'Frequency' })).toHaveValue('');
    await expect(home.getByRole('checkbox', { name: 'A medication order is documented for this visit' })).toHaveCount(0);
    await home.getByRole('button', { name: 'Save home medication review' }).click();
    await expect(home.getByText('Home medication review saved.')).toBeVisible();
    const rejectedWrite = other.waitForResponse((response) => response.request().method() === 'POST'
      && response.url().includes('/items?expected_latest_item_id='));
    await concurrent.getByRole('button', { name: 'Save home medication review' }).click();
    expect((await rejectedWrite).status()).toBe(409);
    await expect(concurrent.getByRole('button', { name: 'Load latest assessment' })).toBeVisible();
    await expect(concurrentDose).toHaveValue('25');
    await expect(concurrent.getByRole('button', { name: 'Save home medication review' })).toBeDisabled();
    await other.unroute('**/timeline');
    await concurrent.getByRole('button', { name: 'Load latest assessment' }).click();
    await expect(concurrent.getByRole('textbox', { name: 'Medication name' })).toHaveValue('Synthetic new medication');
    await expect(concurrentDose).toHaveValue('');
    const review = (await timeline(nurse, visit)).findLast((item) => item.data_type === 'HomeMedicationReview');
    expect(review?.entries).toMatchObject([{ current_use: 'unsure', expected_order: false, medication: {
      name: 'Synthetic new medication', code: null, dose_value: null, dose_unit: null, route: null, frequency: null,
    } }]);
    expect(await nurse.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  } finally { await Promise.all([nurse.close(), other.close()]); }
});

test('pharmacy editing keeps frozen screening evidence distinct and carries forward definitive allergies', async ({ browser, baseURL }) => {
  const nurse = await staff(browser, baseURL, 'nurse');
  const doctor = await staff(browser, baseURL, 'doctor');
  const pharmacy = await staff(browser, baseURL, 'pharmacist', 390);
  try {
    const previous = await startVisit(nurse);
    await addItem(nurse, previous, { data_type: 'AllergyHistory', status: 'present', allergens: ['Penicillin'] });
    await handoff(nurse, previous);
    await addItem(nurse, previous, { data_type: 'Vitals', heart_rate: 84, sbp: 114 });
    const visit = await startVisit(nurse, previous);
    await nurse.goto(`/encounters/${previous.encounterId}`);
    await nurse.getByRole('button', { name: 'Record new vital signs' }).click();
    await nurse.getByRole('spinbutton', { name: /Heart rate/ }).fill('85');
    await nurse.getByRole('button', { name: 'Save vital signs' }).click();
    await expect(nurse.getByText('Vital signs saved.', { exact: true })).toBeVisible();
    expect((await timeline(nurse, visit)).findLast((item) => item.data_type === 'Vitals')?.encounter_id).toBe(previous.encounterId);
    await addItem(nurse, visit, { data_type: 'AllergyHistory', status: 'unknown', allergens: [] });
    await handoff(nurse, visit);
    const path = `/encounters/${visit.encounterId}`;
    await nurse.goto(path);
    await expect(nurse.getByRole('region', { name: 'Medication allergies', exact: true }).getByText(/Penicillin/)).toBeVisible();
    await doctor.goto(path);
    await expect(doctor.getByLabel('Medication context').getByText(/Penicillin/)).toBeVisible();
    const order = await addItem(doctor, visit, {
      data_type: 'MedicationList', list_kind: 'new_order', entries: [{ name: 'Fixture Alpha' }],
    });
    expect(order.graph_id).toBeTruthy();
    await pharmacy.goto(path);
    const snapshot = pharmacy.getByRole('region', { name: 'Medication evidence in the screening snapshot' });
    await expect(snapshot.getByText(/Penicillin/).first()).toBeVisible();
    await expect(snapshot.getByText('Unknown', { exact: true }).first()).toBeVisible();
    await expect(pharmacy.getByRole('button', { name: 'Review screening results' })).toBeVisible();
    await doctor.getByText('Update live medication evidence', { exact: true }).click();
    const doctorEditor = doctor.getByRole('region', { name: 'Medication allergies', exact: true });
    await doctorEditor.getByRole('combobox', { name: 'Allergy assessment' }).selectOption('present');
    await doctorEditor.getByRole('textbox', { name: /Allergen names/ }).fill('Synthetic doctor draft');
    await pharmacy.getByText('Update live medication evidence', { exact: true }).click();
    const editor = pharmacy.getByRole('region', { name: 'Medication allergies', exact: true });
    await editor.getByRole('combobox', { name: 'Allergy assessment' }).selectOption('present');
    await editor.getByRole('textbox', { name: /Allergen names/ }).fill('Synthetic newly documented allergen');
    await editor.getByRole('button', { name: 'Save allergy history' }).click();
    await expect(editor.getByText('Allergy history saved.')).toBeVisible();
    await expect(doctorEditor.getByRole('button', { name: 'Load latest assessment' })).toBeVisible();
    await expect(doctorEditor.getByRole('textbox', { name: /Allergen names/ })).toHaveValue('Synthetic doctor draft');
    await expect(doctorEditor.getByRole('button', { name: 'Save allergy history' })).toBeDisabled();
    await expect(snapshot.getByText(/Synthetic newly documented allergen/).first()).toBeVisible();
    const original = await pharmacy.request.get(`/api/medx/graphs/${order.graph_id}/snapshot`);
    expect(original.ok()).toBe(true);
    const oldSnapshot: Schema<'Snapshot'> = await original.json();
    expect(oldSnapshot.items?.some((item) => item.data_type === 'AllergyHistory'
      && item.allergens?.includes('Synthetic newly documented allergen'))).toBe(false);
    expect(oldSnapshot.items?.some((item) => item.data_type === 'AllergyHistory'
      && item.allergens?.includes('Penicillin'))).toBe(true);
  } finally { await Promise.all([nurse.close(), doctor.close(), pharmacy.close()]); }
});

test('a newer lab blocks an open completion confirmation and takes its blank report time from the server', async ({ browser, baseURL }) => {
  const nurse = await staff(browser, baseURL, 'nurse');
  const doctor = await staff(browser, baseURL, 'doctor', 390);
  const other = await staff(browser, baseURL, 'doctor');
  try {
    const visit = await startVisit(nurse);
    await handoff(nurse, visit);
    const path = `/encounters/${visit.encounterId}`;
    await doctor.goto(path);
    await doctor.getByRole('button', { name: 'Complete without medication', exact: true }).click();
    const note = doctor.getByRole('textbox', { name: 'Closing note (optional)' });
    await note.fill('Synthetic draft to preserve.');
    const originalWorkflow = await doctor.request.get(`/api/medx/encounters/${visit.encounterId}/workflow`);
    expect(originalWorkflow.ok()).toBe(true);
    const staleWorkflow = await originalWorkflow.json();
    await doctor.route('**/workflow', (route) => route.fulfill({ json: staleWorkflow }));
    await other.goto(path);
    await other.getByRole('button', { name: 'Lab result', exact: true }).click();
    await other.getByRole('textbox', { name: 'Test name' }).fill('Synthetic race test');
    await other.getByRole('textbox', { name: 'Result value or text' }).fill('42');
    await other.getByRole('button', { name: 'Save lab results' }).click();
    await expect.poll(async () => {
      const lab = (await timeline(other, visit)).findLast((item) => item.data_type === 'LabSeries');
      return !!lab && lab.available_at === lab.results[0].reported_at && lab.available_at > '1971';
    }).toBe(true);
    const refusedClose = doctor.waitForResponse((response) => response.request().method() === 'POST' && response.url().endsWith('/actions'));
    await doctor.getByRole('button', { name: 'Confirm completion', exact: true }).click();
    expect((await refusedClose).status()).toBe(409);
    await doctor.unroute('**/workflow');
    await expect(doctor.getByRole('alert').filter({ hasText: 'The visit changed. Review the latest case, then reopen completion.' })).toBeVisible();
    await expect(doctor.getByRole('button', { name: 'Confirm completion', exact: true })).toBeDisabled();
    await expect(note).toHaveValue('Synthetic draft to preserve.');
  } finally { await Promise.all([nurse.close(), doctor.close(), other.close()]); }
});
