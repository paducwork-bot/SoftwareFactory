import { describe, expect, it } from "vitest";
import { createApp } from "../src/app.js";

describe("backend-service", () => {
  it("responds ok on /health", async () => {
    const app = createApp();
    const res = await app.request("/health");
    expect(res.status).toBe(200);
    const body = (await res.json()) as { ok: boolean };
    expect(body.ok).toBe(true);
  });
});
