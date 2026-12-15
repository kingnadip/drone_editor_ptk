import { useCallback, useEffect, useRef, useState } from "react";

export const AUTO_REFRESH_MS = 30 * 1000;
const LOAD_CACHE_TTL_MS = AUTO_REFRESH_MS;
const PERSISTED_CACHE_TTL_MS = 24 * 60 * 60 * 1000;
const PERSISTED_CACHE_PREFIX = "dvp:get-cache:v1:";
const MAX_MEMORY_CACHE_ENTRIES = 100;
const MAX_MEMORY_CACHE_BYTES = 20_000_000;
const MAX_MEMORY_CACHE_ENTRY_BYTES = 2_000_000;
const LOAD_CACHE = new Map();
let _pollHookSequence = 0;

function cacheKeyFor(fn, deps) {
  let serializedDeps = "[]";
  try { serializedDeps = JSON.stringify(deps ?? []); } catch { serializedDeps = String(deps); }
  const source = `${fn?.name || "anonymous"}:${String(fn)}:${serializedDeps}`;
  let hash = 2166136261;
  for (let index = 0; index < source.length; index += 1) {
    hash ^= source.charCodeAt(index);
    hash = Math.imul(hash, 16777619);
  }
  return (hash >>> 0).toString(16).padStart(8, "0");
}

function readCache(key, persist = false) {
  const memory = LOAD_CACHE.get(key);
  if (memory) return memory;
  if (!persist) return null;
  try {
    const raw = localStorage.getItem(PERSISTED_CACHE_PREFIX + key);
    if (!raw) return null;
    const saved = JSON.parse(raw);
    if (!saved || !Number.isFinite(saved.savedAt) || Date.now() - saved.savedAt > PERSISTED_CACHE_TTL_MS) {
      localStorage.removeItem(PERSISTED_CACHE_PREFIX + key);
      return null;
    }
    const entry = { data: saved.data, savedAt: saved.savedAt, size: raw.length };
    if (entry.size <= MAX_MEMORY_CACHE_ENTRY_BYTES) LOAD_CACHE.set(key, entry);
    return entry;
  } catch { return null; }
}

function writeCache(key, data, persist = false) {
  const savedAt = Date.now();
  let serialized = null;
  try { serialized = JSON.stringify({ data, savedAt }); } catch { /* Non-JSON payloads stay uncached. */ }
  const size = serialized?.length ?? Number.MAX_SAFE_INTEGER;
  const entry = { data, savedAt, size };
  if (size <= MAX_MEMORY_CACHE_ENTRY_BYTES) LOAD_CACHE.set(key, entry);
  else LOAD_CACHE.delete(key);

  let totalBytes = 0;
  for (const cached of LOAD_CACHE.values()) totalBytes += Number(cached.size || 0);
  if (LOAD_CACHE.size > MAX_MEMORY_CACHE_ENTRIES || totalBytes > MAX_MEMORY_CACHE_BYTES) {
    const oldest = [...LOAD_CACHE.entries()].sort((a, b) => a[1].savedAt - b[1].savedAt);
    for (const [oldKey, cached] of oldest) {
      if (LOAD_CACHE.size <= MAX_MEMORY_CACHE_ENTRIES && totalBytes <= MAX_MEMORY_CACHE_BYTES) break;
      LOAD_CACHE.delete(oldKey);
      totalBytes -= Number(cached.size || 0);
    }
  }

  if (persist) {
    try {
      if (serialized && size <= 250_000) localStorage.setItem(PERSISTED_CACHE_PREFIX + key, serialized);
      else localStorage.removeItem(PERSISTED_CACHE_PREFIX + key);
    } catch { /* Browser cache is optional; SQLite remains the source of truth. */ }
  }
  return entry;
}

/**
 * Stale-while-revalidate loader. Re-entering a module first paints its last
 * successful projection from memory, or from localStorage only for explicitly
 * opted-in safe list/dashboard projections. Failed refreshes never erase data.
 */
