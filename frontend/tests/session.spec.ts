import { expect, test } from '@playwright/test';

test('language, guarded return path, and sign-out across tabs', async ({ page, context, request, baseURL }) => {
  await context.addCookies([{ name: 'medx-language', value: 'it', url: baseURL || 'http://127.0.0.1:3015' }]);
  await page.goto('/history?patient=p-demo-001');
  await expect(page).toHaveURL(/\/login\?next=/);
  const destination = new URL(page.url()).searchParams.get('next');
  expect(destination).toBe('/history?patient=p-demo-001');
  await expect(page.locator('html')).toHaveAttribute('lang', 'th');
  await page.getByRole('button', { name: 'English', exact: true }).click();
  await page.reload();
  await expect(page.locator('html')).toHaveAttribute('lang', 'en');

  const rejected = await request.post('/api/session', {
    headers: { origin: 'https://example.invalid', 'sec-fetch-site': 'cross-site' },
    data: { username: 'nurse-demo', password: 'synthetic-staff-test' },
  });
  expect(rejected.status()).toBe(403);

  await page.getByRole('textbox', { name: 'Username' }).fill('nurse-demo');
  await page.getByLabel('Password').fill(process.env.MEDX_TEST_STAFF_PASSWORD || 'synthetic-staff-test');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page).toHaveURL(/\/history\?patient=p-demo-001$/);
  await expect(page.getByRole('heading', { name: 'Visit history' })).toBeVisible();

  const other = await context.newPage();
  await other.goto('/worklist');
  await expect(other.getByRole('heading', { name: 'Nurse worklist' })).toBeVisible();
  await page.getByRole('button', { name: 'Sign out' }).click();
  await expect(other).toHaveURL(/\/login\?next=%2Fworklist$/);
  await expect(other.getByRole('heading', { name: 'Staff sign in' })).toBeVisible();
});
