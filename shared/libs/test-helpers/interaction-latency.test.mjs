import assert from "node:assert/strict";
import test from "node:test";
import { measureSeries, summarize } from "./interaction-latency.mjs";

test("a missed result cannot improve a median or disappear from the denominator", () => {
  const series = { times: [null, 0, 400, 400.1, 513], calls: 7 };
  assert.deepEqual(summarize(series), {
    n: 5, calls: 7, deadlineMs: 400, onTime: 2, missed: 1, late: 2,
    medianMs: null, p95Ms: null, lastMs: 513,
  });
});

test("median uses both middle values and p95 uses nearest rank for full samples", () => {
  assert.equal(summarize({ times: [30, 50, 40, 10] }).medianMs, 35);
  assert.equal(summarize({ times: [42, 10, 21] }).medianMs, 21);
  assert.equal(summarize({ times: [1, 2, 3] }).p95Ms, null);
  const times = Array.from({ length: 20 }, (_, i) => 20 - i);
  assert.equal(summarize({ times }, 12).p95Ms, 19);
  assert.equal(times[0], 20);
});

test("rejects bad timing data and invalid settings", async () => {
  for (const times of [[], [-1], [NaN], [Infinity], ["1"], Array(3)]) {
    assert.throws(() => summarize({ times }), TypeError);
  }
  assert.throws(() => summarize({ times: [1] }, 0), TypeError);
  await assert.rejects(measureSeries(), /sfLatencyProbe/);
});

test("keeps the first miss, counts calls and observes the last result after its deadline", async t => {
  const clock = t.mock.method(performance, "now", () => now);
  let now = 0;
  let calls = 9;
  globalThis.requestAnimationFrame = callback => setImmediate(() => {
    now += 10;
    callback(now);
  });
  globalThis.cancelAnimationFrame = clearImmediate;
  globalThis.sfLatencyProbe = {
    start() { calls++; },
    ready(i) { return i === 1 && now >= 100; },
    requests() { return calls; },
  };
  try {
    await assert.rejects(measureSeries({ count: 0 }), RangeError);
    const result = await measureSeries({ count: 2, intervalMs: 40, timeoutMs: 200 });
    assert.deepEqual(result.times, [null, 50]);
    assert.equal(result.calls, 2);
    assert.equal(summarize(result, 40).onTime, 0);
  } finally {
    clock.mock.restore();
    delete globalThis.requestAnimationFrame;
    delete globalThis.cancelAnimationFrame;
    delete globalThis.sfLatencyProbe;
  }
});
