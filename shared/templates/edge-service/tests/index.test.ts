import { describe, expect, it } from "vitest";
import app from "../src/index";

describe("edge-service", () => {
  it("responds ok on /health", async () => {
    const res = await app.request("/health", {}, { ENVIRONMENT: "test" });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ ok: true, env: "test" });
  });
});
