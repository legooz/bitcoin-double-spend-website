// A narrow, read-only Esplora relay for the Bitcoin backend. No client-provided
// origin, headers, credentials, upstream queries, or redirects are forwarded.
const PROVIDERS = ['https://mempool.space/api', 'https://blockstream.info/api'];
const PREFIX = '/api/bitcoin/';
const HASH = /^[0-9a-fA-F]{64}$/;
const ALLOWED_PATH = /^(?:tx\/[0-9a-fA-F]{64}|blocks\/tip\/(?:height|hash)|blocks\/[0-9]{1,8}|block-height\/[0-9]{1,8}|block\/[0-9a-fA-F]{64}\/txids|mempool\/(?:recent|txids))$/;
const MAX_RESPONSE_BYTES = 4_000_000;
const UPSTREAM_TIMEOUT_MS = 3_000;

function errorResponse(status: number, detail: string, headers: Record<string, string> = {}): Response {
  return Response.json({ detail }, {
    status,
    headers: { 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', ...headers },
  });
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function validHash(value: unknown): value is string {
  return typeof value === 'string' && HASH.test(value);
}

function validPayload(path: string, body: string): string {
  if (path === 'blocks/tip/height') {
    if (!/^[0-9]{1,8}$/.test(body.trim())) throw new Error('Invalid block height');
    return 'text/plain; charset=utf-8';
  }
  if (path === 'blocks/tip/hash' || path.startsWith('block-height/')) {
    if (!validHash(body.trim())) throw new Error('Invalid block hash');
    return 'text/plain; charset=utf-8';
  }
  const data: unknown = JSON.parse(body);
  if (path.startsWith('tx/')) {
    if (!record(data) || data.txid !== path.slice(3).toLowerCase()
      || !Array.isArray(data.vin) || !Array.isArray(data.vout)
      || !record(data.status) || typeof data.status.confirmed !== 'boolean') {
      throw new Error('Invalid transaction');
    }
  } else if (path.startsWith('blocks/')) {
    if (!Array.isArray(data) || !data.every((block: unknown) => record(block)
      && Number.isSafeInteger(block.height) && Number.isSafeInteger(block.timestamp))) {
      throw new Error('Invalid blocks');
    }
  } else if (path === 'mempool/recent') {
    if (!Array.isArray(data) || !data.every((tx: unknown) => record(tx) && validHash(tx.txid))) {
      throw new Error('Invalid recent transactions');
    }
  } else if (!Array.isArray(data) || !data.every(validHash)) {
    throw new Error('Invalid transaction ids');
  }
  return 'application/json; charset=utf-8';
}

async function boundedBody(response: Response): Promise<string> {
  if (!response.body) throw new Error('Missing upstream body');
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  const chunks: string[] = [];
  let bytes = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      bytes += value.byteLength;
      if (bytes > MAX_RESPONSE_BYTES) {
        await reader.cancel();
        throw new Error('Upstream response exceeds size limit');
      }
      chunks.push(decoder.decode(value, { stream: true }));
    }
    chunks.push(decoder.decode());
    return chunks.join('');
  } finally {
    reader.releaseLock();
  }
}

export async function GET(request: Request): Promise<Response> {
  if (request.method !== 'GET') {
    return errorResponse(405, 'Only GET is supported.', { Allow: 'GET' });
  }
  const url = new URL(request.url);
  // Vercel's explicit rewrite binds the captured path to one query parameter.
  // Accept either the rewritten pathname or the original URL supplied by its
  // Web Handler. The value never becomes an origin or an upstream query string.
  const paths = url.searchParams.getAll('path');
  if ([...url.searchParams.keys()].some((key) => key !== 'path') || paths.length > 1) {
    return errorResponse(400, 'Query parameters are not supported.');
  }
  let path = '';
  if (url.pathname === PREFIX.slice(0, -1)) {
    path = paths[0] ?? '';
  } else if (url.pathname.startsWith(PREFIX)) {
    path = url.pathname.slice(PREFIX.length);
    if (paths.length && paths[0] !== path) {
      return errorResponse(400, 'Conflicting endpoint paths.');
    }
  }
  if (!ALLOWED_PATH.test(path)) return errorResponse(404, 'Endpoint not found.');

  let missing = 0;
  for (const provider of PROVIDERS) {
    try {
      // The timeout covers headers AND body consumption, keeping two attempts
      // below the backend's ten-second read timeout.
      const response = await fetch(`${provider}/${path}`, {
        method: 'GET',
        headers: { Accept: 'application/json, text/plain' },
        redirect: 'error',
        signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
      });
      if (response.status === 404) {
        missing += 1;
        await response.body?.cancel();
        continue;
      }
      if (!response.ok) {
        await response.body?.cancel();
        throw new Error(`Upstream status ${response.status}`);
      }
      const body = await boundedBody(response);
      const contentType = validPayload(path, body);
      return new Response(body, {
        status: 200,
        headers: {
          'Content-Type': contentType,
          'X-Content-Type-Options': 'nosniff',
          // Short shared caching reduces duplicate tip/mempool/history traffic
          // without retaining old confirmation data for a full minute.
          'Cache-Control': 'public, max-age=0, s-maxage=5',
        },
      });
    } catch (error) {
      console.error('Bitcoin relay upstream unavailable', {
        provider: new URL(provider).hostname,
        reason: error instanceof Error ? error.message : 'Unknown upstream failure',
      });
    }
  }
  if (missing === PROVIDERS.length) return errorResponse(404, 'Bitcoin data not found.');
  return errorResponse(503, 'Bitcoin data is temporarily unavailable. Please try again shortly.', { 'Retry-After': '10' });
}

// The Web Handler default export also handles unsupported HTTP methods so
// callers receive the same explicit 405 response on the Node.js runtime.
export default { fetch: GET };
