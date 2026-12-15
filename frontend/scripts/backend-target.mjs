/** Resolve the active local Drone Video Platform API for Vite development. */
export async function discoverBackendTarget({
  override = process.env.VITE_BACKEND_URL,
  expectedVersion = "",
  ports = Array.from({ length: 11 }, (_, index) => 8000 + index),
  fetchImpl = globalThis.fetch,
  timeoutMs = 650,
  logger = console,
} = {}) {
  const manual = String(override || "").trim();
  if (manual) return manual.replace(/\/$/, "");
  if (typeof fetchImpl !== "function") return "http://127.0.0.1:8000";

  const candidates = await Promise.all(ports.map(async (port) => {
    const target = `http://127.0.0.1:${port}`;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await fetchImpl(`${target}/api/health`, {
        headers: { accept: "application/json" },
        cache: "no-store",
        signal: controller.signal,
      });
      if (!response.ok) return null;
      const payload = await response.json();
      if (payload?.app !== "Drone Video Platform" || payload?.status !== "ok") return null;
      if (expectedVersion && String(payload.version || "") !== String(expectedVersion)) return null;
      return { port, target, version: String(payload.version || "") };
    } catch {
      return null;
    } finally {
      clearTimeout(timer);
    }
  }));

  const match = candidates.filter(Boolean).sort((left, right) => left.port - right.port)[0];
  if (match) {
    logger.info?.(`[DVP] Backend development proxy: ${match.target} (API v${match.version})`);
    return match.target;
  }

  logger.warn?.(`[DVP] Belum menemukan backend v${expectedVersion || "*"} pada port ${ports.join("–")}; proxy sementara memakai 8000.`);
  return "http://127.0.0.1:8000";
}
