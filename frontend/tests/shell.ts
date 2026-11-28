import { expect, type Page } from '@playwright/test';

function checkStaffLayout({ watch }: { watch: boolean }) {
  function checkFrame() {
    const main = document.querySelector('main#main');
    if (!main?.getBoundingClientRect().width) return null;
    const shell = document.querySelector('.staff-app');
    const header = shell?.querySelector('header.staff-header');
    const pane = shell?.querySelector('.staff-pane');
    const toolbar = pane?.querySelector('.pane-toolbar');
    const status = header?.querySelector('.connection-strip');
    if (!shell || !header || !pane || !toolbar || !status) return false;
    if (header.parentElement !== shell || pane.parentElement !== shell || main.parentElement !== pane) return false;
    if (!(header.compareDocumentPosition(pane) & Node.DOCUMENT_POSITION_FOLLOWING)) return false;

    const rail = header.getBoundingClientRect();
    const workspace = pane.getBoundingClientRect();
    const content = main.getBoundingClientRect();
    const statusRect = status.getBoundingClientRect();
    const mobile = window.matchMedia('(max-width: 900px)').matches;
    const railPositioned = mobile
      ? rail.bottom <= workspace.top + 1 && Math.abs(rail.width - workspace.width) <= 1
      : Math.abs(rail.width - 260) <= 1 && Math.abs(rail.right - workspace.left) <= 1;
    const statusContained = status.classList.contains('sr-only')
      || (statusRect.top >= rail.top - 1 && statusRect.bottom <= rail.bottom + 1);

    return rail.width > 0 && rail.height > 0 && railPositioned && statusContained
      && toolbar.getBoundingClientRect().bottom <= content.top + 1
      && document.documentElement.scrollWidth <= window.innerWidth + 1;
  }

  if (!watch) return checkFrame();
  const observeFrame = () => {
    if (checkFrame() === false) document.documentElement.dataset.invertedStaffLayout = 'true';
    requestAnimationFrame(observeFrame);
  };
  requestAnimationFrame(observeFrame);
}

export async function watchStaffLayout(page: Page) {
  await page.addInitScript(checkStaffLayout, { watch: true });
}

export async function expectStaffLayout(page: Page) {
  const shell = page.locator('.staff-app');
  await expect(shell).toHaveCount(1);
  await expect(shell.getByRole('banner')).toBeVisible();
  await expect(shell.getByRole('main').getByRole('heading', { level: 1 })).toBeVisible();
  await expect.poll(() => page.evaluate(checkStaffLayout, { watch: false })).toBe(true);
}
