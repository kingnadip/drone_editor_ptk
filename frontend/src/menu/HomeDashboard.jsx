import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import packageMeta from "../../package.json";
import {
  Activity, AlertCircle, ArrowRight, ArrowUpRight, CheckCircle2,
  Clapperboard, CloudDownload, Database, Download, Film, FolderKanban,
  Gauge, Layers3, PlayCircle, RefreshCw, ScanSearch, Server, Settings2,
  ShieldCheck, Sparkles, TrafficCone, Video, Workflow,
} from "lucide-react";
import PlatformShell from "../shared/PlatformShell.jsx";
import Modal from "../shared/Modal";
import DailyMonitoring from "../shared/DailyMonitoring.jsx";

const STATUS_ENDPOINTS = [
  ["core", "/api/health", 12000],
  ["downloader", "/api/downloader/health", 18000],
  ["analysis", "/api/analysis/health", 22000],
  ["intelligence", "/api/intelligence/health", 22000],
  ["youtube", "/api/sources/youtube/health", 18000],
  ["inventory", "/api/sources/youtube/summary", 10000],
];

const MODULES = [
  {
    number: "01", code: "INGEST", title: "Manajemen sumber",
    description: "Kelola Streams/live, playlist, arsip historis, dan inventaris video pantauan.",
    meta: "Inventaris · Discovery · Jadwal", href: "/sources/", action: "Kelola sumber",
    Icon: Database, tone: "blue",
  },
  {
    number: "02", code: "DOWNLOAD", title: "Drone Video Downloader",
    description: "Parse laporan WhatsApp, validasi URL, kelola batch, dan pantau unduhan.",
    meta: "Laporan · Batch · Riwayat", href: "/downloader/", action: "Buka downloader",
    Icon: Download, tone: "green",
  },
  {
    number: "03", code: "AI ANALYSIS", title: "AI Analysis",
    description: "Analisis visual, deteksi objek, pola temporal, timeline, dan bukti frame.",
    meta: "Object Detection · Pattern · Reports", href: "/analysis/", action: "Lihat analisis",
    Icon: ScanSearch, tone: "gold",
  },
  {
    number: "04", code: "AI EDITING", title: "AI Trimmer",
    description: "Review kandidat, pilih momen, atur timeline, dan potong video untuk produksi.",
    meta: "Timeline · Review · Export", href: "/trimmer/", action: "Mulai editing",
    Icon: Clapperboard, tone: "blue",
  },
  {
    number: "05", code: "FINISHING", title: "Drone Video Compiler",
    description: "Gabungkan klip, overlay, teks, gambar, dan musik ke dalam timeline multi-track.",
    meta: "Multi-track · Render · MP4", href: "/compiler/", action: "Buka compiler",
    Icon: Film, tone: "green",
  },
  {
    number: "06", code: "INTELLIGENCE", title: "AI Transport Intelligence",
    description: "Verifikasi metadata, kalibrasi kamera, deteksi kendaraan, dan estimasi antrean.",
    meta: "Metadata · Tracking · Queue", href: "/trimmer/#/intelligence", action: "Buka intelligence",
    Icon: TrafficCone, tone: "gold",
  },
];

const WORKFLOW = [
  [Database, "Source inventory", "Streams/live · Playlist · Arsip"],
  [CloudDownload, "Download & metadata", "yt-dlp · Riwayat · File media"],
  [ScanSearch, "AI Analysis", "YOLO/ONNX · Pola objek · Frame"],
  [Clapperboard, "AI Trimmer & review", "Kandidat · Timeline · Editing"],
  [Film, "Export & compile", "Quality check · Render · Arsip"],
];

async function getJson(url, timeoutMs = 12000) {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(url, {
      cache: "no-store",
      headers: { Accept: "application/json" },
      signal: controller.signal,
    });
    if (!response.ok) {
      let detail = "";
      try { detail = (await response.json())?.detail || ""; } catch { /* non-JSON error */ }
      throw new Error(detail || `HTTP ${response.status} · ${url}`);
    }
    return await response.json();
  } catch (error) {
    // Chromium may report the timeout as the opaque text
    // "signal is aborted without reason" instead of AbortError.
    if (controller.signal.aborted || error?.name === "AbortError") {
      throw new Error(`Pemeriksaan ${url} melewati batas ${Math.round(timeoutMs / 1000)} detik; status sebelumnya dipertahankan.`);
    }
    throw error;
  } finally {
    window.clearTimeout(timer);
  }
}