export function useLoad(fn, deps = [], options = {}) {
  const persist = options?.persist === true;
  const fnRef = useRef(fn);
  const key = cacheKeyFor(fn, deps);
  const keyRef = useRef(key);
  const initialCache = readCache(key, persist);
  const [data, setData] = useState(initialCache?.data ?? null);
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(!initialCache);
  const [refreshing, setRefreshing] = useState(false);
  const hasDataRef = useRef(Boolean(initialCache));
  const inFlightRef = useRef(null);
  const requestIdRef = useRef(0);
  fnRef.current = fn;
  keyRef.current = key;

  const setDataSafe = useCallback((updater) => {
    setData((previous) => {
      const next = typeof updater === "function" ? updater(previous) : updater;
      hasDataRef.current = next !== null && next !== undefined;
      if (hasDataRef.current) writeCache(keyRef.current, next, persist);
      return next;
    });
  }, [persist]);

  const reload = useCallback((force = true) => {
    const currentKey = keyRef.current;
    const existing = inFlightRef.current;
    if (existing?.key === currentKey && !existing.controller.signal.aborted) return existing.promise;
    const cached = readCache(currentKey, persist);
    if (!force && cached && Date.now() - cached.savedAt < LOAD_CACHE_TTL_MS) {
      hasDataRef.current = true;
      setData(cached.data);
      setLoading(false);
      return Promise.resolve(cached.data);
    }
    const requestId = ++requestIdRef.current;
    const controller = new AbortController();
    const initialLoad = !hasDataRef.current;
    if (initialLoad) setLoading(true);
    else setRefreshing(true);

    const request = Promise.resolve()
      .then(() => fnRef.current(controller.signal))
      .then((result) => {
        if (requestId === requestIdRef.current && keyRef.current === currentKey) {
          setDataSafe(result);
          setError(null);
        }
        return result;
      })
      .catch((cause) => {
        if (controller.signal.aborted || cause?.name === "AbortError") return undefined;
        if (requestId === requestIdRef.current && keyRef.current === currentKey) {
          // Keep the last successful value and report refresh trouble separately.
          if (cached && !hasDataRef.current) {
            hasDataRef.current = true;
            setData(cached.data);
          }
          setError(cause?.message || String(cause));
        }
        return undefined;
      })
      .finally(() => {
        if (inFlightRef.current?.requestId === requestId) inFlightRef.current = null;
        if (requestId === requestIdRef.current && keyRef.current === currentKey) {
          setLoading(false);
          setRefreshing(false);
        }
      });
    inFlightRef.current = { key: currentKey, requestId, promise: request, controller };
    return request;
  }, [setDataSafe, persist]);

  useEffect(() => {
    const currentKey = keyRef.current;
    const cached = readCache(currentKey, persist);
    requestIdRef.current += 1; // invalidate any late response from the previous module/key
    hasDataRef.current = Boolean(cached);
    setData(cached?.data ?? null);
    setError(null);
    setLoading(!cached);
    setRefreshing(false);
    // Paint cached data immediately, then always revalidate on module entry.
    void reload(true);
    const onBackendRecovered = () => { void reload(true); };
    if (typeof window !== "undefined") window.addEventListener("dvp:backend-recovered", onBackendRecovered);
    // A route/key change or unmount must release its GET request. Durable
    // background jobs are backend-owned and are never cancelled by this signal.
    return () => {
      if (typeof window !== "undefined") window.removeEventListener("dvp:backend-recovered", onBackendRecovered);
      const active = inFlightRef.current;
      if (active?.key === currentKey) active.controller?.abort();
    };
    // Rebind when the request key, persistence mode, or stable reload callback changes.
  }, [key, persist, reload]);

  return { data, error, loading, refreshing, reload, setData: setDataSafe };
}

