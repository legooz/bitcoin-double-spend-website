import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { GET } from '../api/bitcoin';

const TXID = 'a'.repeat(64);
const TRANSACTION = {
  txid: TXID,
  status: { confirmed: false },
  vin: [{ prevout: { value: 100000, scriptpubkey_address: 'bc1qsender' } }],
  vout: [{ value: 90000, scriptpubkey_address: 'bc1qrecipient' }],
};

const request = (path: string, init?: RequestInit) =>
  new Request(`https://www.bitcoindoublespend.com/api/bitcoin/${path}`, init);

const transactionResponse = () => new Response(JSON.stringify(TRANSACTION), {
  headers: { 'Content-Type': 'application/json' },
});

describe('Bitcoin API relay', () => {
  const upstream = vi.fn<typeof fetch>();

  beforeEach(() => {
    upstream.mockReset();
    vi.stubGlobal('fetch', upstream);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('returns valid primary data with a short shared cache lifetime', async () => {
    upstream.mockResolvedValueOnce(new Response('800001'));

    const response = await GET(request('blocks/tip/height'));

    expect(response.status).toBe(200);
    expect(await response.text()).toBe('800001');
    expect(response.headers.get('cache-control')).toMatch(/s-maxage=5(?:\D|$)/);
    expect(upstream).toHaveBeenCalledTimes(1);
    expect(upstream.mock.calls[0][0]).toBe('https://mempool.space/api/blocks/tip/height');
  });

  it.each([
    '/api/bitcoin?path=blocks%2Ftip%2Fheight',
    '/api/bitcoin/blocks/tip/height?path=blocks%2Ftip%2Fheight',
  ])('resolves the validated Vercel rewrite URL %s', async (path) => {
    upstream.mockResolvedValueOnce(new Response('800001'));

    const response = await GET(new Request(`https://www.bitcoindoublespend.com${path}`));

    expect(response.status).toBe(200);
    expect(await response.text()).toBe('800001');
    expect(upstream).toHaveBeenCalledTimes(1);
    expect(upstream.mock.calls[0][0]).toBe('https://mempool.space/api/blocks/tip/height');
  });

  it.each([
    ['/api/bitcoin?path=blocks/tip/height&path=blocks/tip/hash', 400],
    ['/api/bitcoin?path=blocks/tip/height&url=https://example.com', 400],
    ['/api/bitcoin/blocks/tip/height?path=blocks/tip/hash', 400],
    ['/api/bitcoin?path=https://127.0.0.1/private', 404],
    ['/api/bitcoin?path=blocks%252Ftip%252Fheight', 404],
    ['/api/bitcoin?path=../private', 404],
    ['/api/bitcoin?path=', 404],
    ['/api/bitcoin', 404],
  ])('rejects ambiguous or unsafe rewritten paths: %s', async (path, status) => {
    const response = await GET(new Request(`https://www.bitcoindoublespend.com${path}`));

    expect(response.status).toBe(status);
    expect(upstream).not.toHaveBeenCalled();
  });

  it.each([
    'https://127.0.0.1/private',
    '//example.com/private',
    'tx/not-a-transaction',
    'tx/' + TXID + '/hex',
    'address/bc1qsender',
    'v1/mining/pools/1w',
    'blocks/-1',
    'blocks/100000000',
    'block/%2f%2fexample.com/txids',
    '../private',
  ])('rejects unrecognized or unsafe path %s without contacting a provider', async (path) => {
    const response = await GET(request(path));

    expect(response.status).toBe(404);
    expect(upstream).not.toHaveBeenCalled();
  });

  it.each(['POST', 'PUT', 'PATCH', 'DELETE'])('rejects %s requests', async (method) => {
    const response = await GET(request(`tx/${TXID}`, { method }));

    expect(response.status).toBe(405);
    expect(response.headers.get('allow')).toBe('GET');
    expect(upstream).not.toHaveBeenCalled();
  });

  it.each(['?url=https://example.com', '?txId[]=' + TXID, '?foo=bar']) (
    'rejects query strings %s instead of forwarding arbitrary parameters',
    async (query) => {
      const response = await GET(request(`tx/${TXID}${query}`));

      expect(response.status).toBe(400);
      expect(upstream).not.toHaveBeenCalled();
    },
  );

  it('loads a transaction from the backup after a primary connection failure', async () => {
    upstream.mockRejectedValueOnce(new TypeError('connect ETIMEDOUT'));
    upstream.mockResolvedValueOnce(transactionResponse());

    const response = await GET(request(`tx/${TXID}`));

    expect(response.status).toBe(200);
    expect(await response.json()).toEqual(TRANSACTION);
    expect(upstream.mock.calls.map(([url]) => url)).toEqual([
      `https://mempool.space/api/tx/${TXID}`,
      `https://blockstream.info/api/tx/${TXID}`,
    ]);
    for (const [, options] of upstream.mock.calls) {
      expect(options?.redirect).toBe('error');
      expect(options?.signal).toBeInstanceOf(AbortSignal);
    }
  });

  it.each([429, 502, 503])('fails over when the primary returns %s', async (status) => {
    upstream.mockResolvedValueOnce(new Response('unavailable', { status }));
    upstream.mockResolvedValueOnce(transactionResponse());

    const response = await GET(request(`tx/${TXID}`));

    expect(response.status).toBe(200);
    expect(await response.json()).toEqual(TRANSACTION);
    expect(upstream).toHaveBeenCalledTimes(2);
  });

  it.each(['<html>upstream error</html>', '[]', '{"error":"unavailable"}']) (
    'does not return malformed transaction data: %s',
    async (body) => {
      upstream.mockResolvedValueOnce(new Response(body));
      upstream.mockResolvedValueOnce(transactionResponse());

      const response = await GET(request(`tx/${TXID}`));

      expect(response.status).toBe(200);
      expect(await response.json()).toEqual(TRANSACTION);
      expect(upstream).toHaveBeenCalledTimes(2);
    },
  );

  it('rejects a nonnumeric chain tip and tries the backup', async () => {
    upstream.mockResolvedValueOnce(new Response('<html>bad gateway</html>'));
    upstream.mockResolvedValueOnce(new Response('800001'));

    const response = await GET(request('blocks/tip/height'));

    expect(response.status).toBe(200);
    expect(await response.text()).toBe('800001');
    expect(upstream).toHaveBeenCalledTimes(2);
  });

  it('returns a safe uncached 503 when both providers fail', async () => {
    upstream.mockRejectedValue(new Error('internal socket details should stay private'));

    const response = await GET(request(`tx/${TXID}`));

    expect(response.status).toBe(503);
    expect(response.headers.get('cache-control')).toContain('no-store');
    expect(await response.text()).not.toContain('internal socket details');
    expect(upstream).toHaveBeenCalledTimes(2);
  });

  it('returns 404 only when both providers report that the resource is absent', async () => {
    upstream.mockResolvedValueOnce(new Response('', { status: 404 }));
    upstream.mockResolvedValueOnce(new Response('', { status: 404 }));

    const response = await GET(request(`tx/${TXID}`));

    expect(response.status).toBe(404);
    expect(upstream).toHaveBeenCalledTimes(2);
  });

  it('does not mistake a missing primary plus unavailable backup for definitive absence', async () => {
    upstream.mockResolvedValueOnce(new Response('', { status: 404 }));
    upstream.mockRejectedValueOnce(new TypeError('backup unavailable'));

    const response = await GET(request(`tx/${TXID}`));

    expect(response.status).toBe(503);
    expect(upstream).toHaveBeenCalledTimes(2);
  });

  it('does not forward caller credentials or copy upstream cookies', async () => {
    upstream.mockResolvedValueOnce(new Response('800001', {
      headers: { 'Set-Cookie': 'upstream-session=test; Secure' },
    }));

    const response = await GET(request('blocks/tip/height', {
      headers: { Authorization: 'Bearer test-only', Cookie: 'caller-session=test' },
    }));

    expect(response.status).toBe(200);
    const forwardedHeaders = new Headers(upstream.mock.calls[0][1]?.headers);
    expect(forwardedHeaders.has('authorization')).toBe(false);
    expect(forwardedHeaders.has('cookie')).toBe(false);
    expect(response.headers.has('set-cookie')).toBe(false);
  });
});
