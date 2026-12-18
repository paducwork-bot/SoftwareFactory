// Self-contained so Playwright can execute it via page.evaluate(measureSeries, options).
// The page's test fixture supplies a synchronous action and a visible-result check.
export async function measureSeries({ count = 9, intervalMs = 400, timeoutMs = 2000 } = {}) {
  const probe = globalThis.sfLatencyProbe;
  if (!probe || typeof probe.start !== "function" || typeof probe.ready !== "function") {
    throw new TypeError("Set sfLatencyProbe.start(i) and sfLatencyProbe.ready(i) in the test page");
  }
  if (!Number.isSafeInteger(count) || count < 1 || !Number.isFinite(intervalMs) ||
      intervalMs < 0 || !Number.isFinite(timeoutMs) || timeoutMs <= 0 || timeoutMs < intervalMs) {
    throw new RangeError("Expected count >= 1 and 0 <= intervalMs <= timeoutMs with a positive timeout");
  }
  const times = [];
  const offsetsMs = [];
  const initialCalls = probe.requests?.();
  const origin = performance.now();
  for (let i = 0; i < count; i++) {
    if (globalThis.document?.hidden) throw new Error("Keep the measurement tab in the foreground");
    const start = performance.now();
    offsetsMs.push(start - origin);
    // The final action has extra time to settle. Score it against the same deadline.
    const limit = intervalMs && i < count - 1 ? intervalMs : timeoutMs;
    probe.start(i);
    const elapsed = await new Promise((resolve, reject) => {
      let frame;
      const timer = setTimeout(() => {
        cancelAnimationFrame(frame);
        resolve(null);
      }, Math.max(0, limit - (performance.now() - start)));
      function sample() {
        try {
          const ms = performance.now() - start;
          if (ms <= limit && probe.ready(i) !== true) {
            frame = requestAnimationFrame(sample);
            return;
          }
          clearTimeout(timer);
          resolve(ms <= limit ? ms : null);
        } catch (error) {
          clearTimeout(timer);
          reject(error);
        }
      }
      frame = requestAnimationFrame(sample);
    });
    times.push(elapsed);
    if (intervalMs && i < count - 1) {
      const remaining = intervalMs - (performance.now() - start);
      if (remaining > 0) await new Promise(resolve => setTimeout(resolve, remaining));
    }
  }
  if (globalThis.document?.hidden) throw new Error("Measurement tab was hidden");
  const calls = initialCalls == null ? null : probe.requests() - initialCalls;
  return { times, calls, offsetsMs, intervalMs, timeoutMs };
}

// A replaced or timed-out result stays in the denominator. Do not rank a
// censored series by the median of its fastest surviving samples.
export function summarize({ times, calls = null }, deadlineMs = 400) {
  if (!Array.isArray(times) || !times.length || !Number.isFinite(deadlineMs) || deadlineMs <= 0 ||
      !Array.from(times).every(t => t === null || (Number.isFinite(t) && t >= 0)) ||
      (calls !== null && (!Number.isSafeInteger(calls) || calls < 0))) {
    throw new TypeError("Expected non-negative times in ms or null, a positive deadline and a request count");
  }
  const sorted = times.filter(t => t !== null).sort((a, b) => a - b);
  const n = times.length;
  const mid = Math.floor(n / 2);
  const complete = sorted.length === n;
  return {
    n, calls, deadlineMs,
    onTime: sorted.filter(t => t <= deadlineMs).length,
    missed: n - sorted.length,
    late: sorted.filter(t => t > deadlineMs).length,
    lastMs: times.at(-1),
    medianMs: complete ? (sorted[mid] + sorted[Math.floor((n - 1) / 2)]) / 2 : null,
    p95Ms: complete && n >= 20 ? sorted[Math.ceil(n * 0.95) - 1] : null,
  };
}
