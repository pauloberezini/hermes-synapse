import { test, expect } from '@playwright/test';

test.describe('smoke', () => {
  test('login page loads without console errors', async ({ page }, testInfo) => {
    const errors: string[] = [];
    page.on('console', (m) => {
      if (m.type() === 'error') errors.push(m.text());
    });
    page.on('pageerror', (e) => errors.push(String(e)));
    await page.goto('/');
    await expect(page.getByRole('heading', { name: 'SYNAPSE' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Request code in Telegram' })).toBeVisible();
    await page.screenshot({ path: testInfo.outputPath('01-login.png') });
    expect(errors, errors.join('\n')).toEqual([]);
  });

  test('wrong OTP shows an error and stays logged out', async ({ page }, testInfo) => {
    await page.goto('/');
    await page.getByRole('button', { name: 'Request code in Telegram' }).click();
    await page.getByPlaceholder('0 0 0 0 0 0').fill('000000');
    await expect(page.getByText(/Invalid or expired access code|Too many/)).toBeVisible();
    await expect(page.getByRole('button', { name: /^Approvals/ })).toHaveCount(0);
    await page.screenshot({ path: testInfo.outputPath('02-wrong-otp.png') });
  });

  test('API without session is rejected', async ({ request }) => {
    expect((await request.get('/api/governance/approvals')).status()).toBe(401);
    expect((await request.get('/api/status')).status()).toBe(200);
  });
});
