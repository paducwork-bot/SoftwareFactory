#!/usr/bin/env node
/**
 * SoftwareFactory — Local Wildcard Preview Router (zero external dependencies)
 *
 * Listens strictly on loopback (default 127.0.0.1:3458) behind a single static
 * Cloudflare Tunnel wildcard ingress rule (`*.mexxai.com -> http://127.0.0.1:3458`).
 *
 * Security invariants (fail-closed, defense-in-depth):
 *   1. Refuses to bind to any non-loopback address.
 *   2. Only routes hostnames matching `p-<name>-<code>.<domain>` (1-level, no `--`).
 *   3. Only forwards to integer ports within SF_PREVIEW_PORT_MIN..SF_PREVIEW_PORT_MAX
 *      (default 3240-3299), excluding reserved control/DB/CDP/AI-gateway ports and
 *      any port/exact hostname owned by non-wildcard rules in cloudflared config.yml.
 *   4. Strips `sf_session` and `sf_preview_ticket` cookies from forwarded requests,
 *      and strips `Domain=<domain>` / `Domain=.<domain>` from upstream `Set-Cookie`
 *      headers so preview apps cannot cookie-toss into sibling subdomains.
 *   5. Rejects forwarding loops via `X-SF-Preview-Router: 1` (HTTP 508).
 *   6. Never mutates cloudflared config or DNS; reloads routes automatically on file change.
 */

import fs from 'node:fs';
import http from 'node:http';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';

const ALLOWED_LOOPBACK_BINDS = new Set(['127.0.0.1', '::1', 'localhost']);
const BIND_HOST = String(process.env.SF_PREVIEW_ROUTER_BIND || '127.0.0.1').trim();
if (!ALLOWED_LOOPBACK_BINDS.has(BIND_HOST)) {
  console.error(`[preview-router] Refusing non-loopback bind host: ${BIND_HOST}`);
  process.exit(1);
}

function parsePortEnv(name, fallback) {
  const n = Number.parseInt(String(process.env[name] || ''), 10);
  return Number.isInteger(n) && n >= 1024 && n <= 65535 ? n : fallback;
}

const LISTEN_PORT = parsePortEnv('SF_PREVIEW_ROUTER_PORT', 3458);
const DOMAIN = String(process.env.SF_PREVIEW_ROUTER_DOMAIN || 'mexxai.com')
  .trim()
  .toLowerCase()
  .replace(/^\.+|\.+$/g, '') || 'mexxai.com';
const ROUTES_FILE = String(
  process.env.SF_PREVIEW_ROUTES_FILE || '/Volumes/WD_BLACK/System/SoftwareFactory/preview-routes.json',
).trim();
const CLOUDFLARED_CONFIG = String(
  process.env.SF_CLOUDFLARED_CONFIG || path.join(os.homedir(), '.cloudflared', 'config.yml'),
).trim();
const PORT_MIN = parsePortEnv('SF_PREVIEW_PORT_MIN', 3240);
const PORT_MAX = parsePortEnv('SF_PREVIEW_PORT_MAX', 3299);
const ISOLATED_PREVIEW_PORT = (() => {
  const raw = process.env.SF_PREVIEW_PORT;
  if (raw !== undefined && String(raw).trim() === '0') return 0;
  const p = parsePortEnv('SF_PREVIEW_PORT', 3457);
  return p === LISTEN_PORT ? 0 : p;
})();
const UPSTREAM_TIMEOUT_MS = 120_000;
const HEALTH_PATH = '/__sf_preview_router_health';

const PREVIEW_LABEL_RE = /^p-[a-z0-9](?:[a-z0-9-]{0,36}[a-z0-9])?-[a-z0-9]{4,8}$/;
const ISOLATED_PORT_LABEL_RE = /^p-(\d{4,5})$/;
const STRIPPED_REQ_COOKIES = new Set(['sf_session', 'sf_preview_ticket']);
const HOP_BY_HOP_HEADERS = new Set([
  'connection',
  'keep-alive',
  'proxy-authenticate',
  'proxy-authorization',
  'te',
  'trailer',
  'transfer-encoding',
  'upgrade',
]);

