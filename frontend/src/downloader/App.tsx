import { AlertCircle, Settings2, X } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import BatchSummary from "./components/BatchSummary";
import DownloadQueue from "./components/DownloadQueue";
import DownloadHistory from "./components/DownloadHistory";
import DownloadSettings from "./components/DownloadSettings";
import LocalFolderBrowser from "./components/LocalFolderBrowser";
import PreviewTable from "./components/PreviewTable";
import ReportInput from "./components/ReportInput";
import SettingsPanel from "./components/SettingsPanel";
import { api, type ReportVideoJob } from "./services/api";
import PlatformShell from "../shared/PlatformShell.jsx";
import { BatchSocket, type SocketState } from "./services/websocket";
import type { Batch, DownloadOptions, Entry, Health, WsMessage } from "./types";

const LS_KEY = "byd-state-v2";

interface Saved {
  text?: string;
  outputDir?: string | null;
  options?: DownloadOptions;
  batchId?: string | null;
}

function loadSaved(): Saved {
  try {
    const value = JSON.parse(localStorage.getItem(LS_KEY) ?? "{}") as Saved;
    // Report text is intentionally never restored; every new visit starts with
    // a blank WhatsApp parser. Preserve only output folder/options/batch state.
    return { outputDir: value.outputDir, options: value.options, batchId: value.batchId };
  } catch {
    return {};
  }
}

function save(s: Saved) {
  const merged = { ...loadSaved(), ...s };
  try { localStorage.setItem(LS_KEY, JSON.stringify(merged)); } catch { /* penyimpanan browser tidak tersedia */ }
  // Local SQLite preference storage is the durable source across browser-profile resets;
  // localStorage remains a fast offline fallback.
  fetch('/api/v2/preferences/downloader',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(merged)}).catch(()=>{});
}

const DEFAULT_OPTIONS: DownloadOptions = {
  quality: 1080,
  parallel: 3,
  conflict_behavior: "rename",
};

