import { expect, test } from '@playwright/test';
import { expectStaffLayout } from './shell';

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
  await page.getByLabel('Password').fill('wrong-synthetic-password');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.locator('form').getByRole('alert')).toHaveText('The username or password is incorrect.');
  await page.getByLabel('Password').fill(process.env.MEDX_TEST_STAFF_PASSWORD || 'synthetic-staff-test');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page).toHaveURL(/\/history\?patient=p-demo-001$/);
  await expect(page.getByRole('heading', { name: 'Visit history' })).toBeVisible();
  await expectStaffLayout(page);

  const other = await context.newPage();
  await other.goto('/worklist');
  await expect(other.getByRole('heading', { name: 'Nurse worklist' })).toBeVisible();
  await page.getByRole('button', { name: 'Sign out' }).click();
  await expect(other).toHaveURL(/\/login\?next=%2Fworklist$/);
  await expect(other.getByRole('heading', { name: 'Staff sign in' })).toBeVisible();
});

for (const { width, height } of [{ width: 1865, height: 881 }, { width: 390, height: 844 }]) {
  test(`keeps the Thai worklist under the persistent staff header at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    await page.addInitScript(() => {
      const checkVisibleFrame = () => {
        const main = document.querySelector('main#main');
        const header = document.querySelector('header.staff-header');
        if (main?.getBoundingClientRect().width && (!header ||
          header.getBoundingClientRect().bottom > main.getBoundingClientRect().top + 1)) {
          document.documentElement.dataset.invertedStaffLayout = 'true';
        }
        requestAnimationFrame(checkVisibleFrame);
      };
      requestAnimationFrame(checkVisibleFrame);
    });
    await page.goto('/login');
    await page.getByRole('button', { name: 'ไทย', exact: true }).click();
    await page.getByLabel('ชื่อผู้ใช้').fill('nurse-demo');
    await page.getByLabel('รหัสผ่าน').fill(process.env.MEDX_TEST_STAFF_PASSWORD || 'synthetic-staff-test');
    await page.getByRole('button', { name: 'เข้าสู่ระบบ', exact: true }).click();
    await expect(page.getByRole('heading', { name: 'รายการงานพยาบาล' })).toBeVisible();
    await expectStaffLayout(page);
    await expect(page.locator('html')).not.toHaveAttribute('data-inverted-staff-layout');
    const header = await page.getByRole('banner').elementHandle();
    await page.getByRole('link', { name: 'ประวัติ', exact: true }).click();
    await expect(page.getByRole('heading', { name: 'ประวัติการรับบริการ' })).toBeVisible();
    expect(await page.evaluate(old => old === document.querySelector('.staff-app > header'), header)).toBe(true);
    await expectStaffLayout(page);
    await page.goBack();
    await expect(page.getByRole('heading', { name: 'รายการงานพยาบาล' })).toBeVisible();
    await expect(page.locator('html')).not.toHaveAttribute('data-inverted-staff-layout');
    await page.reload();
    await expectStaffLayout(page);
    await page.getByRole('button', { name: 'เริ่มการรับบริการ', exact: true }).click();
    const sex = page.getByRole('combobox', { name: 'เพศ', exact: true });
    await expect(sex).toBeVisible();
    expect((await sex.boundingBox())?.height).toBeGreaterThanOrEqual(44);
    await sex.selectOption('female');
    await expect(sex).toHaveValue('female');
    await expect(page.locator('html')).not.toHaveAttribute('data-inverted-staff-layout');
  });
}