/** Background polling with single-flight, visibility and focus guards.
 * Live job callers may request 2–5s; non-critical telemetry keeps its slower defaults.
 */
export function usePolling(fn, intervalMs = AUTO_REFRESH_MS, active = true) {
  const fnRef = useRef(fn);
  const phaseIdRef = useRef(null);
  if (phaseIdRef.current === null) phaseIdRef.current = _pollHookSequence++;
  fnRef.current = fn;
  // Default to a responsive 30s cadence. Per-page callers may choose slower
  // intervals for expensive snapshots; a single-flight guard prevents overlap.
  const effectiveInterval = Math.max(1_000, Number(intervalMs) || AUTO_REFRESH_MS);
  useEffect(() => {
    if (!active) return undefined;
    let stopped = false;
    let inFlight = false;
    let lastRunAt = Date.now();
    const tick = async (force = false) => {
      if (stopped || inFlight) return;
      if (!force && Date.now() - lastRunAt < effectiveInterval) return;
      inFlight = true;
      lastRunAt = Date.now();
      try { await fnRef.current(); } catch { /* keep the last successful projection */ }
      finally { inFlight = false; }
    };
    const onRestore = () => { if (typeof document === "undefined" || !document.hidden) void tick(true); };
    // Per-hook phase offsets spread independent module/API refreshes over the
    // interval instead of releasing a burst of requests at the same timestamp.
    let phase = 0;
    const identity = String(fnRef.current?.name || "poll") + String(fnRef.current || "");
    for (let index = 0; index < identity.length; index += 1) phase = (Math.imul(phase, 31) + identity.charCodeAt(index)) >>> 0;
    const phaseOffset = Math.floor(((phase + phaseIdRef.current * 7) % 17) / 17 * Math.min(30_000, effectiveInterval * 0.15));
    let timer = null;
    const schedule = () => {
      if (stopped) return;
      timer = window.setTimeout(async () => {
        await tick(false);
        schedule();
      }, effectiveInterval + phaseOffset);
    };
    schedule();
    if (typeof document !== "undefined") document.addEventListener("visibilitychange", onRestore);
    if (typeof window !== "undefined") {
      window.addEventListener("focus", onRestore);
      window.addEventListener("pageshow", onRestore);
      window.addEventListener("online", onRestore);
      window.addEventListener("dvp:backend-recovered", onRestore);
    }
    return () => {
      stopped = true;
      if (timer !== null) clearTimeout(timer);
      if (typeof document !== "undefined") document.removeEventListener("visibilitychange", onRestore);
      if (typeof window !== "undefined") {
        window.removeEventListener("focus", onRestore);
        window.removeEventListener("pageshow", onRestore);
        window.removeEventListener("online", onRestore);
        window.removeEventListener("dvp:backend-recovered", onRestore);
      }
    };
  }, [effectiveInterval, active]);
}

/** Router berbasis hash sederhana: #/batches/3?video=5 */
export function useHashRoute() {
  // Only hashes beginning with #/ belong to the SPA router. Plain fragments
  // such as #ai-capabilities are in-page anchors and must never become routes.
  const parse = () => {
    const raw = window.location.hash.replace(/^#/, "");
    if (raw && !raw.startsWith("/")) return null;
    const value = raw || "/";
    const [path, qs] = value.split("?");
    const parts = path.split("/").filter(Boolean);
    const query = Object.fromEntries(new URLSearchParams(qs || ""));
    return { path, parts, query };
  };
  const [route, setRoute] = useState(() => parse() || { path: "/", parts: [], query: {} });
  useEffect(() => {
    const on = () => {
      const next = parse();
      if (next) { setRoute(next); return; }
      const id = decodeURIComponent(window.location.hash.slice(1));
      if (id) window.requestAnimationFrame(() => document.getElementById(id)?.scrollIntoView({
        behavior: window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth",
        block: "start",
      }));
    };
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return route;
}

export const navigate = (to) => { window.location.hash = to; };
