import { Component, lazy, Suspense, useEffect } from "react";
import PlatformShell from "../shared/PlatformShell.jsx";
import { UIProvider } from "./components/ui.jsx";
import { useHashRoute } from "./hooks/useApi.js";
const pageLoaders = {
  dashboard: () => import("./pages/Dashboard.jsx"),
  projects: () => import("./pages/Projects.jsx"),
  batches: () => import("./pages/Batches.jsx"),
  batchDetail: () => import("./pages/BatchDetail.jsx"),
  templates: () => import("./pages/Templates.jsx"),
  review: () => import("./pages/Review.jsx"),
  models: () => import("./pages/Models.jsx"),
  exports: () => import("./pages/Exports.jsx"),
  settings: () => import("./pages/Settings.jsx"),
  operations: () => import("./pages/Operations.jsx"),
  intelligence: () => import("./pages/Intelligence.jsx"),
  uaipOperations: () => import("./pages/UAIPOperations.jsx"),
  uaip: () => import("./pages/UAIPControlPlane.jsx"),
};
const Dashboard = lazy(pageLoaders.dashboard);
const Projects = lazy(pageLoaders.projects);
const Batches = lazy(pageLoaders.batches);
const BatchDetail = lazy(pageLoaders.batchDetail);
const Templates = lazy(pageLoaders.templates);
const Review = lazy(pageLoaders.review);
const Models = lazy(pageLoaders.models);
const Exports = lazy(pageLoaders.exports);
const Settings = lazy(pageLoaders.settings);
const Operations = lazy(pageLoaders.operations);
const Intelligence = lazy(pageLoaders.intelligence);
const UAIPOperations = lazy(pageLoaders.uaipOperations);
const UAIPControlPlane = lazy(pageLoaders.uaip);
const navPrefetch = {
  "trimmer-overview": "dashboard", "trimmer-projects": "projects",
  "trimmer-batches": "batches", "trimmer-templates": "templates",
  "trimmer-review": "review", "trimmer-exports": "exports",
  "trimmer-models": "models", "trimmer-intelligence": "intelligence",
  "trimmer-uaip": "uaip", "trimmer-uaip-ops": "uaipOperations",
  "trimmer-operations": "operations", "trimmer-settings": "settings",
};

/** Tangkap error tampilan agar halaman tidak menjadi kosong; tampilkan pesan + tombol muat ulang. */
class PageBoundary extends Component {
  constructor(props) { super(props); this.state = { error: null }; }
  static getDerivedStateFromError(error) { return { error }; }
  componentDidCatch(error, info) { console.error("Kesalahan halaman:", error, info?.componentStack); }
  componentDidUpdate(prev) { if (prev.routeKey !== this.props.routeKey && this.state.error) this.setState({ error: null }); }
  render() {
    if (!this.state.error) return this.props.children;
    return (
      <div className="page">
        <h1>Halaman gagal ditampilkan</h1>
        <div className="notice notice-err">
          <b>{String(this.state.error?.message || this.state.error)}</b>
          <span className="small">Kirim pesan ini ke pengembang bila masalah berulang. Data Anda tidak hilang.</span>
        </div>
        <div className="row">
          <button className="btn btn-primary" onClick={() => window.location.reload()}>Muat ulang halaman</button>
          <a className="btn" href="#/">Ke Dashboard</a>
        </div>
      </div>
    );
  }
}


/** Detect a backend outage/restart and refresh active data without discarding
 * unsaved UI state. A changed backend release identity triggers a full reload. */
function BackendRecoveryWatch() {
  useEffect(() => {
    let unavailable = false;
    let inFlight = false;
    let disposed = false;
    const probe = async () => {
      if (disposed || inFlight) return;
      inFlight = true;
      try {
        const healthSignal = typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function"
          ? AbortSignal.timeout(5000) : undefined;
        const response = await fetch("/api/live", { cache: "no-store", headers: { "Cache-Control": "no-cache" }, ...(healthSignal ? { signal: healthSignal } : {}) });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const payload = await response.json();
        if (payload?.status !== "ok") throw new Error("Backend health is not ready");
        const expectedVersion = String(window.DVP_APP_VERSION || "");
        const expectedRevision = String(window.DVP_RECOVERY_REVISION || "");
        const backendVersion = String(payload.version || "");
        const backendRevision = String(payload.recovery_revision || "");
        const releaseMismatch = (expectedVersion && backendVersion && expectedVersion !== backendVersion)
          || (expectedRevision && backendRevision && expectedRevision !== backendRevision);
        if (releaseMismatch) {
          const releaseMarker = `${backendVersion}:${backendRevision}`;
          const url = new URL(window.location.href);
          if (url.searchParams.get("dvp_release") !== releaseMarker) {
            url.searchParams.set("dvp_release", releaseMarker);
            window.location.replace(url.toString());
          } else {
            console.warn("DVP frontend/backend release identity mismatch after cache-busted reload.");
          }
          return;
        }
        if (unavailable) {
          unavailable = false;
          window.dispatchEvent(new CustomEvent("dvp:backend-recovered", {
            detail: { version: backendVersion, recovery_revision: payload.recovery_revision || "" },
          }));
        }
      } catch {
        unavailable = true;
      } finally {
        inFlight = false;
      }
    };
    const restore = () => {
      if (typeof document === "undefined" || !document.hidden) void probe();
    };
    void probe();
    const timer = window.setInterval(() => { if (!document.hidden) void probe(); }, 30000);
    document.addEventListener("visibilitychange", restore);
    window.addEventListener("focus", restore);
    window.addEventListener("pageshow", restore);
    window.addEventListener("online", restore);
    return () => {
      disposed = true;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", restore);
      window.removeEventListener("focus", restore);
      window.removeEventListener("pageshow", restore);
      window.removeEventListener("online", restore);
    };
  }, []);
  return null;
}