function buildReservedPorts() {
  const ports = new Set([
    LISTEN_PORT,
    parsePortEnv('SF_DASHBOARD_PORT', 3456),
    parsePortEnv('SF_PREVIEW_PORT', 3457),
    3456,
    3457,
    3458,
    4200,
    5432,
    11434,
    20128,
    59672,
  ]);
  for (let p = 9220; p < 9300; p += 1) ports.add(p);
  for (let p = 20240; p < 20250; p += 1) ports.add(p);
  return ports;
}
const RESERVED_PORTS = buildReservedPorts();

function isValidPreviewHostname(hostOnly) {
  const suffix = `.${DOMAIN}`;
  if (!hostOnly || !hostOnly.endsWith(suffix)) return false;
  const label = hostOnly.slice(0, -suffix.length);
  return !label.includes('.') && !label.includes('--') && label.length <= 63 && PREVIEW_LABEL_RE.test(label);
}

function isAllowedTargetPort(port) {
  return (
    Number.isInteger(port)
    && port >= PORT_MIN
    && port <= PORT_MAX
    && !RESERVED_PORTS.has(port)
  );
}

function extractHostOnly(hostHeader) {
  const raw = String(hostHeader || '').trim().toLowerCase();
  if (!raw || raw.includes('/') || raw.includes('\\') || /\s/.test(raw)) return '';
  if (raw.startsWith('[')) {
    const end = raw.indexOf(']');
    return end > 0 ? raw.slice(1, end) : '';
  }
  return raw.split(':', 1)[0].replace(/\.+$/, '');
}

let routesCache = { key: '', map: new Map() };
function getRoutesMap() {
  let st;
  try {
    st = fs.statSync(ROUTES_FILE);
  } catch (err) {
    if (err && err.code === 'ENOENT') {
      routesCache = { key: 'ENOENT', map: new Map() };
    }
    return routesCache.map;
  }
  const key = `${st.mtimeMs}:${st.size}:${st.ino}`;
  if (key === routesCache.key) return routesCache.map;
  try {
    const parsed = JSON.parse(fs.readFileSync(ROUTES_FILE, 'utf8'));
    const next = new Map();
    const rawRoutes = parsed && typeof parsed === 'object' ? parsed.routes : null;
    if (rawRoutes && typeof rawRoutes === 'object') {
      for (const [rawHost, entry] of Object.entries(rawRoutes)) {
        const host = extractHostOnly(rawHost);
        if (!isValidPreviewHostname(host)) continue;
        const port = typeof entry === 'number'
          ? entry
          : (entry && typeof entry === 'object' ? entry.port : NaN);
        if (!isAllowedTargetPort(port)) continue;
        next.set(host, port);
      }
    }
    routesCache = { key, map: next };
  } catch {
    // Keep previous valid snapshot (or empty map on initial bad load) to avoid flicker.
  }
  return routesCache.map;
}

