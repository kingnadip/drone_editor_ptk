import { useCallback, useState } from "react";
import {
  Activity, AlertTriangle, CheckCircle2, CircleHelp, Cpu,
  Pause, Play, Power, RefreshCw, ShieldCheck, Wrench,
} from "lucide-react";
import { Card, Empty, ErrorBox, Loading, ProgressBar, Stat, StatusBadge, useAction } from "../components/ui.jsx";
import { useLoad, usePolling } from "../hooks/useApi.js";
import { api, fmtDate } from "../services/api.js";
import MultiPcOperations from "./MultiPcOperations.jsx";

const statusLabel = (s) => ({
  waiting: "Menunggu", pending: "Menunggu", analyzing: "Menganalisis", analyzed: "Analisis selesai", processing: "Memproses", downloading: "Mengunduh",
  review: "Menunggu review", done: "Selesai", success: "Berhasil", skipped: "Dilewati", failed: "Gagal", cancelled: "Dibatalkan",
  queued: "Dalam antrean", running: "Berjalan",
}[s] || s || "–");

function CheckIcon({ status }) {
  if (status === "ok") return <CheckCircle2 size={17} className="ops-icon-ok" />;
  if (status === "error") return <AlertTriangle size={17} className="ops-icon-error" />;
  return <CircleHelp size={17} className="ops-icon-warn" />;
}

