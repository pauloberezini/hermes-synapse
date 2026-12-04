import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import type { APIRequestContext, Page } from '@playwright/test';

export const BASE = process.env.HS_BASE_URL ?? 'http://127.0.0.1:9119';
export const GATEWAY_URL =
  process.env.HS_GATEWAY_URL ?? 'http://127.0.0.1:8000/api/gateway/pre-tool';

function readStackEnv(key: string): string | undefined {
  const stackEnv = process.env.HS_STACK_ENV;
  if (!stackEnv) return undefined;
  const line = readFileSync(stackEnv, 'utf8')
    .split('\n')
    .find((l) => l.startsWith(`${key}=`));
  if (!line) return undefined;
  return line.slice(key.length + 1);
}

/** Resolve a stack value from the process env or HS_STACK_ENV. Never log the value. */
export function envValue(key: string): string {
  const fromProc = process.env[key];
  if (fromProc) return fromProc;
  const fromFile = readStackEnv(key);
  if (fromFile) return fromFile;
  throw new Error(
    `${key} is missing: set ${key} or HS_STACK_ENV pointing at the compose .env`,
  );
}

/** Emergency OTP file (ALLOW_LOCAL_AUTH_FALLBACK=1). */
export function readOtp(): string {
  // HS_DOCKER="docker" in CI (runner is in the docker group); "sudo docker" on a locked-down box.
  const [bin, ...pre] = (process.env.HS_DOCKER ?? 'docker').split(' ');
  const container = process.env.HS_BACKEND_CONTAINER ?? 'jarvis-backend';
  return execFileSync(bin, [...pre, 'exec', container, 'cat', '/app/backend/data/.current_otp'])
    .toString()
    .trim();
}

export async function apiLogin(request: APIRequestContext): Promise<string> {
  await request.post(`${BASE}/api/auth/request-code`);
  const res = await request.post(`${BASE}/api/auth/verify-code`, { data: { code: readOtp() } });
  return (await res.json()).token as string;
}

export async function uiLogin(page: Page): Promise<void> {
  await page.goto('/');
  await page.getByRole('button', { name: 'Request code in Telegram' }).click();
  await page.getByPlaceholder('0 0 0 0 0 0').waitFor();
  await page.getByPlaceholder('0 0 0 0 0 0').fill(readOtp());
  await page.getByRole('button', { name: /^Approvals/ }).waitFor();
}

export type HookResult = { decision: 'allow' | 'deny'; reason: string; requestId?: number };

export async function hook(
  request: APIRequestContext,
  tool: string,
  input: object,
  sessionId: string,
): Promise<HookResult> {
  const res = await request.post(GATEWAY_URL, {
    headers: { Authorization: `Bearer ${envValue('HERMES_GATEWAY_TOKEN')}` },
    data: { tool_name: tool, tool_input: input, session_id: sessionId },
  });
  const out = (await res.json()).hookSpecificOutput;
  const m = /request_id=(\d+)/.exec(out.permissionDecisionReason);
  return {
    decision: out.permissionDecision,
    reason: out.permissionDecisionReason,
    requestId: m ? Number(m[1]) : undefined,
  };
}
