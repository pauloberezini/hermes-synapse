import { test, expect } from '@playwright/test';
import { hook, uiLogin } from './helpers';

const run = Date.now().toString(36);
const SID = `pw-${run}`;

test.describe.configure({ mode: 'serial' });

test.describe('gateway approval flow (hybrid API + UI)', () => {
  test('approve in UI: bound to exact call, single use, replay becomes new PENDING', async ({
    page,
    request,
  }, testInfo) => {
    const input = { command: `echo approve-${run}` };
    const first = await hook(request, 'Bash', input, SID);
    expect(first.decision).toBe('deny');
    expect(first.requestId).toBeDefined();
    const id = first.requestId!;

    await uiLogin(page);
    await expect(page.getByTestId('approvals-count')).toBeVisible();
    await page.getByRole('button', { name: /^Approvals/ }).click();
    await expect(page.getByRole('heading', { name: 'GOVERNANCE APPROVALS' })).toBeVisible();
    await page.getByRole('button', { name: `Show evidence #${id}` }).click();
    await expect(page.getByText(`echo approve-${run}`).first()).toBeVisible();
    await page.screenshot({ path: testInfo.outputPath('03-approvals-evidence.png') });

    await page.getByPlaceholder('resolver note...').first().fill('pw approve');
    await page.getByRole('button', { name: 'Approve' }).first().click();
    await expect(page.getByRole('button', { name: `Show evidence #${id}` })).toHaveCount(0);

    expect((await hook(request, 'Bash', { command: `echo other-${run}` }, SID)).decision).toBe('deny');
    expect((await hook(request, 'Bash', input, `${SID}-other`)).decision).toBe('deny');

    const ok = await hook(request, 'Bash', input, SID);
    expect(ok.decision).toBe('allow');
    const replay = await hook(request, 'Bash', input, SID);
    expect(replay.decision).toBe('deny');
    expect(replay.requestId).not.toBe(id);
  });

  test('reject in UI: retry stays denied', async ({ page, request }, testInfo) => {
    const input = { command: `rm -rf /tmp/pw-${run}` };
    const first = await hook(request, 'Bash', input, `${SID}-rej`);
    expect(first.decision).toBe('deny');
    const id = first.requestId!;

    await uiLogin(page);
    await page.getByRole('button', { name: /^Approvals/ }).click();
    await page.getByRole('button', { name: `Show evidence #${id}` }).click();
    await page.getByRole('button', { name: 'Reject' }).first().click();
    await expect(page.getByRole('button', { name: `Show evidence #${id}` })).toHaveCount(0);
    await page.getByRole('button', { name: 'All' }).click();
    await expect(page.getByText('REJECTED').first()).toBeVisible();
    await page.screenshot({ path: testInfo.outputPath('04-rejected-all-tab.png') });

    const retry = await hook(request, 'Bash', input, `${SID}-rej`);
    expect(retry.decision).toBe('deny');
    expect(retry.reason).toMatch(/rejected/i);
  });

  test('pending badge reflects a new gateway request without reload', async ({ page, request }) => {
    await uiLogin(page);
    const before = await page.getByTestId('approvals-count').textContent().catch(() => '0');
    await hook(request, 'Write', { file_path: `/tmp/pw-${run}.txt`, content: 'x' }, `${SID}-badge`);
    await expect(page.getByTestId('approvals-count')).not.toHaveText(before ?? '0', { timeout: 15_000 });
  });
});
