import { defineConfig, devices } from '@playwright/test';

const desktop = process.env.MEDX_UI_TEST_BROWSER === 'webkit' ? 'Desktop Safari' : 'Desktop Chrome';

export default defineConfig({
  testDir: './tests',
  timeout: 100_000,
  expect: { timeout: 15_000 },
  workers: 1,
  use: {
    ...devices[desktop],
    baseURL: process.env.MEDX_UI_TEST_URL || 'http://127.0.0.1:3015',
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
});
