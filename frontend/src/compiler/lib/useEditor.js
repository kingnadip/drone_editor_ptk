// State editor: proyek + riwayat undo/redo + status simpan.
import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api.js";

const MAX_HISTORY = 150;

function normalizeProjectPayload(value) {
  if (!value || typeof value !== "object" || !value.id) {
    throw new Error("Respons proyek tidak memiliki identitas proyek yang valid. Data di penyimpanan tidak diubah.");
  }
  const defaults = [
    ["T1", "text", "T1 · Teks"], ["I1", "image", "I1 · Gambar"],
    ["V2", "video", "V2 · Overlay"], ["V1", "video", "V1 · Video utama"],
    ["A1", "audio", "A1 · Audio utama"], ["A2", "audio", "A2 · Musik latar"],
  ];
  // Older project snapshots may omit optional arrays/settings. Add safe UI
  // defaults in memory only; never rewrite the original file merely by opening it.
  return {
    ...value,
    settings: value.settings && typeof value.settings === "object" ? value.settings : { aspect: "16:9", fps: 30 },
    export: value.export && typeof value.export === "object" ? value.export : { resolution: "1080", fps: "source", codec: "h264", quality: "very_high" },
    media: Array.isArray(value.media) ? value.media : [],
    tracks: Array.isArray(value.tracks) && value.tracks.length
      ? value.tracks : defaults.map(([id, kind, name]) => ({ id, kind, name, hidden: false, muted: false, volume: 1, locked: false })),
    clips: Array.isArray(value.clips) ? value.clips : [],
  };
}

export function useEditor(projectId) {
  const [project, setProject] = useState(null);
  const [error, setError] = useState(null);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [loading, setLoading] = useState(true);
  const [loadRevision, setLoadRevision] = useState(0);
  const reload = useCallback(() => { setError(null); setLoading(true); setLoadRevision((value) => value + 1); }, []);
  const retryCount = useRef(0);
  const retryInFlight = useRef(false);
  const lastRetryAt = useRef(0);
  const past = useRef([]);
  const future = useRef([]);
  const [, force] = useState(0);
  const projRef = useRef(null);
  projRef.current = project;

  useEffect(() => {
    let alive = true;
    setError(null); setLoading(true);
    api.project(projectId).then((payload) => {
      const p = normalizeProjectPayload(payload);
      if (alive) { past.current = []; future.current = []; projRef.current = p; setProject(p); setDirty(false); setError(null); }
    }).catch((e) => { if (alive) setError(e.message || String(e)); })
      .finally(() => { if (alive) { setLoading(false); retryInFlight.current = false; } });
    return () => { alive = false; };
  }, [projectId, loadRevision]);

  // Recover transient first-load failures (network switch, API restart, brief
  // timeout) without replacing a loaded project or touching local edit state.
  // A bounded backoff avoids request storms while the backend is unavailable.
  useEffect(() => {
    if (project) { retryCount.current = 0; retryInFlight.current = false; return undefined; }
    if (!error) return undefined;
    let disposed = false;
    let timer = 0;
    const delays = [5000, 15000, 30000, 60000];
    const schedule = () => {
      if (disposed || retryInFlight.current) return;
      const delay = delays[Math.min(retryCount.current, delays.length - 1)];
      timer = window.setTimeout(attempt, delay);
    };
    const attempt = () => {
      if (disposed || retryInFlight.current) return;
      const now = Date.now();
      if (now - lastRetryAt.current < 5000) return;
      lastRetryAt.current = now;
      retryInFlight.current = true;
      retryCount.current += 1;
      reload();
    };
    const onRestore = () => {
      if (typeof document === "undefined" || !document.hidden) {
        if (timer) window.clearTimeout(timer);
        attempt();
      }
    };
    schedule();
    document.addEventListener("visibilitychange", onRestore);
    window.addEventListener("focus", onRestore);
    window.addEventListener("pageshow", onRestore);
    window.addEventListener("online", onRestore);
    return () => {
      disposed = true;
      if (timer) window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", onRestore);
      window.removeEventListener("focus", onRestore);
      window.removeEventListener("pageshow", onRestore);
      window.removeEventListener("online", onRestore);
    };
  }, [project, error, reload]);

  /** Perubahan permanen (masuk riwayat undo). `fromSnapshot` dipakai setelah drag. */
  const commit = useCallback((updater, fromSnapshot) => {
    const cur = projRef.current;
    const next = typeof updater === "function" ? updater(cur) : updater;
    if (!next || next === cur && !fromSnapshot) return;
    past.current.push(fromSnapshot || cur);
    if (past.current.length > MAX_HISTORY) past.current.shift();
    future.current = [];
    projRef.current = next;
    setProject(next); setDirty(true); force((x) => x + 1);
  }, []);

  /** Perubahan sementara (saat drag) — tidak masuk riwayat sampai commit. */
  const live = useCallback((updater) => {
    const cur = projRef.current;
    const next = typeof updater === "function" ? updater(cur) : updater;
    projRef.current = next;
    setProject(next);
  }, []);

  const undo = useCallback(() => {
    if (!past.current.length) return;
    future.current.push(projRef.current);
    const prev = past.current.pop();
    projRef.current = prev; setProject(prev); setDirty(true); force((x) => x + 1);
  }, []);

  const redo = useCallback(() => {
    if (!future.current.length) return;
    past.current.push(projRef.current);
    const nxt = future.current.pop();
    projRef.current = nxt; setProject(nxt); setDirty(true); force((x) => x + 1);
  }, []);

  /** Pembaruan metadata media (thumbnail/proxy) tidak dianggap suntingan. */
  const patchMedia = useCallback((byId) => {
    const cur = projRef.current;
    if (!cur) return;
    let changed = false;
    const media = cur.media.map((m) => {
      const n = byId[m.id];
      if (n && (n.thumb !== m.thumb || n.wave !== m.wave || n.proxy !== m.proxy || n.asset_id !== m.asset_id || n.asset_source !== m.asset_source || JSON.stringify(n.metadata||{}) !== JSON.stringify(m.metadata||{}))) { changed = true; return { ...m, ...n }; }
      return m;
    });
    if (changed) { const next = { ...cur, media }; projRef.current = next; setProject(next); }
  }, []);

  const save = useCallback(async (override) => {
    const cur = projRef.current;
    if (!cur) return null;
    setSaving(true);
    try {
      const saved = await api.saveProject(override || cur);
      if (projRef.current === cur && !override) setDirty(false);
      return saved;
    } finally { setSaving(false); }
  }, []);

  return { project, error, loading, reload, dirty, saving, commit, live, undo, redo, save, patchMedia,
    canUndo: past.current.length > 0, canRedo: future.current.length > 0, getProject: () => projRef.current };
}
