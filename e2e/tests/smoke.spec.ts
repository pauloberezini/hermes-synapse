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
    const verifyPosts: string[] = [];
    page.on('request', (req) => {
      if (req.method() !== 'POST') return;
      const path = new URL(req.url()).pathname;
      if (path === '/api/auth/verify-code' || path.endsWith('/api/auth/verify-code')) {
        verifyPosts.push(req.url());
      }
    });

    await page.goto('/');
    await page.getByRole('button', { name: 'Request code in Telegram' }).click();
    await page.getByPlaceholder('0 0 0 0 0 0').waitFor();

    const verifyResponsePromise = page.waitForResponse((res) => {
      if (res.request().method() !== 'POST') return false;
      const path = new URL(res.url()).pathname;
      return path === '/api/auth/verify-code' || path.endsWith('/api/auth/verify-code');
    });

    await page.getByPlaceholder('0 0 0 0 0 0').fill('000000');
    const verifyResponse = await verifyResponsePromise;
    expect([401, 429]).toContain(verifyResponse.status());

    const error = page.getByText(/Invalid or expired access code|Too many/);
    await expect(error).toBeVisible();
    await expect(page.getByRole('button', { name: /^Approvals/ })).toHaveCount(0);

    // Quiet window: a retry loop would issue more POSTs and flash the error away.
    await new Promise((r) => setTimeout(r, 1500));
    expect(verifyPosts, `verify-code POSTs: ${verifyPosts.length}`).toHaveLength(1);
    await expect(error).toBeVisible();
    await expect(page.getByRole('button', { name: /^Approvals/ })).toHaveCount(0);
    await page.screenshot({ path: testInfo.outputPath('02-wrong-otp.png') });
  });

  test('API without session is rejected', async ({ request }) => {
    expect((await request.get('/api/governance/approvals')).status()).toBe(401);
    expect((await request.get('/api/status')).status()).toBe(200);
  });
});
