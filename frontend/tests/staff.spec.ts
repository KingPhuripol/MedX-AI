import { expect, test, type Browser, type Locator, type Page } from '@playwright/test';
import { randomUUID } from 'node:crypto';
import type { Schema } from '../src/lib/api';
import { expectStaffLayout } from './shell';

const password = process.env.MEDX_TEST_STAFF_PASSWORD || 'synthetic-staff-test';

type Role = 'nurse' | 'doctor' | 'pharmacist';
type StaffSession = { page: Page; close: () => Promise<void> };

async function openStaff(browser: Browser, baseURL: string | undefined, role: Role, width = 1440): Promise<StaffSession> {
  const context = await browser.newContext({ baseURL, viewport: { width, height: 900 } });
  const page = await context.newPage();
  try {
    await page.goto('/login');
    await page.getByRole('button', { name: 'English', exact: true }).click();
    await expect(page.getByRole('heading', { name: 'Staff sign in' })).toBeVisible();
    await page.getByRole('textbox', { name: 'Username' }).fill(`${role}-demo`);
    await page.getByLabel('Password').fill(password);
    await page.getByRole('button', { name: 'Sign in', exact: true }).click();
    await expect(page.getByRole('heading', { name: `${role === 'pharmacist' ? 'Pharmacy' : role === 'doctor' ? 'Doctor' : 'Nurse'} worklist` })).toBeVisible();
    await expectStaffLayout(page);
    return { page, close: () => context.close() };
  } catch (error) {
    await context.close();
    throw error;
  }
}

async function confirmOutputs(form: Locator) {
  const decisions = form.locator('select[name^="review-"]');
  await expect(decisions.first()).toBeVisible();
  const count = await decisions.count();
  for (let i = 0; i < count; i++) await decisions.nth(i).selectOption('confirm');
}

async function openFromWorklist(page: Page, name: string) {
  await page.getByRole('navigation', { name: 'Main navigation' }).getByRole('link', { name: 'Worklist' }).click();
  await page.getByRole('searchbox', { name: 'Search worklist' }).fill(name);
  const row = page.locator('.queue-row').filter({ has: page.getByRole('heading', { name, exact: true }) });
  await expect(row).toHaveCount(1);
  const visitLink = row.getByRole('link');
  await expect(visitLink).toHaveCount(1);
  await expect(visitLink).toHaveAccessibleName(new RegExp(`^${name} [0-9A-F]{6}$`, 'u'));
  const target = await visitLink.getAttribute('href');
  await row.getByRole('heading', { name, exact: true }).click();
  await expect(page).toHaveURL(url => url.pathname === target);
  await expect(page.getByRole('heading', { name, level: 1, exact: true })).toBeVisible();
  await expectStaffLayout(page);
}

async function noHorizontalOverflow(page: Page) {
  const fits = await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1);
  expect(fits).toBe(true);
}

async function openNewVisit(page: Page, name: string) {
  await page.getByRole('button', { name: 'Start encounter' }).click();
  await page.getByRole('textbox', { name: 'Patient display name' }).fill(name);
  await expectStaffLayout(page);
  await page.getByRole('spinbutton', { name: 'Age (optional)' }).fill('42');
  await page.getByRole('button', { name: 'Open encounter' }).click();
  await expect(page).toHaveURL(url => /^\/encounters\/e-[^/]+$/.test(url.pathname));
  await expect(page.getByRole('heading', { name, level: 1, exact: true })).toBeVisible();
  await expectStaffLayout(page);
  return new URL(page.url()).pathname;
}