function isTransientProbeError(value) {
  const text = String(value || "").toLowerCase();
  return ["melewati batas", "timed out", "timeout", "aborted", "failed to fetch", "networkerror", "koneksi ditolak", "connection refused"].some((part) => text.includes(part));
}

function getServiceRows(snapshot) {
  const core = snapshot.core || {};
  const dl = snapshot.downloader || {};
  const analysis = snapshot.analysis || {};
  const intelligence = snapshot.intelligence || {};
  const youtube = snapshot.youtube || {};
  const errors = snapshot.errors || {};
  const backendOk = core.status === "ok";
  const ffmpegOk = Boolean(core.ffmpeg ?? dl.ffmpeg);
  const ytdlpOk = Boolean(dl.yt_dlp_version);
  const youtubeReady = Boolean(youtube.yt_dlp_version || youtube.javascript_runtime_ready || youtube.youtubei_bridge_ready);
  const versionMismatch = core.version && packageMeta.version && String(core.version) !== String(packageMeta.version);
  const staleDetail = (key) => errors[key] ? `Pemeriksaan terbaru tertunda; status terakhir tetap dipakai. ${errors[key]}` : "";

  return [
    {
      key: "platform", title: "Platform API", Icon: Server,
      state: errors.core && core.status === "ok" ? "warn" : versionMismatch ? "warn" : backendOk ? "ok" : "error",
      label: errors.core && backendOk ? "Status terakhir" : versionMismatch ? "Versi backend lama" : backendOk ? "Terhubung" : "Tidak terhubung",
      detail: errors.core && backendOk ? staleDetail("core") : versionMismatch ? `API v${core.version} aktif, tetapi paket frontend mengharapkan v${packageMeta.version}. Periksa proses backend lama.` : backendOk ? `API v${core.version || "aktif"} · ${core.mode || "runtime memuat"}` : (errors.core || "Endpoint /api/health gagal"),
    },
    {
      key: "downloader", title: "Downloader", Icon: Download,
      state: errors.downloader && (snapshot.downloader || (backendOk && isTransientProbeError(errors.downloader))) ? "warn" : dl.status === "ok" ? (ffmpegOk && ytdlpOk ? "ok" : "warn") : "error",
      label: errors.downloader && snapshot.downloader ? "Status terakhir" : errors.downloader && backendOk && isTransientProbeError(errors.downloader) ? "Pemeriksaan tertunda" : dl.status === "ok" ? "API aktif" : "Gagal",
      detail: errors.downloader && snapshot.downloader ? staleDetail("downloader") : errors.downloader && backendOk && isTransientProbeError(errors.downloader) ? `API utama terhubung; health-check Downloader tertunda. ${errors.downloader}` : dl.status === "ok" ? `FFmpeg ${ffmpegOk ? "siap" : "periksa"} · yt-dlp ${dl.yt_dlp_version || "belum terdeteksi"}` : (errors.downloader || "Endpoint downloader gagal"),
    },
    {
      key: "analysis", title: "AI Analysis", Icon: ScanSearch,
      state: errors.analysis && (snapshot.analysis || (backendOk && isTransientProbeError(errors.analysis))) ? "warn" : analysis.module ? "ok" : "error",
      label: errors.analysis && snapshot.analysis ? "Status terakhir" : errors.analysis && backendOk && isTransientProbeError(errors.analysis) ? "Pemeriksaan tertunda" : analysis.module ? (analysis.worker?.running ? "Worker aktif" : "API aktif") : "Gagal",
      detail: errors.analysis && snapshot.analysis ? staleDetail("analysis") : errors.analysis && backendOk && isTransientProbeError(errors.analysis) ? `API utama terhubung; status worker/detektor belum terverifikasi. ${errors.analysis}` : analysis.module ? (analysis.worker?.running ? "Antrean AI sedang diproses" : "API siap · worker dapat dijalankan") : (errors.analysis || "Endpoint AI Analysis gagal"),
    },
    {
      key: "intelligence", title: "Transport Intelligence", Icon: TrafficCone,
      state: errors.intelligence && (snapshot.intelligence || (backendOk && isTransientProbeError(errors.intelligence))) ? "warn" : intelligence.api_ready ? (intelligence.detector_ready ? "ok" : "warn") : "error",
      label: errors.intelligence && snapshot.intelligence ? "Status terakhir" : errors.intelligence && backendOk && isTransientProbeError(errors.intelligence) ? "Pemeriksaan tertunda" : intelligence.api_ready ? (intelligence.detector_ready ? "Detektor siap" : "API + fallback") : "Gagal",
      detail: errors.intelligence && snapshot.intelligence ? staleDetail("intelligence") : errors.intelligence && backendOk && isTransientProbeError(errors.intelligence) ? `API utama terhubung; pemeriksaan detektor tertunda. ${errors.intelligence}` : intelligence.api_ready ? (intelligence.message || "Endpoint Transport Intelligence aktif") : (errors.intelligence || "Endpoint Transport Intelligence gagal"),
    },
    {
      key: "youtube", title: "YouTube Source Connector", Icon: Database,
      state: errors.youtube && (snapshot.youtube || (backendOk && isTransientProbeError(errors.youtube))) ? "warn" : youtubeReady ? "ok" : snapshot.youtube ? "warn" : "error",
      label: errors.youtube && snapshot.youtube ? "Status terakhir" : errors.youtube && backendOk && isTransientProbeError(errors.youtube) ? "Pemeriksaan tertunda" : snapshot.youtube ? (youtubeReady ? "Komponen siap" : "API merespons") : "Gagal",
      detail: errors.youtube && snapshot.youtube ? staleDetail("youtube") : errors.youtube && backendOk && isTransientProbeError(errors.youtube) ? `API utama terhubung; pemeriksaan runtime YouTube tertunda. ${errors.youtube}` : snapshot.youtube ? `yt-dlp ${youtube.yt_dlp_version || "belum ada"} · JS ${youtube.javascript_runtime_ready ? "siap" : "belum ada"} · bridge ${youtube.youtubei_bridge_ready ? "siap" : "opsional"}` : (errors.youtube || "Endpoint YouTube connector gagal"),
    },
  ];
}

