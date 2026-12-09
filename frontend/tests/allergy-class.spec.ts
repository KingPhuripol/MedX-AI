import { expect, test, type Browser, type Page } from '@playwright/test';
import { randomUUID } from 'node:crypto';
import type { Schema } from '../src/lib/api';

// Fictional catalogue in backend/tests/pharmacy_fixtures.py: "Fixture Amoxicillin" (TPU 103) has the ingredient
// amoxicillin, which the fixture FEST index places under WHO ATC J01CA04 (penicillins, J01C).
const TMT_RELEASE = 'TMTRF20000101';

type Visit = { patientId: string; encounterId: string };

async function staff(browser: Browser, baseURL: string | undefined, role: 'nurse' | 'doctor' | 'pharmacist') {
  const page = await browser.newPage({ baseURL, viewport: { width: 1440, height: 900 } });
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

function addItem(page: Page, visit: Visit, values: Record<string, unknown>) {
  return post<Schema<'ItemCreated'>>(page, `/patients/${visit.patientId}/items`, {
    item_id: `synthetic-${randomUUID()}`, patient_id: visit.patientId, encounter_id: visit.encounterId,
    available_at: new Date().toISOString(), source: { kind: 'staff_entry' }, data_policy: 'local_only', ...values,
  });
}

async function nurseHandoff(nurse: Page, visit: Visit) {
  await addItem(nurse, visit, { data_type: 'ClinicalText', kind: 'chief_complaint', language: 'en', text: 'Synthetic allergy class fixture. Sore throat.' });
  const { graph_id } = await addItem(nurse, visit, { data_type: 'Vitals', heart_rate: 82, sbp: 118 });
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

test('a penicillin allergy shows a possible conflict for amoxicillin from TMT and as free text', async ({ browser, baseURL }) => {
  const nurse = await staff(browser, baseURL, 'nurse');
  const doctor = await staff(browser, baseURL, 'doctor');
  const pharmacy = await staff(browser, baseURL, 'pharmacist');
  try {
    const patient = await post<Schema<'Patient'>>(nurse, '/patients', { display_name: `Synthetic allergy class ${randomUUID().slice(0, 8)}` });
    const encounter = await post<Schema<'EncounterView'>>(nurse, `/patients/${patient.patient_id}/encounters`, {
      command_id: randomUUID(), expected_current_encounter_id: null,
    });
    const visit = { patientId: patient.patient_id, encounterId: encounter.encounter_id };
    await addItem(nurse, visit, { data_type: 'AllergyHistory', status: 'present', allergens: ['Penicillin'] });
    await nurseHandoff(nurse, visit);
    const order = await addItem(doctor, visit, {
      data_type: 'MedicationList', list_kind: 'new_order', entries: [
        { name: 'Fixture Amoxicillin', code: '103', code_system: 'tmt', tmt_release: TMT_RELEASE, route: 'oral' },
        { name: 'Amoxicillin', dose_value: 500, dose_unit: 'mg', route: 'oral' },
      ],
    });
    expect(order.graph_id).toBeTruthy();

    await pharmacy.goto(`/encounters/${visit.encounterId}`);
    const assessment = pharmacy.getByRole('region', { name: 'System assessment' });
    await expect(assessment.getByText('2 possible allergy conflicts', { exact: true })).toBeVisible();
    await expect(assessment.getByText(/Allergy check incomplete/)).toHaveCount(0);
    const conflicts = assessment.locator('.rx-findings > li').filter({ hasText: 'Possible allergy conflict' });
    await expect(conflicts).toHaveCount(2);
    for (const name of ['Fixture Amoxicillin', 'Amoxicillin']) {
      const conflict = conflicts.filter({ has: pharmacy.locator('.rx-drugs').getByText(name, { exact: true }) });
      await expect(conflict).toHaveCount(1);
      await expect(conflict.getByText(/one of the penicillins \(WHO ATC J01CA04, group J01C\).*'Penicillin' names that class/i)).toBeVisible();
    }
    // A possible conflict is advice for the pharmacist; it does not block the review.
    await expect(pharmacy.getByRole('button', { name: 'Review screening results' })).toBeVisible();
  } finally { await Promise.all([nurse.close(), doctor.close(), pharmacy.close()]); }
});

test('the doctor sees a penicillin allergy conflict while prescribing and must acknowledge it to save', async ({ browser, baseURL }) => {
  const nurse = await staff(browser, baseURL, 'nurse');
  const doctor = await staff(browser, baseURL, 'doctor');
  try {
    const patient = await post<Schema<'Patient'>>(nurse, '/patients', { display_name: `Synthetic draft allergy ${randomUUID().slice(0, 8)}` });
    const encounter = await post<Schema<'EncounterView'>>(nurse, `/patients/${patient.patient_id}/encounters`, {
      command_id: randomUUID(), expected_current_encounter_id: null,
    });
    const visit = { patientId: patient.patient_id, encounterId: encounter.encounter_id };
    await addItem(nurse, visit, { data_type: 'AllergyHistory', status: 'present', allergens: ['Penicillin'] });
    await nurseHandoff(nurse, visit);

    await doctor.goto(`/encounters/${visit.encounterId}`);
    await doctor.getByRole('button', { name: 'Prescriptions', exact: true }).click();
    await doctor.getByRole('button', { name: 'New prescription', exact: true }).click();
    const medication = doctor.getByRole('region', { name: 'Medication 1', exact: true });
    await medication.getByRole('combobox', { name: 'Medication name' }).fill('Fixture Amoxicillin');
    await medication.getByRole('option', { name: /Fixture Amoxicillin/ }).click();
    const warning = doctor.getByRole('alert', { name: 'Possible allergy conflict' });
    await expect(warning.getByText(/one of the penicillins/)).toBeVisible();

    await doctor.getByRole('button', { name: 'Review draft', exact: true }).click();
    const save = doctor.getByRole('button', { name: 'Save prescription', exact: true });
    await expect(warning).toBeVisible();
    await expect(save).toBeDisabled();
    await doctor.getByRole('checkbox', { name: /reviewed the warnings/ }).check();
    await save.click();
    await expect(doctor.getByText('Prescription saved', { exact: true })).toBeVisible();
  } finally { await Promise.all([nurse.close(), doctor.close()]); }
});

test('the doctor sees an interaction with a medicine the patient takes and must acknowledge it to save', async ({ browser, baseURL }) => {
  const nurse = await staff(browser, baseURL, 'nurse');
  const doctor = await staff(browser, baseURL, 'doctor');
  try {
    const patient = await post<Schema<'Patient'>>(nurse, '/patients', { display_name: `Synthetic draft interaction ${randomUUID().slice(0, 8)}` });
    const encounter = await post<Schema<'EncounterView'>>(nurse, `/patients/${patient.patient_id}/encounters`, {
      command_id: randomUUID(), expected_current_encounter_id: null,
    });
    const visit = { patientId: patient.patient_id, encounterId: encounter.encounter_id };
    // Fixture Alpha + Fixture Beta have one interaction in FEST and a Major one in DDInter (backend/tests/pharmacy_fixtures.py).
    await addItem(nurse, visit, { data_type: 'HomeMedicationReview', entries: [{ current_use: 'taking', medication: {
      name: 'Fixture Beta', code: '102', code_system: 'tmt', tmt_release: TMT_RELEASE, route: 'oral' } }] });
    await nurseHandoff(nurse, visit);

    await doctor.goto(`/encounters/${visit.encounterId}`);
    await doctor.getByRole('button', { name: 'Prescriptions', exact: true }).click();
    await doctor.getByRole('button', { name: 'New prescription', exact: true }).click();
    const medication = doctor.getByRole('region', { name: 'Medication 1', exact: true });
    await medication.getByRole('combobox', { name: 'Medication name' }).fill('Fixture Alpha');
    await medication.getByRole('option', { name: /Fixture Alpha/ }).click();
    const warning = doctor.getByRole('alert', { name: 'Possible drug interaction' });
    await expect(warning.getByText(/DDInter Major/)).toBeVisible();
    await expect(warning.getByText(/\(taking\)/)).toBeVisible();

    await doctor.getByRole('button', { name: 'Review draft', exact: true }).click();
    const save = doctor.getByRole('button', { name: 'Save prescription', exact: true });
    await expect(save).toBeDisabled();
    await doctor.getByRole('checkbox', { name: /reviewed the warnings/ }).check();
    await save.click();
    await expect(doctor.getByText('Prescription saved', { exact: true })).toBeVisible();
  } finally { await Promise.all([nurse.close(), doctor.close()]); }
});
