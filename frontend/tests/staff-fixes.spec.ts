import { expect, test, type Browser, type Locator } from '@playwright/test';
import { randomUUID } from 'node:crypto';
import type { Schema } from '../src/lib/api';

const password = process.env.MEDX_TEST_STAFF_PASSWORD || 'synthetic-staff-test';

async function openStaff(browser: Browser, baseURL: string | undefined, role: 'nurse' | 'doctor' | 'pharmacist') {
  const context = await browser.newContext({ baseURL, viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  await context.addCookies([{ name: 'medx-language', value: 'en', url: baseURL || 'http://127.0.0.1:3030' }]);
  const login = await page.request.post('/api/session', { data: { username: `${role}-demo`, password } });
  expect(login.ok()).toBeTruthy();
  return { page, close: () => context.close() };
}

async function confirmOutputs(form: Locator) {
  const decisions = form.locator('select[name^="review-"]');
  await expect(decisions.first()).toBeVisible();
  const count = await decisions.count();
  for (let i = 0; i < count; i++) await decisions.nth(i).selectOption('confirm');
}

async function selectMedication(editor: Locator, fixture: string) {
  await editor.getByRole('textbox', { name: 'Medication name' }).fill(fixture);
  await editor.getByRole('button', { name: 'Search TMT', exact: true }).click();
  await editor.getByRole('button', { name: new RegExp(fixture) }).click();
}

test('staff fixes: superseded graph status, deduped NEWS2, vital flags, lab flag, prescription strength, and saved notices', async ({ browser, baseURL }) => {
  const nurse = await openStaff(browser, baseURL, 'nurse');
  const doctor = await openStaff(browser, baseURL, 'doctor');
  const pharmacist = await openStaff(browser, baseURL, 'pharmacist');
  try {
    const name = `Synthetic staff fixes ${randomUUID().slice(0, 8)}`;
    const created = await nurse.page.request.post('/api/medx/patients', { data: { display_name: name } });
    expect(created.ok()).toBeTruthy();
    const patient = await created.json() as Schema<'Patient'>;
    const opened = await nurse.page.request.post(`/api/medx/patients/${encodeURIComponent(patient.patient_id)}/encounters`, {
      data: { command_id: randomUUID(), expected_current_encounter_id: null },
    });
    expect(opened.ok()).toBeTruthy();
    const visit = await opened.json() as Schema<'EncounterView'>;
    const visitPath = `/encounters/${visit.encounter_id}`;

    // 1. Nurse enters chief complaint and abnormal vitals (RR 24, SpO2 93, SBP 95, HR 112, Temp 38.6 -> NEWS2 8).
    await nurse.page.goto(visitPath);
    const complaint = nurse.page.getByRole('region', { name: 'Chief complaint', exact: true });
    await complaint.getByRole('textbox', { name: 'Patient’s own words' }).fill('Synthetic fever and mild shortness of breath.');
    await complaint.getByRole('button', { name: 'Save chief complaint' }).click();
    await expect(complaint.getByRole('status')).toHaveText('Chief complaint saved.');

    const vitals = nurse.page.getByRole('region', { name: 'Vital signs', exact: true });
    await vitals.getByRole('spinbutton', { name: /Oxygen saturation/ }).fill('93');
    await vitals.getByRole('spinbutton', { name: /Systolic BP/ }).fill('95');
    await vitals.getByRole('spinbutton', { name: /Diastolic BP/ }).fill('62');
    await vitals.getByRole('spinbutton', { name: /Heart rate/ }).fill('112');
    await vitals.getByRole('spinbutton', { name: /Respiratory rate/ }).fill('24');
    await vitals.getByRole('spinbutton', { name: /Temperature/ }).fill('38.6');
    await vitals.getByRole('button', { name: 'Save vital signs' }).click();

    // Bug 6: saving vitals clears chief complaint's saved notice; vitals notice stays role="status".
    await expect(vitals.getByRole('status')).toHaveText('Vital signs saved.');
    await expect(complaint.getByRole('status')).toHaveCount(0);

    // Bug 3: all 5 NEWS2-scoring vitals (RR, SpO2, SBP, HR, Temp) are flagged consistently with NEWS2.
    const cards = vitals.locator('dl > div');
    for (const label of ['Oxygen saturation', 'Systolic BP', 'Heart rate', 'Respiratory rate', 'Temperature']) {
      await expect(cards.filter({ hasText: label })).toHaveAttribute('data-severity', 'warning');
    }
    await expect(cards.filter({ hasText: 'Diastolic BP' })).not.toHaveAttribute('data-severity', /./);

    // Wait for first T1 graph to reach waiting_confirmation, then trigger a second T1 graph to supersede it.
    let firstT1GraphId = '';
    await expect.poll(async () => {
      const response = await nurse.page.request.get(`/api/medx/encounters/${visit.encounter_id}/workflow`);
      const wf = await response.json() as Schema<'EncounterWorkflow'>;
      const t1Work = wf.work_items.find(item => item.kind === 't1_review' && item.status === 'open');
      firstT1GraphId = t1Work?.graph_id ?? '';
      return firstT1GraphId;
    }).toBeTruthy();

    await complaint.getByRole('button', { name: 'Edit chief complaint' }).click();
    await complaint.getByRole('textbox', { name: 'Patient’s own words' }).fill('Synthetic fever and shortness of breath since morning.');
    await complaint.getByRole('button', { name: 'Save chief complaint' }).click();
    await expect(complaint.getByRole('status')).toHaveText('Chief complaint saved.');
    await expect(vitals.getByRole('status')).toHaveCount(0);

    let secondT1GraphId = '';
    await expect.poll(async () => {
      const response = await nurse.page.request.get(`/api/medx/encounters/${visit.encounter_id}/workflow`);
      const wf = await response.json() as Schema<'EncounterWorkflow'>;
      const t1Work = wf.work_items.find(item => item.kind === 't1_review' && item.status === 'open');
      secondT1GraphId = t1Work?.graph_id ?? '';
      return secondT1GraphId && secondT1GraphId !== firstT1GraphId;
    }).toBe(true);

    // Bug 1: superseded graph reads as replaced, not "Awaiting confirmation".
    await nurse.page.goto(`${visitPath}/graph/${firstT1GraphId}`);
    await expect(nurse.page.getByText('This assessment was replaced by a newer assessment.')).toBeVisible();
    await expect(nurse.page.getByRole('link', { name: 'Open latest assessment' })).toHaveAttribute('href', `${visitPath}/graph/${secondT1GraphId}`);
    await expect(nurse.page.getByText('Awaiting confirmation')).toHaveCount(0);
    await expect(nurse.page.getByText('Replaced by a newer assessment').first()).toBeVisible();
    await nurse.page.getByRole('button', { name: 'Node runs' }).click();
    await expect(nurse.page.getByText('Awaiting confirmation')).toHaveCount(0);
    await expect(nurse.page.getByText('Replaced by a newer assessment').first()).toBeVisible();

    // Nurse completes T1 handoff.
    await nurse.page.goto(visitPath);
    const referral = nurse.page.getByRole('region', { name: 'Department referral' });
    await expect(referral.getByText('Department suggestion', { exact: true }).filter({ visible: true })).toBeVisible();
    await referral.getByText('Review intake results', { exact: true }).click();
    await confirmOutputs(referral);
    await referral.getByRole('button', { name: 'Record intake decision' }).click();
    await expect(referral.getByText('Handoff recorded', { exact: true })).toBeVisible();

    // 2. Doctor opens case, records WBC 15.2 High, and checks NEWS2 deduplication and lab flag.
    await doctor.page.goto(visitPath);
    await doctor.page.getByRole('button', { name: 'Lab result', exact: true }).click();
    await doctor.page.getByRole('textbox', { name: 'Test name' }).fill('WBC');
    await doctor.page.getByRole('textbox', { name: 'Result value or text' }).fill('15.2');
    await doctor.page.getByRole('textbox', { name: 'Unit', exact: true }).fill('10^9/L');
    await doctor.page.getByRole('combobox', { name: 'Lab flag' }).selectOption('high');
    await doctor.page.getByRole('button', { name: 'Save lab results' }).click();
    await expect(doctor.page.getByText('Lab results saved.', { exact: false })).toBeVisible();

    // Bug 5: Recent clinical evidence shows WBC 15.2 with its High flag.
    const recentEvidence = doctor.page.getByRole('region', { name: 'Recent clinical evidence' });
    const wbcRow = recentEvidence.locator('li').filter({ hasText: 'WBC' });
    await expect(wbcRow).toContainText('15.2 10^9/L');
    await expect(wbcRow.getByText('High', { exact: true })).toBeVisible();

    // Wait for T2 care review checkpoint to be ready.
    const care = doctor.page.getByRole('region', { name: 'Care review' });
    await expect(care.getByRole('button', { name: 'Record care review' })).toBeVisible();

    // Bug 2: NEWS2 critical alert appears once in top alert panel (deduped across T1 & T2), linked to T2 graph,
    // and full 7-parameter NEWS2 breakdown appears only once on the page (in Vital signs card).
    let t2GraphId = '';
    const wfResponse = await doctor.page.request.get(`/api/medx/encounters/${visit.encounter_id}/workflow`);
    const wf = await wfResponse.json() as Schema<'EncounterWorkflow'>;
    t2GraphId = wf.reviews?.find(review => review.stage === 't2')?.graph_id ?? '';
    expect(t2GraphId).toBeTruthy();

    const topAlerts = doctor.page.locator('.case-alerts');
    await expect(topAlerts.getByRole('heading', { name: 'Red flag found' })).toBeVisible();
    await expect(topAlerts.getByText(/NEWS2 at least 9|NEWS2 9/)).toHaveCount(1);
    await expect(topAlerts.getByRole('link', { name: /Assessment graph/ })).toHaveCount(1);
    await expect(topAlerts.getByRole('link', { name: /Assessment graph/ })).toHaveAttribute('href', `${visitPath}/graph/${t2GraphId}`);
    // Full 7-parameter NEWS2 breakdown (containing "Air or oxygen") appears only in the Vital signs card, not in top alerts or review form.
    await expect(topAlerts.getByText('Air or oxygen')).toHaveCount(0);
    await expect(care.getByText('Air or oxygen')).toHaveCount(0);
    await expect(doctor.page.getByRole('region', { name: 'Vital signs', exact: true }).getByText('Air or oxygen')).toBeVisible();

    // Confirm T2 care review and write prescription with dose == product strength (10 mg).
    await confirmOutputs(care);
    await care.getByRole('button', { name: 'Record care review' }).click();
    await expect(care.getByText('Care review recorded', { exact: false })).toBeVisible();

    await doctor.page.getByRole('button', { name: 'Prescriptions', exact: true }).click();
    await doctor.page.getByRole('button', { name: 'New prescription', exact: true }).click();
    const med1 = doctor.page.getByRole('region', { name: 'Medication 1', exact: true });
    await selectMedication(med1, 'Fixture Alpha');
    await med1.getByRole('spinbutton', { name: 'Dose', exact: true }).fill('10');
    await med1.getByRole('textbox', { name: 'Dose unit', exact: true }).fill('mg');
    await med1.getByRole('textbox', { name: 'Route', exact: true }).fill('oral');
    await med1.getByRole('textbox', { name: 'Frequency', exact: true }).fill('once daily');
    await doctor.page.getByRole('button', { name: 'Review draft' }).click();

    // Bug 4 (Doctor view): strength is not repeated when dose equals strength.
    await expect(doctor.page.getByText('10 mg tablet · oral · once daily', { exact: true })).toBeVisible();
    await doctor.page.getByRole('button', { name: 'Save prescription' }).click();
    await expect(doctor.page.getByText('Prescription saved', { exact: true })).toBeVisible();

    // 3. Pharmacist opens case: verify deduped NEWS2 and non-repeated prescription strength.
    await pharmacist.page.goto(visitPath);
    await expect(pharmacist.page.getByRole('button', { name: 'Review screening results' })).toBeVisible();
    // Bug 2 (Pharmacist view): critical alert shown in current report banner, not duplicated in top .case-alerts.
    await expect(pharmacist.page.getByText('Critical alerts in the current report', { exact: true })).toBeVisible();
    await expect(pharmacist.page.locator('.case-alerts').getByRole('heading', { name: 'Red flag found' })).toHaveCount(0);
    await expect(pharmacist.page.locator('.case-alerts').getByText(/NEWS2/)).toHaveCount(0);

    // Bug 4 (Pharmacist view): no repeated "10 mg / tablet · 10 mg".
    const rxSection = pharmacist.page.getByRole('region', { name: "Doctor's prescription" });
    await expect(rxSection.getByText('10 mg tablet · oral · once daily', { exact: true })).toBeVisible();

    // Return for revision and verify distinct Strength + Dose labeling when dose differs from strength.
    await pharmacist.page.getByRole('button', { name: /^Report a problem with .*Fixture Alpha/i }).click();
    await pharmacist.page.getByRole('textbox', { name: 'More details' }).fill('Synthetic test: reduce dose to 5 mg.');
    await pharmacist.page.getByRole('button', { name: 'Return to doctor for revision' }).click();
    await pharmacist.page.getByRole('button', { name: 'Send to the doctor' }).click();
    await expect(pharmacist.page.getByText('Waiting for the prescriber to revise the held batch.', { exact: false })).toBeVisible();

    await doctor.page.reload();
    await doctor.page.getByRole('button', { name: 'Revise prescription' }).click();
    await med1.getByRole('spinbutton', { name: 'Dose', exact: true }).fill('5');
    await doctor.page.getByRole('button', { name: 'Review draft' }).click();
    await expect(doctor.page.getByText('Strength 10 mg tablet · Dose 5 mg · oral · once daily', { exact: true })).toBeVisible();
    await doctor.page.getByRole('button', { name: 'Save replacement' }).click();
    await expect(doctor.page.getByText('Replacement batch saved', { exact: true })).toBeVisible();

    await pharmacist.page.reload();
    await expect(rxSection.getByText('Strength 10 mg tablet · Dose 5 mg · oral · once daily', { exact: true })).toBeVisible();
  } finally {
    await Promise.all([nurse.close(), doctor.close(), pharmacist.close()]);
  }
});
