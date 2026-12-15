import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { discoverBackendTarget } from "./scripts/backend-target.mjs";

const quiet = { info() {}, warn() {} };
const expectedVersion = JSON.parse(readFileSync(new URL("./package.json", import.meta.url), "utf8")).version;
const staleVersion = "2.80.3";

// Manual override must always win and must not probe random local ports.
let calls = 0;
assert.equal(await discoverBackendTarget({
  override: "http://10.0.0.4:9000/",
  expectedVersion,
  fetchImpl: async () => { calls++; throw new Error("must not probe"); },
  logger: quiet,
}), "http://10.0.0.4:9000");
assert.equal(calls, 0);

// Only the matching DVP identity and version is accepted; a different service
// or stale application version must not steal the proxy.
const target = await discoverBackendTarget({
  expectedVersion,
  ports: [8000, 8001, 8002, 8003],
  logger: quiet,
  fetchImpl: async (url) => {
    const port = Number(new URL(url).port);
    const payload = port === 8001
      ? { app: "Another service", status: "ok", version: expectedVersion }
      : port === 8003
        ? { app: "Drone Video Platform", status: "ok", version: expectedVersion }
        : { app: "Drone Video Platform", status: "ok", version: staleVersion };
    return { ok: true, json: async () => payload };
  },
});
assert.equal(target, "http://127.0.0.1:8003");

// If no matching backend is running, Vite can still start and use the documented fallback.
const fallback = await discoverBackendTarget({
  expectedVersion,
  ports: [8000, 8001],
  logger: quiet,
  fetchImpl: async () => { throw new Error("connection refused"); },
});
assert.equal(fallback, "http://127.0.0.1:8000");

console.log("[BACKEND-PROXY-TEST] PASS — override, DVP identity/version discovery, and fallback.");