function MetricCard({ label, value, detail, Icon, tone = "blue", state }) {
  return (
    <article className={`home-metric home-metric-${tone}`}>
      <div className="home-metric-top"><span>{label}</span><span className="home-metric-icon"><Icon size={19} strokeWidth={1.9} /></span></div>
      <div className="home-metric-value" data-state={state || undefined}>{value}</div>
      <p>{detail}</p>
    </article>
  );
}

export default function HomeDashboard() {
  const [snapshot, setSnapshot] = useState({});
  const [recent, setRecent] = useState([]);
  const [recentCount, setRecentCount] = useState(null);
  const [recentError, setRecentError] = useState("");
  const [lastChecked, setLastChecked] = useState(null);
  const [statusDialogOpen, setStatusDialogOpen] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const statusInFlight = useRef(false);
  const recentInFlight = useRef(false);

  const refreshStatus = useCallback(async () => {
    if (statusInFlight.current) return;
    statusInFlight.current = true;
    try {
      const results = await Promise.allSettled(STATUS_ENDPOINTS.map(([, url, timeout]) => getJson(url, timeout)));
      const fresh = {};
      const errors = {};
      STATUS_ENDPOINTS.forEach(([key], index) => {
        if (results[index].status === "fulfilled") fresh[key] = results[index].value;
        else errors[key] = results[index].reason?.message || "Layanan tidak merespons";
      });
      // Never replace a valid last-known response with null just because a
      // health probe timed out during CPU/RAM pressure or network recovery.
      setSnapshot((current) => {
        const next = { ...current, ...fresh, errors };
        return next;
      });
      setLastChecked(new Date());
    } finally {
      statusInFlight.current = false;
    }
  }, []);

  const refreshRecent = useCallback(async () => {
    if (recentInFlight.current) return;
    recentInFlight.current = true;
    try {
      const items = await getJson("/api/integration/downloads", 18000);
      if (!Array.isArray(items)) throw new Error("Format riwayat unduhan dari backend tidak sesuai");
      const total = items.reduce((sum, batch) => sum + Number(batch?.available || 0), 0);
      setRecent(items.slice(0, 5));
      setRecentCount(total);
      setRecentError("");
    } catch (error) {
      setRecentError(error?.message || "Aktivitas belum dapat dimuat; daftar terakhir dipertahankan.");
    } finally {
      recentInFlight.current = false;
    }
  }, []);

  const refreshAll = useCallback(async () => {
    setRefreshing(true);
    try { await Promise.allSettled([refreshStatus(), refreshRecent()]); }
    finally { setRefreshing(false); }
  }, [refreshStatus, refreshRecent]);

  useEffect(() => {
    // Dashboard telemetry is a 30-second snapshot, not a live heartbeat.
    // Focus/online events force one fresh projection; single-flight guards prevent duplicates.
    let refreshInFlight = false;
    let lastRefreshAt = 0;
    const refreshVisible = (force = false) => {
      if (refreshInFlight || (!force && Date.now() - lastRefreshAt < 30000)) return;
      refreshInFlight = true;
      lastRefreshAt = Date.now();
      Promise.allSettled([refreshStatus(), refreshRecent()]).finally(() => { refreshInFlight = false; });
    };
    const onRestore = () => { if (!document.hidden) refreshVisible(true); };
    void refreshVisible(true);
    const timer = window.setInterval(() => refreshVisible(false), 30000);
    document.addEventListener('visibilitychange', onRestore);
    window.addEventListener('focus', onRestore);
    window.addEventListener('pageshow', onRestore);
    window.addEventListener('online', onRestore);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onRestore);
      window.removeEventListener('focus', onRestore);
      window.removeEventListener('pageshow', onRestore);
      window.removeEventListener('online', onRestore);
    };
  }, [refreshStatus, refreshRecent]);

  const serviceRows = useMemo(() => getServiceRows(snapshot), [snapshot]);
  const core = snapshot.core || null;
  const downloader = snapshot.downloader || {};
  const inventory = snapshot.inventory || {};
  const backendOnline = core?.status === "ok";
  const ffmpegOk = Boolean(core?.ffmpeg ?? downloader.ffmpeg);
  const ytdlpOk = Boolean(downloader.yt_dlp_version);
  const runtimeReady = Boolean(snapshot.downloader) && ffmpegOk && ytdlpOk;
  const connectionCount = serviceRows.filter((service) => service.state === "ok").length;
  const sourceCount = Number.isFinite(Number(inventory.sources_count)) ? Number(inventory.sources_count) : null;

  return (
    <PlatformShell
      activePlatform="home"
      current="home"
      title="Ringkasan"
      health={core}
      backendOnline={core ? backendOnline : null}
      actions={(
        <button type="button" className="dvp-module-header-action" onClick={refreshAll} disabled={refreshing}>
          <RefreshCw size={15} className={refreshing ? "spin" : ""} />
          {refreshing ? "Memperbarui…" : "Perbarui status"}
        </button>
      )}
    >
      <div className="home-dashboard">
        <section className="home-hero" aria-labelledby="home-title">
          <div className="home-hero-copy">
            <div className="home-overline"><Sparkles size={14} /> WORKSPACE CONTROL CENTER</div>
            <h2 id="home-title">Seluruh alur video drone, dalam satu kendali.</h2>
            <p>Kelola sumber, unduhan, analisis AI, editing, dan produksi video dari satu workspace yang terintegrasi.</p>
            <div className="home-hero-actions">
              <a className="home-action-primary" href="/sources/"><Database size={16} /> Tambah sumber <ArrowUpRight size={15} /></a>
              <a className="home-action-secondary" href="/downloader/"><Download size={16} /> Mulai unduhan <ArrowRight size={15} /></a>
            </div>
          </div>
          <div className="home-hero-status">
            <div className="home-orbit home-orbit-one" aria-hidden="true" />
            <div className="home-orbit home-orbit-two" aria-hidden="true" />
            <div className={`home-system-indicator ${backendOnline ? "is-online" : "is-checking"}`}>
              {backendOnline ? <CheckCircle2 size={18} /> : <Activity size={18} />}
              <span>{backendOnline ? "Layanan lokal aktif" : "Status layanan belum diperbarui"}</span>
            </div>
            <div className="home-hero-status-number">{connectionCount}<span>/5</span></div>
            <div className="home-hero-status-label">layanan utama merespons</div>
            <button type="button" className="home-status-link" onClick={() => setStatusDialogOpen(true)}>
              Lihat diagnostik <ArrowUpRight size={14} />
            </button>
            <div className="home-hero-foot"><ShieldCheck size={13} /> Aset visual tersimpan lokal</div>
          </div>
        </section>

        <section className="home-metrics" aria-label="Ringkasan sistem">
          <MetricCard label="API lokal" value={backendOnline ? "Siap" : "Status tertunda"} detail={core ? `API ${core.version || "aktif"} · ${core.mode === "cuda" ? "GPU" : core.mode === "cpu" ? "CPU" : "runtime memuat"}` : "Menunggu snapshot layanan"} Icon={Server} tone="blue" state={backendOnline ? "ok" : "pending"} />
          <MetricCard label="Video tersedia" value={recentCount == null ? "—" : recentCount.toLocaleString("id-ID")} detail={recentCount == null ? (recentError || "Menunggu inventaris unduhan") : `${recent.length} batch terbaru diperiksa`} Icon={Video} tone="green" />
          <MetricCard label="Metadata YouTube" value={inventory.video_count == null ? "—" : Number(inventory.video_count).toLocaleString("id-ID")} detail={sourceCount == null ? (snapshot.errors?.inventory || "Ringkasan inventaris belum tersedia") : `${sourceCount.toLocaleString("id-ID")} sumber tersimpan · ringkasan read-only`} Icon={Database} tone="gold" />
          <MetricCard label="Runtime video" value={snapshot.downloader ? (runtimeReady ? "Siap" : "Periksa") : "—"} detail={snapshot.downloader ? `FFmpeg ${ffmpegOk ? "OK" : "belum ada"} · ${ytdlpOk ? `yt-dlp ${downloader.yt_dlp_version}` : "yt-dlp belum terdeteksi"}` : (snapshot.errors?.downloader || "Memeriksa runtime")} Icon={Gauge} tone="blue" state={runtimeReady ? "ok" : snapshot.downloader ? "warn" : "pending"} />
        </section>

        <DailyMonitoring />

        <section className="home-section" aria-labelledby="home-services-title">
          <div className="home-section-heading">
            <div><div className="home-section-kicker">LIVE INTEGRATION</div><h2 id="home-services-title">Koneksi layanan backend</h2><p>Status berasal dari endpoint aktual; kesiapan API dan kesiapan model AI ditampilkan terpisah.</p></div>
            <span className="home-last-checked">{lastChecked ? `Diperiksa ${lastChecked.toLocaleTimeString("id-ID")}` : "Menunggu pemeriksaan"}</span>
          </div>
          <div className="home-service-grid" aria-live="polite">
            {serviceRows.map(({ key, title, Icon, state, label, detail }) => (
              <article className={`home-service-card is-${state}`} key={key}>
                <span className="home-service-icon"><Icon size={18} strokeWidth={1.85} /></span>
                <div className="home-service-copy"><b>{title}</b><span>{detail}</span></div>
                <span className={`home-service-state is-${state}`}><i />{label}</span>
              </article>
            ))}
          </div>
        </section>

        <section className="home-section" aria-labelledby="home-modules-title">
          <div className="home-section-heading">
            <div><div className="home-section-kicker">PRODUCTION WORKSPACE</div><h2 id="home-modules-title">Modul platform</h2><p>Pilih modul sesuai tahap pekerjaan yang ingin dilanjutkan.</p></div>
            <span className="home-section-count">06 modul</span>
          </div>
          <div className="home-module-grid">
            {MODULES.map(({ number, code, title, description, meta, href, action, Icon, tone }) => (
              <a className={`home-module-card tone-${tone}`} href={href} key={number}>
                <div className="home-module-top"><span className="home-module-icon"><Icon size={21} strokeWidth={1.8} /></span><span className="home-module-code">{number} / {code}</span></div>
                <h3>{title}</h3><p>{description}</p>
                <div className="home-module-foot"><span>{meta}</span><b>{action}<ArrowUpRight size={14} /></b></div>
              </a>
            ))}
          </div>
        </section>

        <section className="home-lower-grid">
          <article className="home-panel home-workflow">
            <div className="home-panel-heading"><div><div className="home-section-kicker">PROCESS FLOW</div><h2>Alur produksi</h2><p>Urutan umum dari sumber hingga master video.</p></div><Workflow size={19} /></div>
            <ol className="home-workflow-list">
              {WORKFLOW.map(([Icon, title, detail], index) => (
                <li key={title}><span className="home-workflow-index">{String(index + 1).padStart(2, "0")}</span><span className="home-workflow-icon"><Icon size={16} /></span><span className="home-workflow-copy"><b>{title}</b><small>{detail}</small></span>{index < WORKFLOW.length - 1 && <ArrowRight className="home-workflow-arrow" size={15} />}</li>
              ))}
            </ol>
          </article>
          <article className="home-panel home-recent">
            <div className="home-panel-heading"><div><div className="home-section-kicker">RECENT ACTIVITY</div><h2>Aktivitas unduhan terbaru</h2><p>Batch yang baru masuk ke workspace.</p></div><a href="/downloader/#download-history">Lihat semua <ArrowUpRight size={14} /></a></div>
            {recentError ? <div className="home-empty"><AlertCircle size={20} /><b>Aktivitas belum dapat dimuat</b><span>{recentError}</span><button type="button" onClick={refreshRecent}>Coba lagi</button></div> : recent.length ? (
              <div className="home-recent-list">
                {recent.map((batch, index) => {
                  const videos = Array.isArray(batch?.videos) ? batch.videos : [];
                  const locations = [...new Set(videos.map((video) => video?.fields?.location_name || video?.fields?.location).filter(Boolean))].slice(0, 3).join(", ");
                  const when = batch?.created_at ? new Date(batch.created_at).toLocaleString("id-ID") : "Tanggal tidak tersedia";
                  return <div className="home-recent-row" key={batch.id || `${when}-${index}`}>
                    <span className="home-recent-icon"><FolderKanban size={17} /></span>
                    <span className="home-recent-copy"><b>{when}</b><small>{locations || batch.report_date || "Laporan tanpa lokasi"}</small></span>
                    {Number(batch?.available || 0) > 0 ? <a href={`/trimmer/#/batches?import=${encodeURIComponent(batch.id)}`}>Proses {Number(batch.available)} video <ArrowRight size={13} /></a> : <span className="home-recent-muted">Belum ada file siap</span>}
                  </div>;
                })}
              </div>
            ) : <div className="home-empty"><PlayCircle size={22} /><b>Belum ada aktivitas unduhan</b><span>Batch dan file yang berhasil masuk akan muncul di sini.</span><a href="/downloader/">Buka Downloader <ArrowRight size={14} /></a></div>}
          </article>
        </section>
        <footer className="home-footer"><span>Drone Video Platform <i>·</i> Modern Enterprise Workspace</span><span>Visual assets local-first <i>·</i> AI & backend services follow their own runtime</span></footer>
      </div>

      <Modal
        open={statusDialogOpen}
        title="Diagnostik komponen platform"
        onClose={() => setStatusDialogOpen(false)}
        wide
        footer={(
          <>
            <button type="button" className="btn btn-secondary" onClick={refreshAll} disabled={refreshing}><RefreshCw size={14} className={refreshing ? "spin" : ""} /> {refreshing ? "Memeriksa…" : "Perbarui status"}</button>
            <button type="button" className="btn btn-primary" onClick={() => setStatusDialogOpen(false)}>Tutup</button>
          </>
        )}
      >
        <div className="home-diagnostic-summary"><span className={backendOnline ? "is-ok" : "is-pending"}>{backendOnline ? <CheckCircle2 size={17} /> : <Activity size={17} />}</span><div><b>{backendOnline ? "Layanan lokal siap" : "Menunggu pembaruan status layanan"}</b><small>{connectionCount} dari 5 komponen utama berstatus siap.</small></div></div>
        <div className="home-diagnostic-list">
          {serviceRows.map(({ key, title, Icon, state, label, detail }) => <div className="home-diagnostic-row" key={key}><span className="home-diagnostic-icon"><Icon size={17} /></span><span><b>{title}</b><small>{detail}</small></span><em className={`is-${state}`}>{label}</em></div>)}
        </div>
        <p className="home-diagnostic-note">Status API menunjukkan keterhubungan modul, bukan jaminan bahwa semua model AI telah selesai dimuat. Transport Intelligence dapat menggunakan fallback analisis visual saat detektor neural belum siap. Konektor YouTube dan layanan eksternal bisnis mengikuti ketersediaan jaringan masing-masing.</p>
      </Modal>
    </PlatformShell>
  );
}