export default function App() {
  const saved = useRef(loadSaved()).current;

  const [health, setHealth] = useState<Health | null>(null);
  const [backendOnline, setBackendOnline] = useState<boolean | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [toast, setToast] = useState<string | null>(null);

  const [text, setText] = useState("");
  const [parsing, setParsing] = useState(false);
  const [entries, setEntries] = useState<Entry[]>([]);
  const [globalWarnings, setGlobalWarnings] = useState<string[]>([]);
  const [reportDate, setReportDate] = useState<string | null>(null);
  const [parsedOnce, setParsedOnce] = useState(false);
  const [reportRightsConfirmed, setReportRightsConfirmed] = useState(false);
  const [reportMaxChannelPlaylists, setReportMaxChannelPlaylists] = useState(1000);
  const [intakeResult, setIntakeResult] = useState<{ added: number; duplicates: number; metadata_jobs_queued: number; source_discovery_queued?: number; one_shot_queued?: number; one_shot_waiting_rights?: number; one_shot_duplicates?: number; one_shot_job_ids?: string[]; metadata_status: string; message: string; sources: Array<{ source_id?: string; scope?: string; label?: string; source_url?: string }> } | null>(null);
  const [reportVideoJobs, setReportVideoJobs] = useState<ReportVideoJob[]>([]);
  const [reportJobRefresh, setReportJobRefresh] = useState(0);
  const [refreshing, setRefreshing] = useState(false);

  const [outputDir, setOutputDir] = useState<string | null>(saved.outputDir ?? null);
  const [options, setOptions] = useState<DownloadOptions>(saved.options ?? DEFAULT_OPTIONS);
  const [starting, setStarting] = useState(false);

  const [batch, setBatch] = useState<Batch | null>(null);
  const [socketState, setSocketState] = useState<SocketState>("closed");
  const [busy, setBusy] = useState(false);
  const socketRef = useRef<BatchSocket | null>(null);

  const showError = (e: unknown) => setToast(e instanceof Error ? e.message : String(e));

  // ---------------------------------------------------------- status sistem
  const refreshHealth = useCallback(async () => {
    try {
      const h = await api.health();
      setHealth(h);
      setBackendOnline(true);
    } catch {
      // Mark the connection stale while preserving the last valid health payload.
      setBackendOnline(false);
    }
  }, []);

  useEffect(() => {
    let active = true;
    let inFlight = false;
    let timer: number | undefined;
    const run = async () => {
      if (!active || inFlight) return;
      inFlight = true;
      try { await refreshHealth(); }
      finally {
        inFlight = false;
        if (active) timer = window.setTimeout(() => { void run(); }, 15000);
      }
    };
    const onRestore = () => {
      if (inFlight) return;
      if (timer !== undefined) window.clearTimeout(timer);
      void run();
    };
    void run();
    document.addEventListener('visibilitychange', onRestore);
    window.addEventListener('focus', onRestore);
    window.addEventListener('pageshow', onRestore);
    window.addEventListener('online', onRestore);
    return () => {
      active = false;
      if (timer !== undefined) window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onRestore);
      window.removeEventListener('focus', onRestore);
      window.removeEventListener('pageshow', onRestore);
      window.removeEventListener('online', onRestore);
    };
  }, [refreshHealth]);

  useEffect(() => save({ outputDir }), [outputDir]);
  useEffect(() => save({ options }), [options]);

  // WhatsApp direct-video jobs are ephemeral (not Source Manager rows). Poll their
  // dedicated endpoint so download/AI gate failures are visible instead of hidden.
  const reportVideoJobKey = (intakeResult?.one_shot_job_ids ?? []).join(",");
  useEffect(() => {
    if (!reportVideoJobKey) {
      setReportVideoJobs([]);
      return;
    }
    let active = true;
    let inFlight = false;
    let finished = false;
    let lastJobFingerprint = "";
    let timer: number | undefined;
    const terminalJobStates = new Set(["awaiting_rights", "rejected_metadata", "rejected_visual",
      "rejected_identification_visual", "failed", "needs_review"]);
    const terminalAnalysisStates = new Set(["completed", "failed", "needs_metadata", "not_queued",
      "skipped_irrelevant", "skipped_duplicate"]);
    const refreshJobs = async () => {
      if (!active || inFlight || finished) return;
      inFlight = true;
      try {
        const result = await api.youtubeReportVideoJobs(reportVideoJobKey.split(",").filter(Boolean));
        if (!active) return;
        const jobs = result.jobs ?? [];
        const fingerprint = jobs.map((job) => [
          job.job_id, job.status, job.stage, job.progress, job.updated_at,
          job.standard_filename, job.analysis_pipeline?.status,
          job.metadata_screening?.canonical_title,
          job.metadata_screening?.monitoring_recognition?.node_name,
          job.metadata_screening?.monitoring_recognition?.event_date,
          job.metadata_screening?.monitoring_recognition?.event_time,
        ].join("|")).join(";");
        const changed = fingerprint !== lastJobFingerprint;
        if (changed) {
          lastJobFingerprint = fingerprint;
          setReportVideoJobs(jobs);
        }
        // Only the independent full-timeline AI Analysis report may populate
        // traffic/weather recommendations in the parser preview. Identification
        // scan results are intentionally never reused for these recommendations.
        if (changed) setEntries((current) => current.map((entry) => {
          const matched = jobs.find((job) => job.video_id && entry.video_id === job.video_id);
          if (!matched) return entry;
          const screening = matched.metadata_screening;
          const recognition = screening?.monitoring_recognition;
          const eligibility = matched.analysis_eligibility;
          // Populate the parsing preview as soon as title/metadata normalization
          // returns. Do not wait for the full traffic-video analysis to complete.
          const identifiedEntry: Entry = {
            ...entry,
            location: recognition?.node_name || eligibility?.location || entry.location,
            date: recognition?.event_date || eligibility?.event_date || entry.date,
            time: recognition?.event_time || eligibility?.event_time || entry.time,
            timezone: recognition?.timezone || entry.timezone,
            traffic: recognition?.traffic_condition || entry.traffic,
            canonical_title: screening?.canonical_title || eligibility?.canonical_title || entry.canonical_title,
            canonical_title_complete: Boolean((screening as Record<string, unknown> | undefined)?.canonical_title_complete
              || (eligibility as Record<string, unknown> | undefined)?.canonical_title_complete),
            recognition_status: recognition?.recognition_status || (screening?.node_identity_accepted ? "identified" : entry.recognition_status),
            monitoring_recognition: recognition ? { ...entry.monitoring_recognition, ...recognition } : entry.monitoring_recognition,
            filename: matched.standard_filename || entry.filename,
          };
          const analysis = matched.analysis_pipeline;
          if (!analysis || analysis.status !== "completed") return identifiedEntry;
          const traffic = analysis.traffic_visual_assessment;
          const weather = analysis.weather_visual_assessment;
          return {
            ...identifiedEntry,
            ai_traffic_recommendation: traffic ? {
              value: traffic.label || "Aktivitas lalu lintas belum cukup bukti",
              evidence_coverage: analysis.vehicle_presence_ratio ?? 0,
              mean_detections_per_frame: analysis.mean_vehicles_per_sample ?? 0,
              basis: traffic.detail || "Hasil analisis visual penuh sepanjang timeline video.",
              requires_operator_confirmation: true,
            } : entry.ai_traffic_recommendation ?? null,
            ai_weather_recommendation: weather ? {
              condition: weather.visibility || "unknown",
              advice: weather.note || "Cue visual hanya indikator pencahayaan/visibilitas, bukan verifikasi cuaca faktual.",
              basis: "Analisis visual penuh sepanjang timeline video; perlu konfirmasi operator.",
              requires_operator_confirmation: true,
            } : entry.ai_weather_recommendation ?? null,
          };
        }));
        const allFinished = jobs.length > 0 && jobs.every((job) =>
          terminalJobStates.has(job.status) ||
          (job.status === "downloaded" && terminalAnalysisStates.has(job.analysis_pipeline?.status || ""))
        );
        finished = allFinished;
      } catch {
        // Keep the parsed report visible and retry without blocking other UI work.
      } finally {
        inFlight = false;
        if (active && !finished) timer = window.setTimeout(() => { void refreshJobs(); }, 4000);
      }
    };
    const onVisibility = () => {
      if (finished) return;
      if (inFlight) return;
      if (timer !== undefined) window.clearTimeout(timer);
      void refreshJobs();
    };
    void refreshJobs();
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('focus', onVisibility);
    window.addEventListener('pageshow', onVisibility);
    window.addEventListener('online', onVisibility);
    return () => {
      active = false;
      if (timer !== undefined) window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibility);
      window.removeEventListener('focus', onVisibility);
      window.removeEventListener('pageshow', onVisibility);
      window.removeEventListener('online', onVisibility);
    };
  }, [reportVideoJobKey, reportJobRefresh]);

  // ---------------------------------------------------------- parsing
  async function handleParse() {
    setParsing(true);
    try {
      const r = await api.parse(text);
      setEntries(r.entries);
      setGlobalWarnings(r.warnings);
      setReportDate(r.report_date);
      setIntakeResult(null);
      setParsedOnce(true);
      // Single-video report URLs enter durable report jobs; Streams/live and
      // explicit playlists are registered as persistent source containers.
      try {
        const intake = await api.registerYoutubeSourcesFromReport(r.entries, reportRightsConfirmed, reportMaxChannelPlaylists);
        setIntakeResult(intake);
        setReportJobRefresh((value) => value + 1);
        if (intake.added > 0 || intake.duplicates > 0 || intake.metadata_jobs_queued > 0 || (intake.source_discovery_queued ?? 0) > 0 || (intake.one_shot_queued ?? 0) > 0 || (intake.one_shot_waiting_rights ?? 0) > 0) {
          setGlobalWarnings((cur) => [...cur, `${intake.added} sumber Streams/playlist langsung · ${intake.duplicates} duplikat · ${intake.metadata_jobs_queued} pemindaian sumber · ${intake.source_discovery_queued ?? 0} identifikasi video · ${intake.one_shot_queued ?? 0} video one-shot diantrekan · ${intake.one_shot_waiting_rights ?? 0} menunggu izin. ${intake.message}`]);
        }
      } catch (intakeError) {
        setIntakeResult(null);
        setGlobalWarnings((cur) => [...cur, `Sumber YouTube laporan belum tersimpan: ${intakeError instanceof Error ? intakeError.message : String(intakeError)}`]);
      }
    } catch (e) {
      showError(e);
    } finally {
      setParsing(false);
    }
  }

  function handleReset() {
    setText("");
    setEntries([]);
    setGlobalWarnings([]);
    setReportDate(null);
    setParsedOnce(false);
    setIntakeResult(null);
    setReportVideoJobs([]);
    setReportRightsConfirmed(false);
    setReportMaxChannelPlaylists(1000);
  }

  // Validasi ulang & penamaan ulang (debounce) setelah metadata diedit.
  const editVersion = useRef(0);
  const debounceRef = useRef<number | null>(null);
  function handleEntriesChange(next: Entry[]) {
    setEntries(next);
    const version = ++editVersion.current;
    if (debounceRef.current) window.clearTimeout(debounceRef.current);
    debounceRef.current = window.setTimeout(async () => {
      setRefreshing(true);
      try {
        const r = await api.previewNames(next);
        if (version !== editVersion.current) return; // ada editan yang lebih baru
        const byId = new Map(r.entries.map((e) => [e.id, e]));
        setEntries((cur) =>
          cur.map((e) => {
            const s = byId.get(e.id);
            if (!s) return e;
            return {
              ...e,
              filename: e.filename_manual ? e.filename : s.filename,
              url: s.url,
              video_id: s.video_id,
              url_valid: s.url_valid,
              url_error: s.url_error,
              youtube_source_valid: s.youtube_source_valid,
              youtube_source_kind: s.youtube_source_kind,
              youtube_source_url: s.youtube_source_url,
              youtube_playlist_id: s.youtube_playlist_id,
              youtube_source_error: s.youtube_source_error,
              canonical_title: s.canonical_title,
              canonical_title_complete: s.canonical_title_complete,
              recognition_status: s.recognition_status,
              event_date_source: s.event_date_source,
              monitoring_recognition: s.monitoring_recognition,
              warnings: s.warnings,
            };
          }),
        );
      } catch (e) {
        showError(e);
      } finally {
        if (version === editVersion.current) setRefreshing(false);
      }
    }, 400);
  }

  // ---------------------------------------------------------- monitoring
  const applyMessage = useCallback((msg: WsMessage) => {
    if (msg.type === "snapshot") {
      setBatch(msg.batch);
    } else if (msg.type === "job") {
      setBatch((b) => {
        if (!b || b.id !== msg.batch_id) return b;
        const jobs = (b.jobs ?? []).map((j) => (j.id === msg.job.id ? msg.job : j));
        return { ...b, jobs, summary: msg.summary, status: msg.status };
      });
    } else if (msg.type === "batch") {
      setBatch((b) => (b && b.id === msg.batch_id ? { ...b, summary: msg.summary, status: msg.status } : b));
      socketRef.current?.requestSnapshot();
    }
  }, []);

  const attachBatch = useCallback(
    (id: string) => {
      socketRef.current?.close();
      socketRef.current = new BatchSocket(id, applyMessage, setSocketState);
      save({ batchId: id });
    },
    [applyMessage],
  );

  useEffect(() => {
    let active = true;
    fetch('/api/v2/preferences/downloader').then(r=>r.ok?r.json():null).then(result=>{
      if(!active||!result?.exists||!result?.payload)return;
      const p=result.payload as Saved;
      if(p.outputDir!==undefined)setOutputDir(p.outputDir??null);
      if(p.options&&typeof p.options==='object')setOptions({...DEFAULT_OPTIONS,...p.options});
      if(p.batchId&&!saved.batchId)saved.batchId=p.batchId;
    }).catch(()=>{});
    return()=>{active=false;};
  }, [attachBatch, saved]);

  useEffect(() => {
    if (saved.batchId) {
      api
        .getBatch(saved.batchId)
        .then((b) => {
          setBatch(b);
          attachBatch(b.id);
        })
        .catch(() => save({ batchId: null }));
    }
    return () => socketRef.current?.close();
  }, [attachBatch, saved.batchId]);

  // REST safety net while the WebSocket is connecting/reconnecting. The socket
  // remains the primary progress path; foreground restore requests a fresh snapshot.
  useEffect(() => {
    const batchId = batch?.id;
    const batchActive = Boolean(batch && ["queued", "running", "paused"].includes(batch.status));
    if (!batchId || !batchActive || socketState === "open") return;
    let active = true;
    let inFlight = false;
    let timer: number | undefined;
    const refresh = async () => {
      if (!active || inFlight) return;
      inFlight = true;
      try {
        const next = await api.getBatch(batchId);
        if (active) setBatch(next);
      } catch { /* socket reconnect and next REST cycle will retry */ }
      finally {
        inFlight = false;
        if (active) timer = window.setTimeout(() => { void refresh(); }, 4000);
      }
    };
    const onRestore = () => {
      if (inFlight) return;
      if (timer !== undefined) window.clearTimeout(timer);
      void refresh();
    };
    void refresh();
    document.addEventListener('visibilitychange', onRestore);
    window.addEventListener('focus', onRestore);
    window.addEventListener('pageshow', onRestore);
    window.addEventListener('online', onRestore);
    return () => {
      active = false;
      if (timer !== undefined) window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onRestore);
      window.removeEventListener('focus', onRestore);
      window.removeEventListener('pageshow', onRestore);
      window.removeEventListener('online', onRestore);
    };
  }, [batch?.id, batch?.status, socketState]);

  async function handleStart() {
    setStarting(true);
    try {
      if (!outputDir) throw new Error("Folder tujuan belum dipilih.");
      const downloadableEntries = entries.filter((entry) => entry.url_valid && entry.video_id);
      if (!downloadableEntries.length) {
        throw new Error("Laporan berhasil diparsing untuk inventaris sumber, tetapi tidak ada URL video langsung untuk batch downloader. Channel/playlist/Streams sudah dicatat di Manajemen Sumber.");
      }
      const b = await api.createBatch(downloadableEntries, options, outputDir, reportDate);
      setBatch(b);
      attachBatch(b.id);
      window.scrollTo({ top: 0, behavior: "smooth" });
    } catch (e) {
      showError(e);
    } finally {
      setStarting(false);
    }
  }

  async function withBusy(fn: () => Promise<unknown>) {
    setBusy(true);
    try {
      await fn();
    } catch (e) {
      showError(e);
    } finally {
      setBusy(false);
    }
  }

  async function openBatch(id: string) {
    try {
      const b = await api.getBatch(id);
      setBatch(b);
      attachBatch(id);
    } catch (e) {
      showError(e);
    }
  }

  function newBatch() {
    socketRef.current?.close();
    socketRef.current = null;
    setBatch(null);
    save({ batchId: null });
  }

  const validCount = entries.filter((e) => e.url_valid && !!e.video_id).length;
  const inventoryOnlyCount = entries.filter((e) => e.youtube_source_valid && !e.url_valid).length;
  const invalidCount = entries.length - validCount - inventoryOnlyCount;
  const batchRunning = batch?.status === "running";

  return (
    <PlatformShell activePlatform="downloader" title="Downloader" backendOnline={backendOnline} health={health}
      actions={<button type="button" className="dvp-module-header-action" onClick={() => setSettingsOpen(true)}><Settings2 className="h-4 w-4" /> Pengaturan</button>}>
      <div className="min-h-full downloader-workspace">

      <main className="downloader-main">
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-blue-100 bg-blue-50/70 px-4 py-3">
          <div><strong className="text-sm text-slate-900">Pusat pengelolaan unduhan</strong><p className="text-xs text-slate-600">Atur laporan baru atau kelola file lama berdasarkan tanggal.</p></div>
          <a href="#download-history" className="btn-secondary">Riwayat unduhan & hapus permanen ↓</a>
        </div>
        {batch && (
          <>
            <BatchSummary
              batch={batch}
              socketState={socketState}
              busy={busy}
              onCancel={() => withBusy(async () => setBatch(await api.cancelBatch(batch.id)))}
              onNewBatch={newBatch}
              onOpenFolder={() => withBusy(() => api.localOpen(batch.output_dir))}
            />
            <DownloadQueue
              jobs={batch.jobs ?? []}
              onCancelJob={(jid) => withBusy(() => api.cancelJob(batch.id, jid))}
            />
          </>
        )}

        {!batch && (
          <>
            <ReportInput
              text={text}
              onChange={setText}
              onParse={handleParse}
              onReset={handleReset}
              parsing={parsing}
              parsedCount={parsedOnce ? entries.length : null}
              rightsConfirmed={reportRightsConfirmed}
              onRightsConfirmedChange={setReportRightsConfirmed}
              maxChannelPlaylists={reportMaxChannelPlaylists}
              onMaxChannelPlaylistsChange={setReportMaxChannelPlaylists}
            />
            {parsedOnce && intakeResult && (
              <section className="rounded-xl border border-emerald-200 bg-emerald-50 p-4 text-sm text-emerald-950 shadow-sm">
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div>
                    <strong className="text-sm">Laporan WhatsApp masuk ke pipeline</strong>
                    <p className="mt-1 text-xs text-emerald-800">{intakeResult.added} sumber Streams/playlist langsung · {intakeResult.duplicates} duplikat · {intakeResult.metadata_jobs_queued} pemindaian sumber · {intakeResult.source_discovery_queued ?? 0} identifikasi video · {intakeResult.one_shot_queued ?? 0} video one-shot diantrekan · {intakeResult.one_shot_waiting_rights ?? 0} menunggu konfirmasi izin</p>
                    <p className="mt-1 text-xs text-emerald-800">{intakeResult.message}</p>
                    {(intakeResult.source_discovery_queued ?? 0) > 0 && <p className="mt-1 text-xs text-emerald-800">URL video satuan diproses langsung sebagai satu video. Sistem tidak perlu mencocokkan nama channel atau mencari uploader sebelum mengunduh. Playlist hanya menjadi kontainer opsional jika URL playlist diberikan secara eksplisit.</p>}
                    <p className="mt-1 text-xs font-medium text-emerald-900">URL video satuan masuk antrean identifikasi per video. URL Streams/live atau playlist yang diberikan secara eksplisit menjadi kontainer opsional. Pemeriksaan dilakukan bertahap melalui judul, metadata independen, LLM lokal, dan bukti visual cepat; nama channel/uploader tidak menjadi syarat. Job yang mengalami gangguan konektor atau jaringan tetap disimpan dan dijadwalkan retry. Hanya unduhan yang lolos hak/izin dan validasi media yang diteruskan ke AI Analysis dan Transport Intelligence.</p>
                    {reportVideoJobs.length > 0 && (
                      <div className="mt-3 space-y-2 rounded-lg border border-emerald-200 bg-white/80 p-3">
                        <strong className="text-xs">Status video laporan</strong>
                        {reportVideoJobs.map((job) => {
                          const labels: Record<string, string> = {
                            queued: "Dalam antrean", queued_source_discovery: "Dalam antrean identifikasi video",
                            source_discovery: "Memeriksa judul dan metadata video",
                            processing: "Memeriksa judul dan metadata", title_metadata_check: "Memeriksa judul dan metadata",
                            downloading: "Identifikasi selesai · sedang diunduh", downloaded: "Selesai · masuk Downloader/Trimmer",
                            awaiting_rights: "Menunggu konfirmasi hak/izin · centang persetujuan lalu parsing ulang",
                            waiting_live_archive: "Menunggu arsip Live selesai", queued_retry: "Menunggu retry otomatis",
                            rejected_metadata: "Ditolak · judul tidak sesuai format simpul",
                            needs_review: "Perlu pemeriksaan lanjutan", failed: "Unduhan gagal",
                          };
                          return (
                            <div key={job.job_id} className="rounded-md border border-slate-200 p-2 text-xs">
                              <div className="font-semibold text-slate-900">{job.title || job.video_id || job.job_id}</div>
                              <div className="mt-0.5 font-medium text-emerald-800">{labels[job.status] || job.stage || job.status}</div>
                              {job.source_inventory_status && <div className="mt-1 text-slate-700">Status inventaris video: <b>{job.source_inventory_status}</b></div>}
                              {job.metadata_screening?.node_identity_confidence != null && <div className="mt-1 text-slate-700">Identitas simpul dari judul: <b>{job.metadata_screening.node_identity_accepted ? "teridentifikasi" : "belum teridentifikasi"}</b> · skor {Math.round(job.metadata_screening.node_identity_confidence * 100)}%</div>}
                              {(["queued_source_discovery", "source_discovery", "queued_retry"].includes(job.status)) && <div className="mt-1 rounded bg-amber-50 px-2 py-1 text-amber-900">Video sedang diperiksa berdasarkan judul dan metadata per item. Nama channel/uploader bukan persyaratan identifikasi atau unduhan.</div>}
                              {job.source_inventory_status === "channel_unresolved" && <div className="mt-1 rounded bg-amber-50 px-2 py-1 text-amber-900">Metadata video belum cukup untuk memastikan identitas simpul. Sistem akan mencoba ulang tanpa menjadikan nama channel/uploader sebagai bukti lokasi.</div>}
                              {job.metadata_screening?.canonical_title && <div className="mt-1 rounded bg-sky-50 px-2 py-1 text-sky-900">Judul standar: {job.metadata_screening.canonical_title}</div>}
                              <div className="mt-2 rounded bg-sky-50 px-2 py-2 text-sky-950">
                                <div className="font-semibold">Proses 1 · Pemeriksaan judul (tanpa pemeriksaan visual)</div>
                                <div className="mt-0.5">{job.metadata_screening?.pipeline_eligible === false ? "Ditolak berdasarkan format judul" : job.metadata_screening?.status || "Menunggu pemeriksaan judul"}</div>
                                {job.metadata_screening?.pipeline_reason && <div className="mt-0.5 text-sky-900">{job.metadata_screening.pipeline_reason}</div>}
                                <div className="mt-0.5 text-[11px] text-sky-800">Nama simpul yang teridentifikasi dari judul sudah cukup untuk memulai unduhan. Tanggal, hari, waktu, zona waktu, dan kondisi lalu lintas diparse serta dilengkapi terpisah; kelengkapannya tidak menahan unduhan. Tidak ada sampling frame pada gerbang judul.</div>
                              </div>
                              <div className="mt-2 rounded bg-violet-50 px-2 py-2 text-violet-950">
                                <div className="font-semibold">Proses 2 · Analisis isi video (antrean AI Analysis terpisah)</div>
                                <div className="mt-0.5">{job.analysis_pipeline?.status || (job.status === "downloaded" ? "menunggu sinkronisasi antrean" : "belum dimulai")}</div>
                                {job.analysis_pipeline?.detail && <div className="mt-0.5 text-violet-900">{job.analysis_pipeline.detail}</div>}
                                <div className="mt-0.5 text-[11px] text-violet-800">Pemeriksaan visual hanya berjalan di sini setelah file diterima. Worker AI Analysis mengambil sampel sepanjang durasi video dan membuat laporan objek, lalu lintas visual, temporal, antrean, dan cue visibilitas.</div>
                                {job.analysis_pipeline?.sampled_frames != null && <div className="mt-0.5 text-[11px] text-violet-800">Sampel analisis penuh: {job.analysis_pipeline.sampled_frames} frame{job.analysis_pipeline.duration_seconds ? ` · durasi ${Math.round(job.analysis_pipeline.duration_seconds)} detik` : ""}</div>}
                              </div>
                              {job.standard_filename && <div className="mt-1 font-mono text-[11px] text-slate-500">Nama file: {job.standard_filename}</div>}
                              {job.message && <div className="mt-1 text-slate-600">{job.message}</div>}
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>
                  <a href="/sources/" className="inline-flex items-center rounded-lg border border-emerald-300 bg-white px-3 py-2 text-xs font-semibold text-emerald-800 hover:bg-emerald-100">Buka inventaris sumber →</a>
                </div>
                {intakeResult.sources?.length > 0 && <div className="mt-3 flex flex-wrap gap-2">{intakeResult.sources.slice(0, 8).map((source, index) => <span key={source.source_id || index} className="rounded-md bg-white/80 px-2 py-1 text-[11px] ring-1 ring-emerald-200">{source.scope || "sumber"} · {source.label || source.source_url || "YouTube"}</span>)}</div>}
              </section>
            )}
            {parsedOnce && (
              <PreviewTable
                entries={entries}
                globalWarnings={globalWarnings}
                onChange={handleEntriesChange}
                refreshing={refreshing}
              />
            )}
            <LocalFolderBrowser value={outputDir} onChange={setOutputDir} disabled={batchRunning} />
            <DownloadSettings
              options={options}
              onChange={setOptions}
              onStart={handleStart}
              starting={starting}
              validCount={validCount}
              invalidCount={invalidCount}
              outputDir={outputDir}
              ffmpegOk={health ? health.ffmpeg : null}
              disabled={batchRunning || refreshing}
            />
          </>
        )}
        <DownloadHistory />
      </main>

      <SettingsPanel
        open={settingsOpen}
        onClose={() => setSettingsOpen(false)}
        health={health}
        onOpenBatch={openBatch}
      />

      {toast && (
        <div className="fixed bottom-24 right-5 z-50 flex max-w-md items-start gap-3 rounded-2xl bg-[rgba(28,28,30,0.92)] p-4 text-sm text-white shadow-xl backdrop-blur-xl">
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-red-300" />
          <p className="flex-1">{toast}</p>
          <button type="button" onClick={() => setToast(null)} aria-label="Tutup" className="text-slate-300 hover:text-white">
            <X className="h-4 w-4" />
          </button>
        </div>
      )}
      </div>
    </PlatformShell>
  );
}
