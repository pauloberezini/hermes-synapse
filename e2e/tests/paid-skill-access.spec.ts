import { createHmac } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { test, expect } from '@playwright/test';
import { apiLogin, envValue } from './helpers';

const BASE = process.env.HS_BASE_URL ?? 'http://127.0.0.1:9119';

function dockerExec(script: string, env: Record<string, string> = {}): string {
  const [bin, ...pre] = (process.env.HS_DOCKER ?? 'docker').split(' ');
  const container = process.env.HS_BACKEND_CONTAINER ?? 'jarvis-backend';
  const envArgs = Object.entries(env).flatMap(([key, value]) => ['-e', `${key}=${value}`]);
  return execFileSync(
    bin,
    [...pre, 'exec', ...envArgs, container, 'python', '-c', script],
    { encoding: 'utf8' },
  );
}

function sessionSubject(token: string): string {
  const out = dockerExec(
    'from backend.auth import _fetch_session\n'
    + 'import os\n'
    + 'row = _fetch_session(os.environ["HS_TOKEN"])\n'
    + 'print("SUBJECT=" + (row["subject"] if row else ""))\n',
    { HS_TOKEN: token },
  );
  const line = out.split('\n').map((l) => l.trim()).find((l) => l.startsWith('SUBJECT='));
  const subject = line?.slice('SUBJECT='.length) ?? '';
  if (!subject) throw new Error('session subject missing');
  return subject;
}

function otherAdminToken(): string {
  const out = dockerExec(
    'from backend.auth import create_session, ensure_user\n'
    + 'ensure_user("buyer_other", role="admin")\n'
    + 'print("TOKEN=" + create_session(subject="buyer_other"))\n',
  );
  const line = out.split('\n').map((l) => l.trim()).find((l) => l.startsWith('TOKEN='));
  if (!line) throw new Error('second session was not created');
  return line.slice('TOKEN='.length);
}

function sign(payload: string, secret: string): string {
  const stamp = Math.floor(Date.now() / 1000);
  const mac = createHmac('sha256', secret).update(`${stamp}.${payload}`).digest('hex');
  return `t=${stamp},v1=${mac}`;
}

test('paid skill is available only to the buyer who paid', async ({ request }) => {
  const buyerToken = await apiLogin(request);
  const buyer = sessionSubject(buyerToken);
  const otherToken = otherAdminToken();
  const skill = `paid_e2e_${Date.now()}`;

  const registered = await request.post(`${BASE}/api/marketplace/register`, {
    headers: { Authorization: `Bearer ${buyerToken}` },
    data: {
      name: skill,
      display_name: skill,
      description: 'paid e2e skill',
      tools: ['paid_e2e_tool'],
      price_type: 'paid',
      price_usd: 1.19,
    },
  });
  expect(registered.status()).toBe(200);

  const event = {
    id: `evt_${skill}`,
    object: 'event',
    type: 'checkout.session.completed',
    created: 1_700_000_000,
    data: {
      object: {
        id: `cs_${skill}`,
        object: 'checkout.session',
        client_reference_id: `${buyer}::${skill}`,
        amount_total: 119,
      },
    },
  };
  const payload = JSON.stringify(event);
  const secret = envValue('STRIPE_WEBHOOK_SECRET');
  const delivered = await request.post(`${BASE}/api/marketplace/stripe/webhook`, {
    headers: {
      'content-type': 'application/json',
      'stripe-signature': sign(payload, secret),
    },
    data: payload,
  });
  expect(delivered.status()).toBe(200);

  const buyerVerify = await request.post(`${BASE}/api/marketplace/skills/${skill}/verify`, {
    headers: { Authorization: `Bearer ${buyerToken}` },
    data: {},
  });
  const otherVerify = await request.post(`${BASE}/api/marketplace/skills/${skill}/verify`, {
    headers: { Authorization: `Bearer ${otherToken}` },
    data: {},
  });
  expect(buyerVerify.status()).toBe(200);
  expect((await buyerVerify.json()).entitled).toBe(true);
  expect(otherVerify.status()).toBe(200);
  expect((await otherVerify.json()).entitled).toBe(false);
});
