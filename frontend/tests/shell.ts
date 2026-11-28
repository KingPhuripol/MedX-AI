import { expect, type Page } from '@playwright/test';

export async function expectStaffLayout(page: Page) {
  const shell = page.locator('.staff-app');
  await expect(shell).toHaveCount(1);
  await expect(shell.getByRole('banner')).toBeVisible();
  await expect(shell.getByRole('main').getByRole('heading', { level: 1 })).toBeVisible();
  await expect.poll(() => shell.evaluate(root => {
    const header = root.querySelector('header');
    const main = root.querySelector('main');
    const status = root.querySelector('.connection-strip');
    if (!header || !main || !status) return false;
    const headerRect = header.getBoundingClientRect();
    const mainRect = main.getBoundingClientRect();
    const statusRect = status.getBoundingClientRect();
    return header.parentElement === root && main.parentElement === root && header.contains(status)
      && !!(header.compareDocumentPosition(main) & Node.DOCUMENT_POSITION_FOLLOWING)
      && headerRect.bottom <= mainRect.top + 1 && statusRect.top >= headerRect.top
      && statusRect.bottom <= headerRect.bottom + 1
      && document.documentElement.scrollWidth <= window.innerWidth + 1;
  })).toBe(true);
}