async function performIntake(page: Page, name: string, department?: Schema<'ReferralDepartment'>) {
  const visit = await openNewVisit(page, name);
  await page.getByRole('textbox', { name: 'Patient’s own words' }).fill('Synthetic intake fixture. Reports mild cough since yesterday.');
  await page.getByRole('button', { name: 'Save chief complaint' }).click();
  await expect(page.getByText('Chief complaint saved.', { exact: true })).toBeVisible();
  await page.getByRole('spinbutton', { name: /Systolic BP/ }).fill('119');
  await page.getByRole('spinbutton', { name: /Diastolic BP/ }).fill('77');
  await page.getByRole('spinbutton', { name: /Heart rate/ }).fill('73');
  await page.getByRole('spinbutton', { name: /Oxygen saturation/ }).fill('98');
  await page.getByRole('button', { name: 'Save vital signs' }).click();
  await expect(page.getByText('Vital signs saved.', { exact: true })).toBeVisible();
  const referral = page.getByRole('region', { name: 'Department referral' });
  await expect(referral.getByText('Department suggestion', { exact: true }).filter({ visible: true })).toBeVisible();
  await referral.getByText('Review intake results', { exact: true }).click();
  await expect(referral.getByRole('button', { name: 'Choose a department', exact: true })).toBeVisible();
  await confirmOutputs(referral);
  if (department) {
    await referral.getByRole('combobox', { name: 'Decision · Department suggestion' }).selectOption('edit');
    const choice = referral.getByRole('combobox', { name: 'Department', exact: true });
    await expect(referral.getByRole('textbox', { name: 'Department', exact: true })).toHaveCount(0);
    await expect(choice.locator('option')).toHaveText(['Choose a department', 'Cardiology', 'Internal medicine',
      'Emergency department', 'Neurology', 'Surgery', 'Ear, nose and throat']);
    await choice.selectOption(department);
  }
  await referral.getByRole('button', { name: 'Record intake decision' }).click();
  await expect(referral.getByText('Handoff recorded', { exact: true })).toBeVisible();
  await page.reload();
  await expect(referral.getByText('Handoff recorded', { exact: true })).toBeVisible();
  await expectStaffLayout(page);
  if (page.viewportSize()!.width < 600) await noHorizontalOverflow(page);
  return visit;
}

test('invalid fields open one popup that lists them and returns focus', async ({ browser, baseURL }) => {
  const nurse = await openStaff(browser, baseURL, 'nurse');
  try {
    const { page } = nurse;
    await openNewVisit(page, `Form check ${randomUUID().slice(0, 8)}`);
    await page.getByRole('spinbutton', { name: /Heart rate/ }).fill('999');
    await page.getByRole('button', { name: 'Save vital signs' }).click();
    const popup = page.getByRole('dialog', { name: 'Some fields need attention' });
    await expect(popup).toBeVisible();
    await expect(popup.getByRole('listitem')).toHaveText([/Heart rate.*Must be at most/]);
    await popup.getByRole('button', { name: 'Go back and fix' }).click();
    await expect(popup).toBeHidden();
    await expect(page.getByRole('spinbutton', { name: /Heart rate/ })).toBeFocused();
    await expect(page.getByText('Vital signs saved.', { exact: true })).toHaveCount(0);
  } finally {
    await nurse.close();
  }
});

test('a nurse can choose a department before AI review and the doctor can prescribe', async ({ browser, baseURL }) => {
  const name = `Synthetic manual referral ${randomUUID().slice(0, 8)}`;
  const reason = 'Synthetic test reason for the nurse-selected department.';
  const nurse = await openStaff(browser, baseURL, 'nurse', 390);
  const doctor = await openStaff(browser, baseURL, 'doctor');
  try {
    await openNewVisit(nurse.page, name);
    const referral = nurse.page.getByRole('region', { name: 'Department referral' });
    await expect(referral.getByText('Department suggestion', { exact: true })).toHaveCount(0);
    const choose = referral.getByRole('button', { name: 'Choose a department', exact: true });
    await choose.click();
    const dialog = nurse.page.getByRole('dialog', { name: 'Choose a department' });
    const department = dialog.getByRole('combobox', { name: 'Department', exact: true });
    const rationale = dialog.getByRole('textbox', { name: 'Reason for referral (optional)' });
    await expect(department).toBeFocused();
    await expect(dialog.getByRole('button', { name: 'Refer to department' })).toBeDisabled();
    await department.selectOption('cardiology');
    await rationale.fill('Synthetic choice that will be cancelled.');
    await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
    await expect(dialog).toBeHidden();
    await expect(choose).toBeFocused();
    await choose.click();
    await expect(department).toHaveValue('');
    await expect(rationale).toHaveValue('');
    await department.selectOption('surgery');
    await rationale.fill(reason);
    await noHorizontalOverflow(nurse.page);
    await dialog.getByRole('button', { name: 'Refer to department' }).click();
    await expect(dialog).toBeHidden();
    await expect(referral.getByText('Handoff recorded', { exact: true })).toBeVisible();
    await nurse.page.reload();
    await expect(referral.getByText('Selected by the nurse', { exact: true })).toBeVisible();
    await expect(referral.getByText('Department Surgery', { exact: true })).toBeVisible();
    await expect(referral.getByText(reason, { exact: true })).toBeVisible();
    await expect(referral.getByText('Department suggestion', { exact: true })).toHaveCount(0);

    await openFromWorklist(doctor.page, name);
    const summary = doctor.page.getByRole('region', { name: 'Patient summary' });
    await expect(summary.getByText('Surgery', { exact: true })).toBeVisible();
    await expect(summary.getByText('Department selected by the nurse', { exact: true })).toBeVisible();
    await expect(summary.getByText(reason, { exact: true })).toBeVisible();
    await doctor.page.getByRole('button', { name: 'Prescriptions', exact: true }).click();
    await doctor.page.getByRole('button', { name: 'New prescription', exact: true }).click();
    const medication = doctor.page.getByRole('region', { name: 'Medication 1', exact: true });
    await selectMedication(medication, 'Fixture Alpha');
    await doctor.page.getByRole('button', { name: 'Review draft', exact: true }).click();
    await doctor.page.getByRole('button', { name: 'Save prescription', exact: true }).click();
    await expect(doctor.page.getByText('Prescription saved', { exact: true })).toBeVisible();
  } finally {
    await Promise.all([nurse.close(), doctor.close()]);
  }
});

