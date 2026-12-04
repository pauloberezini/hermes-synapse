import { test, expect } from '@playwright/test';
import { uiLogin } from './helpers';

// Optional / nightly: needs a working LLM key behind LLM_API_BASE.
// Skipped unless HS_LLM=1 (the nightly workflow sets this when the secret is present).
test.skip(process.env.HS_LLM !== '1', 'set HS_LLM=1 to run LLM-dependent flows');

test('chat round-trip returns an assistant reply', async ({ page }, testInfo) => {
  await uiLogin(page);
  await page
    .getByPlaceholder('Enter command or request for SYNAPSE...')
    .fill('Join the two fragments PO and NG into one word and reply with only that word.');
  await page.getByRole('button', { name: /send/i }).click();
  await expect(page.getByText('PONG', { exact: true }).first()).toBeVisible({ timeout: 90_000 });
  await page.screenshot({ path: testInfo.outputPath('20-chat-llm.png') });
});
