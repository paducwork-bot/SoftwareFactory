/**
 * SoftwareFactory — High-Speed Client Fetch Coalescing & Short-TTL SWR Cache
 * =========================================================================
 * Deduplicates simultaneous identical GET /api/* requests across all dashboard
 * modules (eliminating the 2-3x boot API storm) and serves instant cloned
 * responses for short-lived idempotent reads, while automatically invalidating
 * on any mutating request (POST/PUT/PATCH/DELETE) or explicit refresh query.
 */
(function initSfFastFetch() {
  if (typeof window === 'undefined' || typeof window.fetch !== 'function' || window.__sfFastFetchInstalled) {
    return;
  }
  window.__sfFastFetchInstalled = true;

  const nativeFetch = window.fetch.bind(window);
  const inflight = new Map(); // urlKey -> Promise<Response>
  const cache = new Map();    // urlKey -> { ts, ttl, status, statusText, headers, body }
  const MAX_CACHE_ENTRIES = 120;
  const MAX_ENTRY_BYTES = 1_500_000;
  const MAX_CACHE_BYTES = 16 * 1024 * 1024;
  let cachedBytes = 0;

  function evict(key) {
    const entry = cache.get(key);
    if (entry) cachedBytes -= entry.body.byteLength;
    cache.delete(key);
  }

  function clearCache() {
    cache.clear();
    cachedBytes = 0;
    // Readers already waiting still receive their response. New readers must
    // never join or cache an older request issued before the mutation.
    inflight.clear();
  }

  const TTL_RULES = [
    ['/api/missions/playbooks', 300000],
    ['/api/templates', 300000],
    ['/api/standards', 60000],
    ['/api/knowledge', 60000],
    ['/api/releases', 30000],
    ['/api/adapters/capabilities', 15000],
    ['/api/tools', 10000],
    ['/api/ai-cli', 8000],
    ['/api/resources', 10000],
    ['/api/storage/summary', 8000],
    ['/api/chrome-profiles', 5000],
    ['/api/projects', 5000],
    ['/api/features', 8000],
    ['/api/dashboard/summary', 4000],
    ['/api/control-plane/status', 3500],
    ['/api/findings', 4000],
    ['/api/conversations', 2500],
    ['/api/runs/active', 1500],
    ['/api/runs', 2000],
    ['/api/missions', 2000],
    ['/api/preview/ports', 3500],
  ];

  function resolveTtlMs(pathname, search) {
    if (search && (search.includes('refresh=1') || search.includes('refresh_models=1') || search.includes('force=1') || search.includes('_='))) {
      return 0;
    }
    // Never cache streaming, binary frames, proxy, or live job status endpoints
    if (
      pathname.includes('/stream') ||
      pathname.includes('/frame') ||
      pathname.startsWith('/api/preview-proxy/') ||
      pathname.startsWith('/api/auth/') ||
      pathname.includes('/jobs/')
    ) {
      return -1;
    }
    for (let i = 0; i < TTL_RULES.length; i += 1) {
      const [prefix, ttl] = TTL_RULES[i];
      if (pathname === prefix || pathname.startsWith(prefix + '/')) {
        return ttl;
      }
    }
    return 0; // Coalesce in-flight only, no post-response TTL
  }

  function makeResponseFromEntry(entry) {
    return new Response(entry.body, {
      status: entry.status,
      statusText: entry.statusText,
      headers: new Headers(entry.headers),
    });
  }

  function invalidateOnMutation(pathname) {
    // Always invalidate aggressively enough that UI immediately reflects mutations
    if (pathname.startsWith('/api/workspace/')) {
      for (const key of [...cache.keys(), ...inflight.keys()]) {
        const path = key.split('?', 1)[0];
        if (path.startsWith('/api/workspace/') || path === '/api/projects' || path.startsWith('/api/projects/')) {
          evict(key);
          inflight.delete(key);
        }
      }
      return;
    }
    clearCache();
  }

  window.sfApiCache = {
    clear: clearCache,
    size() { return cache.size; },
  };

  window.fetch = function sfFastFetch(input, init) {
    const rawUrl = typeof input === 'string' ? input : (input && input.url) || '';
    const method = String((init && init.method) || (input && typeof input !== 'string' && input.method) || 'GET').toUpperCase();

    let parsed;
    try {
      parsed = new URL(rawUrl, window.location.origin);
    } catch (_) {
      return nativeFetch(input, init);
    }

    if (parsed.origin !== window.location.origin || !parsed.pathname.startsWith('/api/')) {
      return nativeFetch(input, init);
    }

    if (method !== 'GET') {
      const p = nativeFetch(input, init);
      p.then(() => invalidateOnMutation(parsed.pathname), () => {});
      return p;
    }

    // Respect explicit opt-out headers / cache modes / AbortSignals
    if (init && (init.cache === 'no-store' || init.signal)) {
      return nativeFetch(input, init);
    }
    const hdrs = init && init.headers;
    if (hdrs) {
      const noCache = typeof hdrs.get === 'function'
        ? hdrs.get('X-SF-No-Cache')
        : (hdrs['X-SF-No-Cache'] || hdrs['x-sf-no-cache']);
      if (noCache) return nativeFetch(input, init);
    }

    const ttlMs = resolveTtlMs(parsed.pathname, parsed.search);
    if (ttlMs < 0) {
      return nativeFetch(input, init);
    }

    const urlKey = parsed.pathname + parsed.search;
    const now = Date.now();

    if (ttlMs > 0) {
      const hit = cache.get(urlKey);
      if (hit && (now - hit.ts) < hit.ttl) {
        return Promise.resolve(makeResponseFromEntry(hit));
      }
      if (hit) evict(urlKey);
    }

    const existing = inflight.get(urlKey);
    if (existing) {
      return existing.then((resp) => resp.clone());
    }

    const reqPromise = nativeFetch(input, init).then(async (resp) => {
      if (ttlMs > 0 && resp.ok && resp.status === 200 && inflight.get(urlKey) === reqPromise) {
        // Skip known oversized bodies before cloning. Check decoded bytes too for gzip.
        if (Number(resp.headers.get('Content-Length')) > MAX_ENTRY_BYTES) return resp;
        try {
          const buf = await resp.clone().arrayBuffer();
          if (buf.byteLength <= MAX_ENTRY_BYTES && inflight.get(urlKey) === reqPromise) {
            const headersArr = [];
            resp.headers.forEach((v, k) => headersArr.push([k, v]));
            while (cache.size >= MAX_CACHE_ENTRIES || cachedBytes + buf.byteLength > MAX_CACHE_BYTES) {
              evict(cache.keys().next().value);
            }
            cachedBytes += buf.byteLength;
            cache.set(urlKey, {
              ts: Date.now(),
              ttl: ttlMs,
              status: resp.status,
              statusText: resp.statusText,
              headers: headersArr,
              body: buf,
            });
          }
        } catch (_) {}
      }
      return resp;
    });

    inflight.set(urlKey, reqPromise);
    // Only concurrent readers need a clone. Remove the entry before the first
    // caller can consume the original, after all waiting readers have subscribed.
    return reqPromise.finally(() => {
      if (inflight.get(urlKey) === reqPromise) inflight.delete(urlKey);
    });
  };
})();