test('a nurse can send a patient to a doctor at once, before the intake is complete', async ({ browser, baseURL }) => {
  const name = `Synthetic urgent send ${randomUUID().slice(0, 8)}`;
  const reason = 'Urgent: sent to a doctor before the intake assessment was complete.';
  const nurse = await openStaff(browser, baseURL, 'nurse', 390);
  const doctor = await openStaff(browser, baseURL, 'doctor');
  try {
    await openNewVisit(nurse.page, name);
    const referral = nurse.page.getByRole('region', { name: 'Department referral' });
    const urgent = referral.getByRole('button', { name: 'Send to doctor now', exact: true });
    await noHorizontalOverflow(nurse.page);
    await urgent.click();
    const popup = nurse.page.getByRole('dialog', { name: 'Send to a doctor now?' });
    await expect(popup).toBeVisible();
    await popup.getByRole('button', { name: 'Cancel', exact: true }).click();
    await expect(popup).toBeHidden();
    await expect(referral.getByText('Handoff recorded', { exact: true })).toHaveCount(0);
    await urgent.click();
    await popup.getByRole('button', { name: 'Confirm and send', exact: true }).click();
    await expect(popup).toBeHidden();
    await expect(referral.getByText('Handoff recorded', { exact: true })).toBeVisible();
    await expect(referral.getByText('Department Emergency department', { exact: true })).toBeVisible();
    await expect(referral.getByText(reason, { exact: true })).toBeVisible();
    await expect(urgent).toHaveCount(0);

    await openFromWorklist(doctor.page, name);
    const summary = doctor.page.getByRole('region', { name: 'Patient summary' });
    await expect(summary.getByText('Emergency department', { exact: true })).toBeVisible();
    await expect(summary.getByText(reason, { exact: true })).toBeVisible();
  } finally {
    await Promise.all([nurse.close(), doctor.close()]);
  }
});

