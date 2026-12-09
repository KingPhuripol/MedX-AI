import { expect, test, type Page } from '@playwright/test';
import { randomUUID } from 'node:crypto';
import type { Timeline } from '../src/lib/api';

async function post(page: Page, path: string, data: unknown) {
  const response = await page.request.post(path, { data });
  expect(response.ok()).toBeTruthy();
  return response.json();
}

for (const width of [1440, 390]) {
  test(`saved nurse measurements and statements reopen without losing data at ${width}px`, async ({ page, context, baseURL }) => {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 1024 });
    await context.addCookies([{ name: 'medx-language', value: 'en', url: baseURL || 'http://127.0.0.1:3015' }]);
    await post(page, '/api/session', { username: 'nurse-demo', password: process.env.MEDX_TEST_STAFF_PASSWORD || 'synthetic-staff-test' });
    const name = `Synthetic nurse saved forms ${randomUUID().slice(0, 8)}`;
    const patient = await post(page, '/api/medx/patients', { display_name: name });
    const patientPath = `/api/medx/patients/${encodeURIComponent(patient.patient_id)}`;
    const encounter = await post(page, `${patientPath}/encounters`, { command_id: randomUUID(), expected_current_encounter_id: null });
    await page.goto(`/encounters/${encounter.encounter_id}`);
    await expect(page.getByRole('heading', { name, exact: true })).toBeVisible();

    const complaint = page.getByRole('region', { name: 'Chief complaint', exact: true });
    const statement = complaint.getByRole('textbox', { name: 'Patient’s own words' });
    const original = 'I have had a mild cough for two days.';
    await statement.fill(original);
    await complaint.getByRole('button', { name: 'Save chief complaint' }).click();
    await expect(complaint.getByText(original, { exact: true })).toBeVisible();
    await expect(complaint.getByRole('status')).toHaveText('Chief complaint saved.');
    await expect(statement).toHaveCount(0);
    const editComplaint = complaint.getByRole('button', { name: 'Edit chief complaint' });
    await editComplaint.click();
    await expect(complaint.getByRole('status')).toHaveCount(0);
    await expect(statement).toHaveValue(original);
    await expect(statement).toBeFocused();
    await statement.fill('This edit should be discarded.');
    await complaint.getByRole('button', { name: 'Cancel', exact: true }).click();
    await expect(editComplaint).toBeFocused();
    await expect(complaint.getByText(original, { exact: true })).toBeVisible();

    const vitals = page.getByRole('region', { name: 'Vital signs', exact: true });
    const oxygen = vitals.getByRole('spinbutton', { name: /Oxygen saturation/ });
    const sbp = vitals.getByRole('spinbutton', { name: /Systolic BP/ });
    const dbp = vitals.getByRole('spinbutton', { name: /Diastolic BP/ });
    const editVitals = vitals.getByRole('button', { name: 'Record new vital signs' });
    const saveVitals = vitals.getByRole('button', { name: 'Save vital signs' });
    const cards = vitals.locator('dl > div');
    const oxygenCard = cards.filter({ hasText: 'Oxygen saturation' });
    const air = vitals.getByRole('combobox', { name: 'Air or oxygen' });
    const acvpu = vitals.getByRole('combobox', { name: /Consciousness/ });
    await oxygen.fill('87');
    await sbp.fill('117');
    await dbp.fill('76');
    await air.selectOption({ label: 'On supplemental oxygen' });
    await acvpu.selectOption({ label: 'New confusion' });
    await saveVitals.click();
    await expect(editVitals).toBeVisible();
    await expect(oxygen).toHaveCount(0);
    await expect(oxygenCard).toHaveAttribute('data-severity', 'critical');
    await expect(cards.filter({ hasText: 'Diastolic BP' })).not.toHaveAttribute('data-severity', /./);
    await expect(cards.filter({ hasText: 'Temperature' })).toContainText('Not recorded');
    await expect(cards.filter({ hasText: 'Air or oxygen' })).toContainText('On oxygen');
    await expect(cards.filter({ hasText: 'Air or oxygen' })).toHaveAttribute('data-severity', 'warning');
    await expect(cards.filter({ hasText: 'Consciousness' })).toHaveAttribute('data-severity', 'critical');
    await expect(vitals.getByRole('status')).toHaveText('Vital signs saved.');
    // SpO2 87 (3) + oxygen (2) + new confusion (3); SBP 117 (0); three parameters missing, so a lower bound.
    await expect(vitals.getByText('≥ 8', { exact: true })).toBeVisible();
    await expect(vitals.getByText('3 of 7 not recorded, so this is a lower bound')).toBeVisible();
    await expect(vitals.getByText('At least high risk', { exact: true })).toBeVisible();
    await editVitals.click();
    await expect(oxygen).toBeFocused();
    await expect(oxygen).toHaveValue('87');
    await expect(sbp).toHaveValue('117');
    await expect(dbp).toHaveValue('76');
    await expect(air).toHaveValue('oxygen');
    await expect(acvpu).toHaveValue('new_confusion');
    await oxygen.fill('92');
    await vitals.getByRole('button', { name: 'Cancel', exact: true }).click();
    await expect(editVitals).toBeFocused();
    await expect(oxygenCard).toContainText('87');

    await editVitals.click();
    await oxygen.fill('98');
    await saveVitals.click();
    await expect(oxygenCard).toContainText('98');
    await expect(oxygenCard).not.toHaveAttribute('data-severity', /./);

    const allergies = page.getByRole('region', { name: 'Medication allergies', exact: true });
    const allergen = allergies.getByRole('textbox', { name: /^Allergen name$/ });
    await allergies.getByRole('combobox', { name: 'Allergy assessment' }).selectOption('present');
    await allergen.fill('Synthetic fixture allergen');
    await allergies.getByRole('button', { name: 'Save allergy history' }).click();
    await expect(allergen).toHaveCount(0);
    await expect(allergies.getByRole('status')).toHaveText('Allergy history saved.');
    await expect(vitals.getByRole('status')).toHaveCount(0);
    await allergies.getByRole('button', { name: 'Edit allergy history' }).click();
    await expect(allergies.getByRole('status')).toHaveCount(0);
    await expect(allergen).toHaveValue('Synthetic fixture allergen');
    await allergen.fill('Do not save this');
    await allergies.getByRole('button', { name: 'Cancel', exact: true }).click();
    await expect(allergies.getByText(/Synthetic fixture allergen/)).toBeVisible();

    const home = page.getByRole('region', { name: 'Home medications', exact: true });
    const medication = home.getByRole('combobox', { name: 'Medication name' });
    await medication.fill('Synthetic fixture medication');
    await home.getByRole('spinbutton', { name: 'Dose', exact: true }).fill('2.5');
    await home.getByRole('textbox', { name: 'Dose unit' }).fill('mg');
    await home.getByRole('button', { name: 'Save home medication review' }).click();
    await expect(medication).toHaveCount(0);
    await home.getByRole('button', { name: 'Edit home medication review' }).click();
    await expect(medication).toHaveValue('Synthetic fixture medication');
    await medication.fill('Do not save this');
    await home.getByRole('button', { name: 'Cancel', exact: true }).click();
    await expect(home.getByText('Synthetic fixture medication', { exact: true })).toBeVisible();

    await page.reload();
    await expect(complaint.getByText(original, { exact: true })).toBeVisible();
    await expect(oxygenCard).toContainText('98');
    await expect(allergies.getByText(/Synthetic fixture allergen/)).toBeVisible();
    await expect(home.getByText('2.5 mg', { exact: true })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);

    const response = await page.request.get(`${patientPath}/timeline`);
    expect(response.ok()).toBeTruthy();
    const timeline: Timeline = await response.json();
    const saved = timeline.filter(item => item.data_type === 'Vitals');
    expect(saved.map(item => item.spo2)).toEqual([87, 98]);
    expect(saved.map(item => [item.supplemental_oxygen, item.consciousness])).toEqual([[true, 'new_confusion'], [true, 'new_confusion']]);
    expect(timeline.filter(item => item.data_type === 'ClinicalText')).toHaveLength(1);
    expect(timeline.filter(item => item.data_type === 'AllergyHistory')).toHaveLength(1);
    expect(timeline.filter(item => item.data_type === 'HomeMedicationReview')).toHaveLength(1);
  });
}