function parseCloudflaredStaticIngress(rawYml) {
  const exactHosts = new Set();
  const exactPorts = new Set();
  let inIngress = false;
  let itemIndent = null;
  let curHost = null;
  let curPort = null;

  const flush = () => {
    if (curHost && !curHost.startsWith('*.')) {
      exactHosts.add(curHost.toLowerCase());
      if (curPort !== null) exactPorts.add(curPort);
    }
    curHost = null;
    curPort = null;
  };

  for (const line of String(rawYml || '').split(/\r?\n/)) {
    const stripped = line.trim();
    if (!stripped || stripped.startsWith('#')) continue;
    if (!/^\s/.test(line)) {
      if (inIngress) flush();
      inIngress = stripped.startsWith('ingress:');
      itemIndent = null;
      continue;
    }
    if (!inIngress) continue;
    const dashM = line.match(/^(\s*)-\s+/);
    if (dashM) {
      const indentLen = dashM[1].length;
      if (itemIndent === null) itemIndent = indentLen;
      if (indentLen <= itemIndent) flush();
    }
    const hm = line.match(/^\s*(?:-\s+)?hostname:\s*['"]?([^\s'"#]+)['"]?\s*(?:#.*)?$/i);
    if (hm) {
      curHost = hm[1].trim().toLowerCase();
      continue;
    }
    const sm = line.match(
      /^\s*(?:-\s+)?service:\s*['"]?https?:\/\/(?:127\.0\.0\.1|localhost):(\d{2,5})\/?['"]?\s*(?:#.*)?$/i,
    );
    if (sm) {
      const p = Number.parseInt(sm[1], 10);
      if (Number.isInteger(p) && p > 0) curPort = p;
    }
  }
  flush();
  return { exactHosts, exactPorts };
}

let cfCache = { key: '', exactHosts: new Set(), exactPorts: new Set() };
function getCloudflaredReserved() {
  if (!CLOUDFLARED_CONFIG) return cfCache;
  let st;
  try {
    st = fs.statSync(CLOUDFLARED_CONFIG);
  } catch (err) {
    if (err && err.code === 'ENOENT') {
      cfCache = { key: 'ENOENT', exactHosts: new Set(), exactPorts: new Set() };
    }
    return cfCache;
  }
  const key = `${st.mtimeMs}:${st.size}:${st.ino}`;
  if (key === cfCache.key) return cfCache;
  try {
    const parsed = parseCloudflaredStaticIngress(fs.readFileSync(CLOUDFLARED_CONFIG, 'utf8'));
    cfCache = { key, exactHosts: parsed.exactHosts, exactPorts: parsed.exactPorts };
  } catch {
    // Keep last known reserved sets on transient read failure.
  }
  return cfCache;
}

function isValidIsolatedPortHostname(hostOnly) {
  const suffix = `.${DOMAIN}`;
  if (!hostOnly || !hostOnly.endsWith(suffix)) return false;
  const label = hostOnly.slice(0, -suffix.length);
  if (label.includes('.')) return false;
  const m = ISOLATED_PORT_LABEL_RE.exec(label);
  if (!m) return false;
  const p = Number.parseInt(m[1], 10);
  return Number.isInteger(p) && p >= 1024 && p <= 65535;
}

function resolveRoute(hostHeader) {
  const hostOnly = extractHostOnly(hostHeader);
  if (!hostOnly) return null;
  const cf = getCloudflaredReserved();
  if (cf.exactHosts.has(hostOnly)) return null;
  // Delegate HMAC-ticketed workspace iframe previews (`p-<port>.<domain>`) to the existing
  // IsolatedPreviewProxyHandler (default 127.0.0.1:3457). Disjoint from `p-<name>-<code>`.
  if (ISOLATED_PREVIEW_PORT && isValidIsolatedPortHostname(hostOnly)) {
    return { hostOnly, port: ISOLATED_PREVIEW_PORT, kind: 'isolated_preview' };
  }
  if (!isValidPreviewHostname(hostOnly)) return null;
  const routes = getRoutesMap();
  const port = routes.get(hostOnly);
  if (!isAllowedTargetPort(port)) return null;
  if (cf.exactPorts.has(port)) return null;
  return { hostOnly, port, kind: 'mission_preview' };
}

function sanitizeCookieHeader(rawCookie, { keepPreviewTicket = false } = {}) {
  if (!rawCookie) return '';
  const kept = [];
  for (const part of String(rawCookie).split(';')) {
    const eq = part.indexOf('=');
    const name = (eq >= 0 ? part.slice(0, eq) : part).trim().toLowerCase();
    if (!name) continue;
    if (name === 'sf_preview_ticket' && keepPreviewTicket) {
      kept.push(part.trim());
      continue;
    }
    if (STRIPPED_REQ_COOKIES.has(name)) continue;
    kept.push(part.trim());
  }
  return kept.join('; ');
}

function sanitizeSetCookie(headerVal, previewHost) {
  const cleanOne = (cookieStr) => {
    const parts = String(cookieStr).split(';');
    if (parts.length <= 1) return cookieStr;
    const out = [parts[0]];
    for (let i = 1; i < parts.length; i += 1) {
      const seg = parts[i];
      const dm = seg.match(/^\s*domain\s*=\s*(.+?)\s*$/i);
      if (dm) {
        const val = dm[1].trim().replace(/^['"]|['"]$/g, '').toLowerCase().replace(/^\.+/, '');
        // Drop Domain= targeting the parent domain (e.g. .mexxai.com) or another sibling host
        // so the browser treats the cookie as host-only on the preview subdomain.
        if (val !== previewHost) continue;
      }
      out.push(seg);
    }
    return out.join(';');
  };
  return Array.isArray(headerVal) ? headerVal.map(cleanOne) : cleanOne(headerVal);
}

function buildForwardHeaders(req, { forUpgrade = false, keepPreviewTicket = false } = {}) {
  const out = {};
  const connTokens = new Set(
    String(req.headers.connection || '')
      .toLowerCase()
      .split(',')
      .map((t) => t.trim())
      .filter(Boolean),
  );
  for (const [rawKey, val] of Object.entries(req.headers)) {
    if (val === undefined) continue;
    const key = rawKey.toLowerCase();
    if (key.includes('\r') || key.includes('\n')) continue;
    if (!forUpgrade && (HOP_BY_HOP_HEADERS.has(key) || connTokens.has(key))) continue;
    if (key === 'cookie') {
      const cleaned = sanitizeCookieHeader(Array.isArray(val) ? val.join('; ') : val, { keepPreviewTicket });
      if (cleaned) out.cookie = cleaned;
      continue;
    }
    out[key] = val;
  }
  if (forUpgrade) {
    out.connection = req.headers.connection || 'Upgrade';
    if (req.headers.upgrade) out.upgrade = req.headers.upgrade;
  }
  const origHost = String(req.headers.host || '').trim();
  if (origHost) {
    out.host = origHost;
    out['x-forwarded-host'] = origHost;
  }
  const incomingProto = String(req.headers['x-forwarded-proto'] || '').split(',', 1)[0].trim().toLowerCase();
  out['x-forwarded-proto'] = incomingProto === 'https' ? 'https' : 'http';
  const remoteAddr = req.socket?.remoteAddress || '127.0.0.1';
  const prevFfor = String(req.headers['x-forwarded-for'] || '').trim();
  out['x-forwarded-for'] = prevFfor ? `${prevFfor}, ${remoteAddr}` : remoteAddr;
  out['x-sf-preview-router'] = '1';
  return out;
}

function sendJson(res, status, obj) {
  if (res.headersSent) return;
  const body = Buffer.from(JSON.stringify(obj), 'utf8');
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': String(body.length),
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'X-Robots-Tag': 'noindex, nofollow',
  });
  res.end(body);
}

const server = http.createServer((req, res) => {
  if (String(req.headers['x-sf-preview-router'] || '').trim() === '1') {
    sendJson(res, 508, { ok: false, error: 'Preview router loop detected' });
    return;
  }

  const hostOnly = extractHostOnly(req.headers.host);
  const reqUrl = String(req.url || '/');
  const pathname = reqUrl.split('?', 1)[0];

  if (
    pathname === HEALTH_PATH
    && (req.method === 'GET' || req.method === 'HEAD')
    && ALLOWED_LOOPBACK_BINDS.has(hostOnly)
  ) {
    const routes = getRoutesMap();
    const payload = { ok: true, port: LISTEN_PORT, domain: DOMAIN, routes: routes.size };
    if (req.method === 'HEAD') {
      res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
      res.end();
      return;
    }
    sendJson(res, 200, payload);
    return;
  }

  const target = resolveRoute(req.headers.host);
  if (!target) {
    sendJson(res, 404, { ok: false, error: 'Preview route not found' });
    return;
  }

  const proxyReq = http.request(
    {
      host: '127.0.0.1',
      port: target.port,
      method: req.method || 'GET',
      path: reqUrl,
      headers: buildForwardHeaders(req, { keepPreviewTicket: target.kind === 'isolated_preview' }),
      timeout: UPSTREAM_TIMEOUT_MS,
    },
    (proxyRes) => {
      const respHeaders = {};
      const respConnTokens = new Set(
        String(proxyRes.headers.connection || '')
          .toLowerCase()
          .split(',')
          .map((t) => t.trim())
          .filter(Boolean),
      );
      for (const [rawKey, val] of Object.entries(proxyRes.headers)) {
        if (val === undefined) continue;
        const key = rawKey.toLowerCase();
        if (HOP_BY_HOP_HEADERS.has(key) || respConnTokens.has(key)) continue;
        if (key === 'set-cookie') {
          respHeaders['set-cookie'] = sanitizeSetCookie(val, target.hostOnly);
          continue;
        }
        respHeaders[key] = val;
      }
      if (!respHeaders['x-robots-tag']) {
        respHeaders['x-robots-tag'] = 'noindex, nofollow';
      }
      res.writeHead(proxyRes.statusCode || 502, respHeaders);
      proxyRes.pipe(res);
    },
  );

  proxyReq.on('timeout', () => {
    proxyReq.destroy(new Error('Upstream timeout'));
  });

  proxyReq.on('error', () => {
    if (!res.headersSent) {
      sendJson(res, 502, { ok: false, error: `Preview upstream unavailable (${target.hostOnly})` });
    } else {
      res.destroy();
    }
  });

  res.on('close', () => {
    if (!res.writableEnded) proxyReq.destroy();
  });

  req.pipe(proxyReq);
});

server.on('upgrade', (req, clientSocket, head) => {
  const rejectSocket = (statusLine) => {
    try {
      clientSocket.write(`HTTP/1.1 ${statusLine}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n`);
    } catch {
      // ignore
    }
    clientSocket.destroy();
  };

  if (String(req.headers['x-sf-preview-router'] || '').trim() === '1') {
    rejectSocket('508 Loop Detected');
    return;
  }

  const target = resolveRoute(req.headers.host);
  if (!target) {
    rejectSocket('404 Not Found');
    return;
  }

  const rawPath = String(req.url || '/');
  if (rawPath.includes('\r') || rawPath.includes('\n')) {
    rejectSocket('400 Bad Request');
    return;
  }

  const upstream = net.connect(target.port, '127.0.0.1');
  upstream.setTimeout(UPSTREAM_TIMEOUT_MS);

  const cleanup = () => {
    if (!upstream.destroyed) upstream.destroy();
    if (!clientSocket.destroyed) clientSocket.destroy();
  };

  upstream.on('error', () => rejectSocket('502 Bad Gateway'));
  upstream.on('timeout', () => rejectSocket('504 Gateway Timeout'));
  clientSocket.on('error', cleanup);
  clientSocket.on('close', () => {
    if (!upstream.destroyed) upstream.destroy();
  });
  upstream.on('close', () => {
    if (!clientSocket.destroyed) clientSocket.destroy();
  });

  upstream.on('connect', () => {
    const fwdHeaders = buildForwardHeaders(req, {
      forUpgrade: true,
      keepPreviewTicket: target.kind === 'isolated_preview',
    });
    const lines = [`${req.method || 'GET'} ${rawPath} HTTP/${req.httpVersion || '1.1'}`];
    for (const [k, v] of Object.entries(fwdHeaders)) {
      const vals = Array.isArray(v) ? v : [v];
      for (const item of vals) {
        const s = String(item).replace(/[\r\n]+/g, ' ');
        lines.push(`${k}: ${s}`);
      }
    }
    lines.push('', '');
    upstream.write(lines.join('\r\n'));
    if (head && head.length > 0) upstream.write(head);
    upstream.pipe(clientSocket);
    clientSocket.pipe(upstream);
  });
});

server.on('error', (err) => {
  console.error(`[preview-router] Server error: ${err.message}`);
  process.exit(1);
});

server.listen(LISTEN_PORT, BIND_HOST, () => {
  console.log(
    `[preview-router] Listening on http://${BIND_HOST}:${LISTEN_PORT} `
      + `(domain=*.${DOMAIN}, ports=${PORT_MIN}-${PORT_MAX}, routes=${ROUTES_FILE})`,
  );
});

function shutdown() {
  server.close(() => process.exit(0));
  setTimeout(() => process.exit(0), 2000).unref();
}

process.on('SIGTERM', shutdown);
process.on('SIGINT', shutdown);
