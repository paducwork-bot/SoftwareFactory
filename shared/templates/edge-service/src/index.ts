import { Hono } from "hono";

export interface Env {
  ENVIRONMENT?: string;
}

const app = new Hono<{ Bindings: Env }>();

app.get("/health", (c) =>
  c.json({
    ok: true,
    env: c.env?.ENVIRONMENT ?? "development",
  }),
);

export default app;
