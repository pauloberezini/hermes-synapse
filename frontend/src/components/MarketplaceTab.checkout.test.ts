import { describe, expect, it, vi } from 'vitest';
import { requestCheckout } from './MarketplaceTab';

function nonceOf(url: string): string | null {
  return new URL(url, 'http://local.test').searchParams.get('request_nonce');
}

describe('marketplace checkout nonce', () => {
  it('reuses one nonce when the same checkout request is retried', async () => {
    const urls: string[] = [];
    const fetchImpl = vi.fn(async (url: string) => {
      urls.push(String(url));
      if (urls.length === 1) return new Response('unavailable', { status: 502 });
      return new Response(JSON.stringify({ checkout_url: 'https://pay.test/c' }), { status: 200 });
    });

    const res = await requestCheckout('skill_paid', 'https://app.example/back', fetchImpl as unknown as typeof fetch);
    expect(res.ok).toBe(true);
    expect(urls).toHaveLength(2);
    const nonce = nonceOf(urls[0]);
    expect(nonce).toBeTruthy();
    expect(nonceOf(urls[1])).toBe(nonce);
  });

  it('uses a new nonce for a new checkout', async () => {
    const urls: string[] = [];
    const fetchImpl = vi.fn(async (url: string) => {
      urls.push(String(url));
      return new Response(JSON.stringify({ checkout_url: 'https://pay.test/c' }), { status: 200 });
    });
    const impl = fetchImpl as unknown as typeof fetch;
    await requestCheckout('skill_paid', 'https://app.example/back', impl);
    await requestCheckout('skill_paid', 'https://app.example/back', impl);
    expect(nonceOf(urls[0])).toBeTruthy();
    expect(nonceOf(urls[0])).not.toBe(nonceOf(urls[1]));
  });

  it('still sends a nonce when randomUUID is unavailable', async () => {
    const urls: string[] = [];
    const fetchImpl = vi.fn(async (url: string) => {
      urls.push(String(url));
      return new Response(JSON.stringify({ checkout_url: 'https://pay.test/c' }), { status: 200 });
    });
    const spy = vi.spyOn(crypto, 'randomUUID').mockImplementation(() => {
      throw new Error('insecure context');
    });
    try {
      const res = await requestCheckout('skill_paid', 'https://app.example/back', fetchImpl as unknown as typeof fetch);
      expect(res.ok).toBe(true);
      expect(nonceOf(urls[0])).toMatch(/^[0-9a-f-]{8,}$/i);
    } finally {
      spy.mockRestore();
    }
  });
});