export default function Operations() {
  const [tab, setTab] = useState("overview");
  const diag = useLoad(api.systemDiagnostics, []);
  const jobs = useLoad((signal) => api.systemJobs(60, { signal }), []);
  const trimmerQueue = useLoad(api.trimmerQueueStatus, []);
  const runtime = useLoad(api.systemOperationsHealth, []);
  const processControl = useLoad(api.systemProcessControl, []);
  const caps = useLoad(api.systemRuntimeCapabilities, []);
  const [run, busy] = useAction();
  const [runControl, controlBusy] = useAction();
  const refresh = useCallback(async () => {
    await Promise.all([diag.reload(), jobs.reload(), trimmerQueue.reload(), runtime.reload(), processControl.reload(), caps.reload()]);
  }, [diag.reload, jobs.reload, trimmerQueue.reload, runtime.reload, processControl.reload, caps.reload]);
  usePolling(refresh, 60000, tab === "overview");
  usePolling(processControl.reload, 15000, tab === "overview");

  const runProcessControl = async (action) => {
    const messages = {
      pause: "Semua antrean operasional dijeda",
      resume: "Semua antrean operasional dilanjutkan",
      stop: "Permintaan STOP diterima; backend sedang dihentikan",
    };
    const result = await runControl(() => api.systemProcessAction(action), messages[action]);
    if (result) {
      processControl.setData((current) => ({ ...(current || {}), ...result }));
      if (action !== "stop") await processControl.reload();
    }
    return result;
  };

  const d = diag.data || {};
  const j = jobs.data || {};
  const ac = j.analysis_counts || {};
  const ec = j.export_counts || {};
  const dc = j.download_counts || {};
  const tc = trimmerQueue.data?.concurrency || {};
  const concurrencyReason = ({
    resource_guard: "resource guard aktif",
    conservative_single_worker: "resource PC terbatas",
    balanced_headroom: "headroom sedang",
    balanced_three_lane_low_cpu: "headroom cukup untuk tiga jalur paralel",
    high_headroom: "headroom tinggi",
  })[tc.reason] || "menunggu telemetri";

  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1><Activity size={22} /> Pusat Operasi</h1>
          <p className="muted">{tab === "overview" ? "Pantau kesehatan sistem, antrean analisis, ekspor, dan pemulihan otomatis." : "Kelola identitas PC, owner proyek, prioritas, snapshot SQLite dan rekonsiliasi cluster."}</p>
        </div>
        {tab === "overview" && <button className="btn" disabled={diag.loading || jobs.loading} onClick={() => run(refresh, "Status sistem diperbarui")}>
          <RefreshCw size={15} /> Periksa sekarang
        </button>}
      </header>
      <div className="ops-tabs" role="tablist" aria-label="Bagian Pusat Operasi">
        <button type="button" role="tab" aria-selected={tab === "overview"} className={tab === "overview" ? "active" : ""} onClick={() => setTab("overview")}>Operasi & antrean</button>
        <button type="button" role="tab" aria-selected={tab === "multipc"} className={tab === "multipc" ? "active" : ""} onClick={() => setTab("multipc")}>Multi-PC · SQLite</button>
      </div>

      {tab === "overview" && <>
      <ErrorBox error={diag.error || jobs.error || trimmerQueue.error || runtime.error || processControl.error} onRetry={refresh} />

      <Card title="System Process Control" actions={
        <span className={`ops-overall ${processControl.data?.state === "paused" ? "ops-warn" : processControl.data?.state === "stopping" ? "ops-error" : "ops-ok"}`}>
          {processControl.data?.state === "paused" ? "Dijeda" : processControl.data?.state === "stopping" ? "Menghentikan" : "Berjalan"}
        </span>
      } className="ops-process-control">
        <div className="ops-control-layout">
          <div className="ops-control-copy">
            <b>Kontrol langsung proses yang dikelola Drone Video Platform</b>
            <p className="small muted">Jeda menahan dispatch dan provisioning baru serta menghentikan pekerjaan aktif pada checkpoint yang mendukung jeda. API, dashboard, telemetry, dan pemeliharaan SQLite tetap aktif agar kontrol dapat digunakan kembali.</p>
            <div className="ops-control-meta">
              <span><ShieldCheck size={14} /> Data proyek, database, media, riwayat, model, dan hasil ekspor tidak dihapus.</span>
              <span>Aktif: {processControl.data?.active_work_total ?? "–"} pekerjaan · Trimmer {processControl.data?.active_work?.analysis ?? 0} · AI {processControl.data?.active_work?.ai_analysis ?? 0} · OCR/metadata {processControl.data?.active_work?.recognition ?? 0} · Duplikasi {processControl.data?.active_work?.duplicate_scan ?? 0} · Provisioning {processControl.data?.active_work?.provisioning ?? 0} · Download {processControl.data?.active_work?.downloads ?? 0} · Ekspor {processControl.data?.active_work?.exports ?? 0} · Compiler {processControl.data?.active_work?.compiler_renders ?? 0}</span>
            </div>
            {processControl.data?.state === "paused" && <p className="small ops-control-state-note">Semua antrean tertahan sampai Anda memilih Lanjutkan Semua Proses. Status jeda disimpan dan tetap berlaku setelah restart.</p>}
            {processControl.data?.state === "stopping" && <p className="small ops-control-state-note">STOP diterima. Backend dan proses turunan DVP sedang dihentikan. Untuk menjalankan kembali aplikasi, gunakan start.bat.</p>}
            <p className="small muted">Terakhir berubah: {fmtDate(processControl.data?.updated_at) || "belum tersedia"}</p>
          </div>
          <div className="ops-control-actions">
            <button type="button" className="btn" disabled={controlBusy || processControl.data?.state === "paused" || processControl.data?.state === "stopping"} onClick={() => runProcessControl("pause")}>
              <Pause size={15} /> Jeda Semua Proses
            </button>
            <button type="button" className="btn btn-primary" disabled={controlBusy || processControl.data?.state !== "paused"} onClick={() => runProcessControl("resume")}>
              <Play size={15} /> Lanjutkan Semua Proses
            </button>
            <button type="button" className="btn btn-danger" disabled={controlBusy || processControl.data?.state === "stopping"} onClick={() => runProcessControl("stop")}>
              <Power size={15} /> Stop Semua Proses
            </button>
          </div>
        </div>
        <p className="small muted ops-control-footnote">Stop tidak diblokir oleh pekerjaan aktif atau revisi. Proses non-interruptible dihentikan saat supervisor melakukan shutdown; pekerjaan durable dipulihkan sesuai kebijakan startup. Stop tidak sama dengan menghapus proyek atau menghapus aplikasi.</p>
      </Card>

      <div className="stats">
        <Stat label="Analisis berjalan" value={(ac.analyzing || 0) + (ac.processing || 0)} hint={`${ac.waiting || 0} menunggu · ${ac.analyzed || 0} selesai`} />
        <Stat label="Perlu review" value={ac.review || 0} tone="warn" />
        <Stat label="Analisis gagal" value={ac.failed || 0} tone={(ac.failed || 0) ? "err" : undefined} />
        <Stat label="Ekspor berjalan" value={(ec.queued || 0) + (ec.running || 0)} hint={`${ec.failed || 0} gagal`} tone={(ec.failed || 0) ? "warn" : undefined} />
        <Stat label="Download berjalan" value={(dc.pending || 0) + (dc.downloading || 0) + (dc.processing || 0)} hint={`${dc.failed || 0} gagal`} tone={(dc.failed || 0) ? "warn" : undefined} />
      </div>

      <Card title="Kesehatan sistem" actions={<div className="row"><span className={`ops-overall ops-${d.status || "pending"}`}>{d.status === "ok" ? "Normal" : d.status === "warn" ? "Perlu perhatian" : d.status === "error" ? "Ada masalah" : "Memeriksa"}</span><a className="btn btn-sm" href="#/uaip">Provisioning</a><a className="btn btn-sm" href="#/models">Model registry</a></div>}>
        {diag.loading && !diag.data ? <Loading text="Memeriksa perangkat, database, dan dependensi…" /> : (
          <>
            <div className="ops-summary-row">
              <span><b>{d.summary?.passed ?? 0}</b> lolos</span>
              <span><b>{d.summary?.warnings ?? 0}</b> peringatan</span>
              <span><b>{d.summary?.errors ?? 0}</b> masalah</span>
              <span className="muted small">Data: <span className="mono">{d.data_dir || "–"}</span></span>
            </div>
            <div className="ops-check-grid">
              {(d.checks || []).map((c) => (
                <div className="ops-check" key={c.name}>
                  <CheckIcon status={c.status} />
                  <div className="ops-check-copy">
                    <b>{c.name}</b>
                    <span>{c.detail}</span>
                    {c.recommendation && <small>{c.recommendation}</small>}
                  </div>
                  <span className={`ops-check-status ops-${c.status}`}>{c.status === "ok" ? "Siap" : c.status === "warn" ? "Opsional" : "Masalah"}</span>
                </div>
              ))}
            </div>
            <div className="ops-hardware-line">
              <Cpu size={15} /> {d.hardware?.mode?.toUpperCase() || "–"} · {d.hardware?.device_name || "Perangkat tidak diketahui"}
              <span>RAM tersedia {d.hardware?.ram_available_gb ?? tc.available_ram_gb ?? "–"} GB</span>
              <span>CPU fisik/logis {tc.physical_cpu_cores ?? d.hardware?.cpu_physical_cores ?? "–"}/{tc.logical_cpu_cores ?? d.hardware?.cpu_cores ?? "–"}</span>
              <span>Batas resource {tc.resource_limit ?? d.hardware?.max_concurrency ?? "–"} worker</span>
              <span>Concurrency rekomendasi {d.hardware?.recommended_concurrency ?? tc.recommended ?? "–"}</span>
              <span>AI Trimmer aktif {tc.active_videos ?? 0}/{tc.effective_limit ?? d.hardware?.max_concurrency ?? "–"} video</span>
              <span>Target global {tc.global_target_limit ?? tc.configured_default ?? "–"} worker · satu video per proyek/simpul/batch</span>
              <span>60 menit berjalan · masuk {runtime.data?.trimmer_queue_diagnostics?.ingested_unique_nodes_last_hour ?? 0} · unduh {runtime.data?.trimmer_queue_diagnostics?.downloaded_unique_nodes_last_hour ?? 0} · analisis {runtime.data?.trimmer_queue_diagnostics?.processed_unique_nodes_last_hour ?? 0} · ekspor {runtime.data?.trimmer_queue_diagnostics?.exported_unique_nodes_last_hour ?? 0} / 24 simpul unik</span>
              <span>{tc.adaptive_enabled ? "Adaptive global concurrency aktif" : "Batas global manual"}</span>
              <span>{concurrencyReason}</span>
            </div>
          </>
        )}
      </Card>

      <Card title="Keandalan operasi 24/7" actions={<span className="small muted">Pembaruan otomatis · 5 menit</span>}>
        {runtime.loading && !runtime.data ? <Loading text="Memeriksa database, Multi-PC, Telegram, dan antrean preview…" /> : (
          <>
            <div className="ops-summary-row">
              <span><b>SQLite:</b> {runtime.data?.database?.ok ? "sehat" : "perlu pemeriksaan"}</span>
              <span><b>Multi-PC:</b> {runtime.data?.multipc?.sync_health?.state || runtime.data?.multipc?.last_sync?.state || "belum sinkron"}</span>
              <span><b>Akses internet:</b> {runtime.data?.network?.online === true ? "tersedia" : runtime.data?.network?.online === false ? "terputus" : "belum terdeteksi"} · {runtime.data?.network?.checked_at_iso || "belum diperiksa"}</span>
              {runtime.data?.network?.last_error && <span title={runtime.data.network.last_error}><b>Probe jaringan:</b> {runtime.data.network.last_error}</span>}
              <span><b>Telegram:</b> {runtime.data?.telegram?.enabled && runtime.data?.telegram?.configured ? "aktif" : "tidak aktif / belum dikonfigurasi"}</span>
              <span><b>Outbox Telegram:</b> {runtime.data?.telegram?.outbox?.pending ?? 0} menunggu · {runtime.data?.telegram?.outbox?.dead ?? 0} dead-letter</span>
              <span><b>Delivery Telegram:</b> {runtime.data?.telegram?.outbox?.state || "unknown"}</span>
              <span><b>RAM tersedia:</b> {Number(runtime.data?.resources?.summary?.available_ram_gb ?? 0).toFixed(1)} GB</span>
              <span><b>CPU:</b> {Math.round(Number(runtime.data?.resources?.summary?.cpu_load_percent ?? 0))}%</span>
              <span><b>SQLite WAL:</b> {(Number(runtime.data?.database_maintenance?.wal_bytes ?? 0) / 1048576).toFixed(1)} MB</span>
              <span><b>Ekspor:</b> {runtime.data?.exports?.queued ?? 0} antre · {runtime.data?.exports?.running ?? 0} berjalan</span>
              <span><b>Windows power guard:</b> {runtime.data?.power?.active ? "aktif · idle sleep dicegah" : runtime.data?.power?.reason || "tidak aktif"}</span>
              <span><b>Lock screen:</b> {runtime.data?.power?.lock_screen_allowed ? "diizinkan; backend independen" : "belum terverifikasi"}</span>
              <span><b>Trimmer watchdog:</b> {runtime.data?.trimmer_worker?.stall_watchdog?.enabled ? `aktif · ambang ${runtime.data.trimmer_worker.stall_watchdog.timeout_seconds}s · ${runtime.data.trimmer_worker.stall_watchdog.cancel_requested || 0} pemulihan diminta` : "belum aktif"}</span>
              {(runtime.data?.trimmer_worker?.worker_activity || []).map((worker) => (
                <span key={worker.item_id}><b>Trimmer #{worker.item_id}:</b> {worker.stage || worker.phase || "aktif"} · {worker.progress != null ? `${Math.round(worker.progress * 100)}% · ` : ""}{Math.round(worker.seconds_since_progress || 0)}s sejak progres{worker.watchdog_cancel_requested ? " · watchdog meminta berhenti aman" : ""}</span>
              ))}
            </div>
            <div className="ops-task-list">
              {(runtime.data?.recent_previews || []).map((preview) => (
                <div className="ops-task" key={preview.id}>
                  <div className="ops-task-main">
                    <b>Preview #{preview.id} · {preview.stage || preview.status}</b>
                    <span className="small muted">{preview.wait_reason || preview.error || "Tidak ada alasan tunggu yang tercatat."}</span>
                  </div>
                  <div className="ops-task-side">
                    <StatusBadge status={preview.status} label={statusLabel(preview.status)} />
                    { ["queued", "running"].includes(preview.status) && <ProgressBar small value={preview.progress || 0} /> }
                  </div>
                </div>
              ))}
              {!(runtime.data?.recent_previews || []).length && <Empty>Belum ada pekerjaan preview.</Empty>}
            </div>
            <div className="ops-summary-row">
              {Object.entries(runtime.data?.admission?.role_metrics || {}).map(([role, metric]) => (
                <span key={role}><b>{role}:</b> {metric.samples} slot · tunggu {metric.wait_avg_seconds}s rata-rata · kerja {metric.work_avg_seconds}s rata-rata</span>
              ))}
            </div>
            <p className="small muted">WAL checkpoint menggunakan mode PASSIVE. Database SQLite tetap lokal per PC; folder bersama hanya digunakan untuk pertukaran snapshot terverifikasi, bukan untuk membuka satu file SQLite bersama.</p>
          </>
        )}
      </Card>

      <Card title="Runtime AI & akselerasi" actions={<span className="small muted">Inventaris read-only · tidak mengaktifkan provider</span>}>
        {caps.loading && !caps.data ? <Loading text="Memeriksa provider ONNX, OpenVINO, dan FFmpeg…" /> : (
          <>
            <div className="ops-summary-row">
              <span><b>ONNX Runtime:</b> {caps.data?.onnxruntime?.version || "tidak tersedia"}</span>
              <span><b>Provider:</b> {(caps.data?.onnxruntime?.providers || []).join(", ") || "–"}</span>
              <span><b>OpenVINO:</b> {caps.data?.openvino?.version || "tidak tersedia"}</span>
              <span><b>Device:</b> {(caps.data?.openvino?.devices || []).join(", ") || "–"}</span>
              <span><b>FFmpeg HW decode:</b> {(caps.data?.ffmpeg?.hardware_acceleration_methods || []).join(", ") || "tidak terdeteksi"}</span>
              <span><b>HW decoder:</b> {(caps.data?.ffmpeg?.hardware_decoders || []).join(", ") || "tidak terdeteksi"}</span>
            </div>
            <div className="ops-hardware-line">
              <span>ONNX session cache {caps.data?.session_cache?.sessions ?? 0}/{caps.data?.session_cache?.max_sessions ?? 0}</span>
              <span>Cache hit {caps.data?.session_cache?.hits ?? 0}</span>
              <span>Cache miss {caps.data?.session_cache?.misses ?? 0}</span>
              <span>Eviction {caps.data?.session_cache?.evictions ?? 0}</span>
            </div>
            <p className="small muted">Provider yang terdeteksi hanya kandidat. Aktivasi CUDA, DirectML, OpenVINO, NVENC, atau hardware decode tetap memerlukan benchmark dan validasi footage sebelum menjadi runtime produksi.</p>
          </>
        )}
      </Card>

      <div className="grid-2">
        <Card title="Analisis video" actions={<a className="btn btn-sm" href="#/batches">Semua batch</a>}>
          {jobs.loading && !jobs.data ? <Loading /> : (j.analysis_tasks || []).length ? (
            <div className="ops-task-list">
              {(j.analysis_tasks || []).slice(0, 18).map((t) => (
                <div className="ops-task" key={t.id}>
                  <div className="ops-task-main">
                    <b title={t.filename}>{t.filename}</b>
                    <span className="small muted">{t.project_name} · {t.batch_name} · {t.stage || statusLabel(t.status)}</span>
                    {t.error && <span className="ops-error-text">{t.error}</span>}
                  </div>
                  <div className="ops-task-side">
                    <StatusBadge status={t.status} label={statusLabel(t.status)} />
                    { ["waiting", "analyzing", "analyzed", "processing"].includes(t.status) && <ProgressBar small value={t.progress || 0} /> }
                    <a className="btn btn-sm btn-ghost" href={`#/batches/${t.batch_id}`}>Buka batch</a>
                  </div>
                </div>
              ))}
            </div>
          ) : <Empty>Belum ada pekerjaan analisis.</Empty>}
        </Card>

        <Card title="Ekspor video" actions={<a className="btn btn-sm" href="#/exports">Riwayat ekspor</a>}>
          {jobs.loading && !jobs.data ? <Loading /> : (j.export_tasks || []).length ? (
            <div className="ops-task-list">
              {(j.export_tasks || []).slice(0, 18).map((t) => (
                <div className="ops-task" key={t.id}>
                  <div className="ops-task-main">
                    <b>Ekspor #{t.id} · {t.location_name || "Video final"}</b>
                    <span className="small muted">{t.project_name} · {t.kind === "final" ? "Video final" : t.kind} · {fmtDate(t.created_at)}</span>
                    {t.error && <span className="ops-error-text">{t.error}</span>}
                  </div>
                  <div className="ops-task-side">
                    <StatusBadge status={t.status} label={statusLabel(t.status)} />
                    { ["queued", "running"].includes(t.status) && <ProgressBar small value={t.progress || 0} /> }
                    <a className="btn btn-sm btn-ghost" href={`#/review/${t.batch_id || ""}?final=${t.final_video_id}&tab=final`}>Buka editor</a>
                  </div>
                </div>
              ))}
            </div>
          ) : <Empty>Belum ada pekerjaan ekspor.</Empty>}
        </Card>
      </div>

      <Card title="Download YouTube" actions={<a className="btn btn-sm" href="/downloader/">Buka Downloader</a>}>
        {(j.download_tasks || []).length ? (
          <div className="ops-task-list">
            {(j.download_tasks || []).slice(0, 18).map((t) => (
              <div className="ops-task" key={`${t.batch_id}-${t.id}`}>
                <div className="ops-task-main">
                  <b title={t.filename}>{t.filename || `Job ${t.index}`}</b>
                  <span className="small muted">Batch {t.batch_id} · {t.location || "Lokasi tidak dicatat"} · {fmtDate(t.updated_at)}</span>
                  {t.error && <span className="ops-error-text">{t.error}</span>}
                </div>
                <div className="ops-task-side">
                  <StatusBadge status={t.status} label={statusLabel(t.status)} />
                  {["pending", "downloading", "processing"].includes(t.status) && <ProgressBar small value={t.progress || 0} />}
                  {t.output_path && <button className="btn btn-sm btn-ghost" onClick={() => run(() => api.openFolder(t.output_path))}>Folder</button>}
                </div>
              </div>
            ))}
          </div>
        ) : <Empty>Belum ada pekerjaan download pada riwayat Downloader.</Empty>}
      </Card>

      <Card title="Pemulihan otomatis dan tugas gagal" actions={<span className="small muted">Retry otomatis aktif</span>}>
        <p className="small muted">Download, analisis, dan ekspor memiliki percobaan ulang otomatis untuk gangguan sementara. Setelah batas percobaan tercapai, tugas ditandai gagal dan tetap disimpan untuk audit; operator tidak perlu mengulang satu per satu.</p>
        {(j.failed_batches || []).length ? (
          <div className="table-wrap"><table className="table">
            <thead><tr><th>Batch</th><th>Proyek</th><th>Video gagal</th><th>Status</th></tr></thead>
            <tbody>{(j.failed_batches || []).map((b) => (
              <tr key={b.batch_id}>
                <td><a href={`#/batches/${b.batch_id}`}><b>{b.batch_name}</b></a></td>
                <td>{b.project_name}</td>
                <td><b className="text-err">{b.failed_count}</b></td>
                <td><StatusBadge status="failed" label="Retry otomatis selesai · gagal final" /></td>
              </tr>
            ))}</tbody>
          </table></div>
        ) : <Empty>Tidak ada batch analisis gagal.</Empty>}
      </Card>

      <div className="ops-footnote"><Wrench size={14} /> Diagnostik tidak mengunduh bobot AI atau menjalankan inferensi. Model opsional yang belum terpasang ditandai sebagai peringatan, bukan kerusakan sistem.</div>
      </>}
      {tab === "multipc" && <MultiPcOperations />}
    </div>
  );
}