export default function App() {
  const route = useHashRoute();
  useEffect(() => {
    const warmed = new Set();
    const prefetch = (event) => {
      const link = event.target?.closest?.('[data-nav-key]');
      if (!link || (event.type === 'pointerover' && link.contains(event.relatedTarget))) return;
      const pageKey = navPrefetch[link.getAttribute('data-nav-key') || ''];
      if (!pageKey || !pageLoaders[pageKey] || warmed.has(pageKey)) return;
      warmed.add(pageKey);
      void pageLoaders[pageKey]().catch(() => warmed.delete(pageKey));
    };
    // Hover/focus prefetch gives immediate feedback for the next destination.
    document.addEventListener('pointerover', prefetch, true);
    document.addEventListener('pointerdown', prefetch, true);
    document.addEventListener('focusin', prefetch, true);

    // Warm the small local module chunks during browser idle time. This downloads
    // code only (does not mount pages or fire their API requests), so navigation
    // is not held by a first-click chunk fetch and startup remains responsive.
    let disposed = false;
    const warmKeys = Object.keys(pageLoaders).filter((key) => !['dashboard', 'batchDetail'].includes(key));
    let cursor = 0;
    const warmNext = async () => {
      if (disposed || cursor >= warmKeys.length) return;
      const batch = warmKeys.slice(cursor, cursor + 2);
      cursor += batch.length;
      await Promise.all(batch.map(async (key) => {
        if (warmed.has(key)) return;
        warmed.add(key);
        try { await pageLoaders[key](); }
        catch { warmed.delete(key); }
      }));
      if (!disposed && cursor < warmKeys.length) window.setTimeout(warmNext, 180);
    };
    const startWarm = () => { if (!disposed) void warmNext(); };
    const idleHandle = typeof window.requestIdleCallback === 'function'
      ? window.requestIdleCallback(startWarm, { timeout: 2500 })
      : window.setTimeout(startWarm, 1400);
    return () => {
      disposed = true;
      if (typeof window.cancelIdleCallback === 'function' && typeof idleHandle === 'number') window.cancelIdleCallback(idleHandle);
      else window.clearTimeout(idleHandle);
      document.removeEventListener('pointerover', prefetch, true);
      document.removeEventListener('pointerdown', prefetch, true);
      document.removeEventListener('focusin', prefetch, true);
    };
  }, []);
  const [section, id] = route.parts;
  let page;
  switch (section) {
    case undefined: page = <Dashboard />; break;
    case "projects": page = <Projects projectId={id ? Number(id) : null} />; break;
    case "batches": page = id ? <BatchDetail batchId={Number(id)} /> : <Batches query={route.query} />; break;
    case "templates": page = <Templates />; break;
    case "review": page = <Review batchId={id ? Number(id) : null} query={route.query} />; break;
    case "models": page = <Models />; break;
    case "exports": page = <Exports />; break;
    case "settings": page = <Settings />; break;
    case "operations": page = <Operations />; break;
    case "intelligence": page = <Intelligence query={route.query} />; break;
    case "uaip-ops": page = <UAIPOperations />; break;
    case "uaip": page = <UAIPControlPlane />; break;
    case "cinematic": page = <Review batchId={null} query={{}} />; break; // bookmark lama diarahkan ke workspace Review/Trimmer
    default: page = <div className="page"><h1>Halaman tidak ditemukan</h1><div className="notice notice-warn"><b>Alamat halaman tidak dikenali.</b><span>Gunakan navigasi aplikasi untuk membuka bagian yang tersedia. Tautan jangkar di dalam halaman tidak diperlakukan sebagai rute baru.</span></div><div className="row"><a className="btn btn-primary" href="#/">Kembali ke Dashboard</a><a className="btn" href="#/models">Buka AI Studio</a></div></div>;
  }
  const sectionTitles = {
    "": "AI Trimmer · Dashboard", projects: "AI Trimmer · Proyek", batches: "AI Trimmer · Batch processing",
    templates: "AI Trimmer · Template pemantauan", review: "AI Trimmer · Review & editing",
    models: "AI Trimmer · AI Studio", exports: "AI Trimmer · Riwayat ekspor",
    settings: "AI Trimmer · Pengaturan", operations: "AI Trimmer · Pusat Operasi",
    "uaip-ops": "Maintenance 24/7", intelligence: "Transport Intelligence", uaip: "UAIP Rev133 · Global Control Plane", cinematic: "AI Trimmer · Editing Otomatis",
  };

  return (
    <UIProvider>
      <BackendRecoveryWatch />
      <PlatformShell activePlatform="trimmer" current={section || ""}
        title={sectionTitles[section || ""] || "AI Trimmer"} contentMode="default">
        <div className="trimmer-workspace-content" data-workspace="trimmer">
          <div className="dvp-trimmer-route" data-trimmer-route={section || "dashboard"}>
            <Suspense fallback={<div className="page dvp-module-loading" role="status"><div className="dvp-loading-pulse" /><h2>Menyiapkan modul…</h2><p className="muted">Workspace tetap aktif; data modul sebelumnya tidak dihapus.</p></div>}>
            <PageBoundary routeKey={route.path}>{page}</PageBoundary>
          </Suspense>
          </div>
        </div>
      </PlatformShell>
    </UIProvider>
  );
}