test('a stale manual referral preserves its draft and cannot replace a competing handoff', async ({ browser, baseURL }) => {
  const name = `Synthetic competing handoff ${randomUUID().slice(0, 8)}`;
  const nurse = await openStaff(browser, baseURL, 'nurse');
  try {
    const page = nurse.page;
    const visit = await openNewVisit(page, name);
    const path = `/api/medx${visit}`;
    const response = await page.request.get(`${path}/workflow`);
    expect(response.ok()).toBe(true);
    const oldWorkflow: Schema<'EncounterWorkflow'> = await response.json();
    const target = oldWorkflow.available_commands?.find((command) => command.kind === 'refer_to_department');
    expect(target).toBeDefined();
    await page.route(`**${path}/workflow`, (request) => request.fulfill({ json: oldWorkflow }));
    await page.getByRole('button', { name: 'Choose a department', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: 'Choose a department' });
    await dialog.getByRole('combobox', { name: 'Department', exact: true }).selectOption('surgery');
    const reason = dialog.getByRole('textbox', { name: 'Reason for referral (optional)' });
    await reason.fill('Synthetic unsaved reason.');
    const competing = await page.request.post(`${path}/actions`, { data: {
      command_id: randomUUID(), kind: 'refer_to_department', work_item_id: target!.work_item_id,
      expected_revision: target!.expected_revision, department: 'cardiology',
    } });
    expect(competing.ok(), await competing.text()).toBe(true);
    const submission = page.waitForResponse((result) => result.request().method() === 'POST' && result.url().endsWith(`${path}/actions`));
    await dialog.getByRole('button', { name: 'Refer to department', exact: true }).click();
    const stale = await submission;
    expect(stale.status()).toBe(409);
    expect(stale.request().postDataJSON()).toMatchObject({
      kind: 'refer_to_department', work_item_id: target!.work_item_id, expected_revision: target!.expected_revision,
    });
    await expect(dialog.getByRole('alert')).toContainText('The intake changed.');
    await expect(reason).toHaveValue('Synthetic unsaved reason.');
    await expect(dialog.getByRole('button', { name: 'Refer to department', exact: true })).toBeDisabled();
    await page.unroute(`**${path}/workflow`);
    await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
    await page.reload();
    await expect(page.getByRole('region', { name: 'Department referral' }).getByText('Department Cardiology', { exact: true })).toBeVisible();
  } finally { await nurse.close(); }
});

function caseNav(page: Page) {
  return page.getByRole('navigation', { name: 'Encounter navigation' });
}

for (const withLab of [false, true]) {
  test(`manual intake and ${withLab ? 'post-test' : 'pre-test'} no-medication closure persist`, async ({ browser, baseURL }) => {
    const name = `Synthetic ${withLab ? 'posttest' : 'pretest'} ${randomUUID().slice(0, 8)}`;
    const nurse = await openStaff(browser, baseURL, 'nurse', withLab ? 390 : 1440);
    const doctor = await openStaff(browser, baseURL, 'doctor');
    try {
      const visit = await performIntake(nurse.page, name, withLab ? undefined : 'emergency');
      await openFromWorklist(doctor.page, name);
      const page = doctor.page;
      await expect(page.getByText('Nurse handoff recorded', { exact: true })).toBeVisible();
      if (!withLab) await expect(page.getByRole('region', { name: 'Patient summary' }).getByText('Emergency department', { exact: true })).toBeVisible();
      if (withLab) {
        await page.getByRole('button', { name: 'Lab result', exact: true }).click();
        await page.getByRole('textbox', { name: 'Test name' }).fill('Synthetic haemoglobin');
        await page.getByRole('textbox', { name: 'Result value or text' }).fill('13.4');
        await page.getByRole('textbox', { name: 'Unit', exact: true }).fill('g/dL');
        await page.getByRole('button', { name: 'Save lab results' }).click();
        await expect(page.getByText('Lab results saved.', { exact: false })).toBeVisible();
        const care = page.getByRole('region', { name: 'Care review' });
        await expect(care.getByRole('button', { name: 'Record care review' })).toBeVisible();
        await confirmOutputs(care);
        await care.getByRole('button', { name: 'Record care review' }).click();
        await expect(care.getByText('Care review recorded', { exact: false })).toBeVisible();
        await expect(care.getByText(/^Based on · /u)).toBeVisible();
        await expect(care.getByText(/\bo-g-/u)).toHaveCount(0);
      } else {
        await expect(page.getByText('No tests have been recorded.', { exact: false })).toBeVisible();
      }
      await page.getByRole('button', { name: 'Complete without medication' }).click();
      await page.getByRole('textbox', { name: 'Closing note (optional)' }).fill('Synthetic completion receipt.');
      await page.getByRole('button', { name: 'Confirm completion' }).click();
      await expect(page.getByText('Visit completed without medication', { exact: true })).toBeVisible();
      await page.reload();
      await expect(page.getByText('Visit completed without medication', { exact: true })).toBeVisible();
      await caseNav(page).getByRole('link', { name: 'Visit history' }).click();
      await expect(page.getByRole('heading', { name: 'Completed without medication', exact: true })).toBeVisible();
      await expect(page.getByText('Synthetic completion receipt.', { exact: true })).toBeVisible();
      await page.getByRole('link', { name: 'All visits for this patient' }).click();
      await expect(page.getByRole('heading', { name, exact: true })).toBeVisible();
      await expect(page.getByRole('link', { name: 'Open history' })).toHaveAttribute('href', `${visit}?view=history`);
      await page.getByRole('link', { name: 'Open history' }).click();
      await expect(page.getByRole('heading', { name: 'Recorded actions' })).toBeVisible();
      await expectStaffLayout(page);
    } finally {
      await Promise.all([nurse.close(), doctor.close()]);
    }
  });
}

