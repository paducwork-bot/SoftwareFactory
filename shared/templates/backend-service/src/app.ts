import { Hono } from "hono";

export function createApp() {
  const app = new Hono();

  app.get("/health", (c) =>
    c.json({
      ok: true,
      service: "backend-service",
      uptimeSeconds: Math.round(process.uptime()),
    }),
  );

  return app;
}