async function selectMedication(editor: Locator, fixture: string) {
  await editor.getByRole('combobox', { name: 'Medication name' }).fill(fixture);
  await editor.getByRole('option', { name: new RegExp(fixture) }).click();
}

test('prescription hold, original prescriber revision and current pharmacy review survive reload', async ({ browser, baseURL }) => {
  const name = `Synthetic pharmacy ${randomUUID().slice(0, 8)}`;
  const nurse = await openStaff(browser, baseURL, 'nurse');
  const doctor = await openStaff(browser, baseURL, 'doctor');
  const pharmacist = await openStaff(browser, baseURL, 'pharmacist', 390);
  try {
    const visit = await performIntake(nurse.page, name);
    await openFromWorklist(doctor.page, name);
    const diagnosis = doctor.page.getByRole('region', { name: 'Diagnosis', exact: true });
    await diagnosis.getByRole('button', { name: 'Record diagnosis' }).click();
    await diagnosis.getByRole('textbox', { name: 'Diagnosis', exact: true }).fill('Synthetic acute upper respiratory infection');
    await diagnosis.getByRole('textbox', { name: /ICD-10/ }).fill('j06.9');
    await diagnosis.getByRole('button', { name: 'Save diagnosis' }).click();
    await expect(diagnosis.getByText('J06.9', { exact: true })).toBeVisible();
    await doctor.page.getByRole('button', { name: 'Prescriptions', exact: true }).click();
    await doctor.page.getByRole('button', { name: 'New prescription', exact: true }).click();
    const medication = (index: number) => doctor.page.getByRole('region', { name: `Medication ${index}`, exact: true });
    await selectMedication(medication(1), 'Fixture Alpha');
    await medication(1).getByRole('spinbutton', { name: 'Dose', exact: true }).fill('10');
    await medication(1).getByRole('textbox', { name: 'Dose unit', exact: true }).fill('mg');
    await doctor.page.getByRole('button', { name: 'Add medication' }).click();
    await selectMedication(medication(2), 'Fixture Beta');
    await doctor.page.getByRole('button', { name: 'Screen selected products' }).click();
    await expect(doctor.page.getByRole('region', { name: 'Draft screening result' })).toBeVisible();
    await doctor.page.getByRole('button', { name: 'Review draft' }).click();
    await expect(doctor.page.getByRole('heading', { name: 'Confirm new prescription' })).toBeVisible();
    // Fixture Alpha + Fixture Beta interact, so saving needs the doctor's acknowledgement.
    await expect(doctor.page.getByRole('button', { name: 'Save prescription' })).toBeDisabled();
    await doctor.page.getByRole('checkbox', { name: /reviewed the warnings/ }).check();
    await doctor.page.getByRole('button', { name: 'Save prescription' }).click();
    await expect(doctor.page.getByText('Prescription saved', { exact: true })).toBeVisible();

    await openFromWorklist(pharmacist.page, name);
    const pharmacy = pharmacist.page;
    await expect(pharmacy.getByRole('button', { name: 'Review screening results' })).toBeVisible();
    await expect(pharmacy.getByRole('status').filter({ hasText: 'Pharmacist reviewing' })).toBeVisible();
    await expect(pharmacy.getByText('Synthetic acute upper respiratory infection', { exact: true })).toBeVisible();
    const assessment = pharmacy.getByRole('region', { name: 'System assessment' });
    await expect(assessment.getByText('Allergy history not documented', { exact: true })).toBeVisible();
    await expect(assessment.getByText('FEST · Take precautions', { exact: true }).first()).toBeVisible();
    await expect(pharmacy.getByText('The diagnosis changed after this prescription was written.')).toHaveCount(0);
    const steps = pharmacy.getByRole('list', { name: 'Prescription progress' });
    await expect(steps.getByText('Check the prescription', { exact: true })).toBeVisible();
    await expect(steps.getByText('Review screening and sign', { exact: true })).toBeVisible();
    await expect(steps.getByText('Call the patient and hand over', { exact: true })).toBeVisible();
    await expect(pharmacy.getByRole('heading', { name: "Doctor's prescription" })).toBeVisible();
    await expect(pharmacy.getByRole('heading', { name: 'From the intake' })).toBeVisible();
    await expect(pharmacy.getByText('Checked 0/2', { exact: true })).toBeVisible();
    const reviewButton = pharmacy.getByRole('button', { name: 'Review screening results' });
    await expect(reviewButton).toBeDisabled();
    const alphaChecked = pharmacy.getByRole('button', { name: /^Mark .*Fixture Alpha.* as checked$/i });
    await alphaChecked.click();
    await expect(alphaChecked).toHaveAttribute('aria-pressed', 'true');
    await expect(pharmacy.getByText('Checked 1/2', { exact: true })).toBeVisible();
    await expect(reviewButton).toBeDisabled();
    await pharmacy.getByRole('button', { name: /^Report a problem with .*Fixture Beta/i }).click();
    await pharmacy.getByRole('combobox', { name: 'Problem found' }).selectOption('dose');
    await pharmacy.getByRole('textbox', { name: 'More details' }).fill('Synthetic review request: recheck first line amount.');
    await expect(pharmacy.getByText('1 problem to send back to the doctor', { exact: true })).toBeVisible();
    await expect(reviewButton).toBeDisabled();
    await noHorizontalOverflow(pharmacy);
    await pharmacy.getByRole('button', { name: 'Return to doctor for revision' }).click();
    await pharmacy.getByRole('button', { name: 'Send to the doctor' }).click();
    await expect(pharmacy.getByText('Waiting for the prescriber to revise the held batch.', { exact: false })).toBeVisible();
    await expect(steps.getByText('Returned to the doctor for revision', { exact: true })).toBeVisible();
    await expect(pharmacy.getByRole('button', { name: 'Review screening results' })).toHaveCount(0);
    await pharmacy.reload();
    await expect(pharmacy.getByText('Synthetic review request: recheck first line amount.', { exact: false }).first()).toBeVisible();
    await expect(pharmacy.locator('.case-heading').getByText('Prescription returned to doctor', { exact: true })).toBeVisible();

    await openFromWorklist(doctor.page, name);
    await expect(doctor.page.getByRole('heading', { name: 'Prescription on hold' })).toBeVisible();
    await doctor.page.getByRole('button', { name: 'Revise prescription' }).click();
    await medication(1).getByRole('spinbutton', { name: 'Dose', exact: true }).fill('5');
    await doctor.page.getByRole('button', { name: 'Review draft' }).click();
    await expect(doctor.page.getByRole('heading', { name: 'Confirm replacement' })).toBeVisible();
    await doctor.page.getByRole('checkbox', { name: /reviewed the warnings/ }).check();
    await doctor.page.getByRole('button', { name: 'Save replacement' }).click();
    await expect(doctor.page.getByText('Replacement batch saved', { exact: true })).toBeVisible();

    await expect(pharmacy.getByRole('button', { name: 'Review screening results' })).toBeDisabled();
    for (const check of await pharmacy.getByRole('button', { name: /^Mark .* as checked$/i }).all()) await check.click();
    await expect(pharmacy.getByRole('button', { name: 'Review screening results' })).toBeEnabled();
    const compare = pharmacy.getByText('Compare prescription versions', { exact: true });
    await compare.click();
    await expect(pharmacy.getByText('Original revision request', { exact: true })).toBeVisible();
    await pharmacy.getByRole('button', { name: 'Review screening results' }).click();
    const review = pharmacy.getByRole('region', { name: 'Clinical review', exact: true });
    await confirmOutputs(review);
    await review.getByRole('button', { name: 'Record pharmacy review' }).click();
    await expect(pharmacy.getByRole('heading', { name: 'Pharmacy review recorded', exact: true })).toBeVisible();
    await pharmacy.reload();
    await expect(pharmacy.getByRole('heading', { name: 'Pharmacy review recorded', exact: true })).toBeVisible();
    await expect(steps.getByText('Ready to hand over', { exact: true })).toBeVisible();
    await pharmacy.getByText('Activity history', { exact: true }).click();
    await expect(pharmacy.getByText(/^Returned to the doctor · /)).toBeVisible();
    await noHorizontalOverflow(pharmacy);

    const dispense = pharmacy.getByRole('region', { name: 'Dispense and hand over' });
    await expect(dispense).toBeVisible();
    await expect(pharmacy.locator('.case-heading').getByText('Ready to dispense', { exact: true })).toBeVisible();
    const callButton = dispense.getByRole('button', { name: 'Call the patient' });
    await expect(callButton).toBeEnabled();
    await expect(dispense.getByRole('checkbox')).toHaveCount(6);
    for (const box of await dispense.getByRole('checkbox').all()) await box.check();
    await expect(dispense.getByText('Checked 6 of 6', { exact: true })).toBeVisible();
    await callButton.click();
    await expect(dispense.getByText(/^Call 1 · /)).toBeVisible();
    await expect(steps.getByText('Patient called · 1 call', { exact: true })).toBeVisible();
    await dispense.getByRole('button', { name: 'Call again (no answer)' }).click();
    await expect(dispense.getByText(/^Call 2 · /)).toBeVisible();
    await dispense.getByRole('radio', { name: 'A relative' }).check();
    const handOver = dispense.getByRole('button', { name: 'Hand over', exact: true });
    await expect(handOver).toBeDisabled();
    await dispense.getByRole('textbox', { name: "Relative's name" }).fill('Synthetic Relative');
    await expect(handOver).toBeEnabled();
    await handOver.click();
    await expect(dispense.getByText('Dispensed / completed', { exact: true })).toBeVisible();
    await expect(pharmacy.locator('.case-heading').getByText('Dispensed / completed', { exact: true })).toBeVisible();
    await expect(steps.getByText('Handed over', { exact: true })).toBeVisible();
    await pharmacy.reload();
    await expect(dispense.getByText('Relative · Synthetic Relative', { exact: true })).toBeVisible();
    await noHorizontalOverflow(pharmacy);

    await caseNav(pharmacy).getByRole('link', { name: 'Visit history' }).click();
    await expect(pharmacy.getByRole('heading', { name: 'Medicine handed over', exact: true })).toBeVisible();
    await expect(pharmacy.getByRole('heading', { name: 'Prescription revised', exact: true })).toBeVisible();
    await expect(pharmacy.getByRole('heading', { name: 'Pharmacy review recorded', exact: true })).toBeVisible();
    await caseNav(pharmacy).getByRole('link', { name: 'Clinical evidence' }).click();
    await pharmacy.getByRole('link', { name: 'Pharmacy review', exact: true }).click();
    await expect(pharmacy).toHaveURL(new RegExp(`${visit}/graph/`));
    await expect(pharmacy.getByRole('heading', { name: 'Case Graph', exact: true })).toBeVisible();
    await expectStaffLayout(pharmacy);
    await expect(pharmacy.getByRole('heading', { name: 'Graph connections' })).toBeVisible();
    await expect(pharmacy.getByRole('region', { name: 'Graph connections' }).getByText('pharmacist_check · MedicationIssues')).toBeVisible();
    await pharmacy.getByRole('button', { name: 'Node runs' }).click();
    await expect(pharmacy.getByRole('heading', { name: 'Recorded node runs' })).toBeVisible();
    await pharmacy.getByRole('button', { name: 'Evidence snapshot' }).click();
    await expect(pharmacy.getByRole('heading', { name: 'Evidence at assessment' })).toBeVisible();
    const [download] = await Promise.all([
      pharmacy.waitForEvent('download'), pharmacy.getByRole('button', { name: 'Export graph JSON' }).click(),
    ]);
    expect(download.suggestedFilename()).toMatch(/^g-[\w-]+\.json$/);
    await noHorizontalOverflow(pharmacy);
  } finally {
    await Promise.all([nurse.close(), doctor.close(), pharmacist.close()]);
  }
});
