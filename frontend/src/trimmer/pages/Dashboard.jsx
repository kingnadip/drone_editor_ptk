import { Card, Empty, ErrorBox, Loading, Notice, ProgressBar, Stat, StatusBadge } from "../components/ui.jsx";
import { useLoad, usePolling } from "../hooks/useApi.js";
import { api, fmtDate, tripLabel } from "../services/api.js";
import DailyMonitoring from "../../shared/DailyMonitoring.jsx";

export default function Dashboard() {
  const { data, error, loading, reload } = useLoad(api.dashboard, [], { persist: true });
  const storage = useLoad(api.storageIntegrity, []);
  usePolling(reload, 30000);
  usePolling(storage.reload, 120000);
  const d = data || {};
  const hw = d.hardware || {};
  const hasDashboard = Boolean(data);
  const storageIssue = ["attention_required", "verified_with_alternates", "legacy_database_unmarked_with_alternates"].includes(storage.data?.integrity_state);
  const storageBlocked = storage.data?.integrity_state === "attention_required";
  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Dashboard</h1>
          <p className="muted">Ringkasan proyek, batch, perangkat pemrosesan lokal, dan monitoring operasional video.</p>
        </div>
        <div className="row">
          <a className="btn" href="#/projects">Proyek baru</a>
          <a className="btn btn-primary" href="#/batches">Batch processing</a>
        </div>
      </header>
      <ErrorBox error={error} onRetry={reload} />
      {storageIssue && <Notice tone="warn" title={storageBlocked ? "Penyimpanan perlu dipulihkan — data tidak dihapus" : "Lokasi data alternatif terdeteksi — tidak ada data yang digabung otomatis"}>
        <p>{storage.data.error || "Database aktif tetap digunakan. Lokasi data lain hanya ditampilkan untuk pemeriksaan; tidak ada file yang disalin, digabung, atau dihapus."}</p>
        {(storage.data.alternate_databases || []).map((candidate) => <p key={candidate.path} className="small">Database lama terdeteksi: <code>{candidate.path}</code> · {candidate.meaningful_rows} baris operasional.</p>)}
        {(storage.data.alternate_databases || []).length === 0 && (storage.data.alternate_data_roots || []).map((candidate) => <p key={candidate.data_root} className="small">Data root lain terdeteksi: <code>{candidate.data_root}</code> · riwayat {candidate.data_inventory?.downloader_history_json || 0}, proyek {candidate.data_inventory?.project_json || 0}, media sampel {candidate.data_inventory?.media_files_sample || 0}.</p>)}
        <p>Jangan membuat proyek baru atau menghapus folder data sebelum lokasi database yang benar dipulihkan.</p>
      </Notice>}
      <div className="stats">
        <Stat label="Proyek" value={hasDashboard ? (d.projects ?? 0) : "—"} />
        <Stat label="Batch" value={hasDashboard ? (d.batches ?? 0) : "—"} hint={hasDashboard ? `${d.batches_running ?? 0} berjalan` : "Data belum dibaca"} />
        <Stat label="Video sumber" value={hasDashboard ? (d.videos ?? 0) : "—"} />
        <Stat label="Menunggu review" value={hasDashboard ? (d.videos_review ?? 0) : "—"} tone="warn" />
        <Stat label="Video gagal" value={hasDashboard ? (d.videos_failed ?? 0) : "—"} tone={d.videos_failed ? "err" : undefined} />
        <Stat label="Video hasil diekspor" value={hasDashboard ? (d.exports_done ?? 0) : "—"} tone="ok" />
      </div>
      {!hasDashboard && loading && <Loading text="Membaca ringkasan dari database persisten…" />}
      <DailyMonitoring />
      <div className="grid-2">
        <Card title="Batch terbaru" actions={<a href="#/batches" className="btn btn-sm">Semua batch</a>}>
          {d.recent_batches && d.recent_batches.length ? (
            <table className="table">
              <thead><tr><th>Batch</th><th>Proyek</th><th>Template</th><th>Status</th><th style={{ width: 160 }}>Progres</th></tr></thead>
              <tbody>
                {d.recent_batches.map((b) => (
                  <tr key={b.id} className="clickable" tabIndex={0} aria-label={`Buka batch ${b.name}`}
                    onClick={() => { window.location.hash = `/batches/${b.id}`; }}
                    onKeyDown={(event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); window.location.hash = `/batches/${b.id}`; } }}>
                    <td><strong>{b.name}</strong><div className="small muted">{b.stats.total} video · {b.final_duration} dtk · {tripLabel(b.trip_mode)}</div></td>
                    <td>{b.project_name}</td>
                    <td>{b.template_name}</td>
                    <td><StatusBadge status={b.status} label={b.status_label} />
                      {b.stats.wait_reason && <div className="small muted" title={b.stats.wait_reason}>{b.stats.wait_reason}</div>}
                    </td>
                    <td><ProgressBar value={b.stats.progress} />
                      <div className="small muted">{b.stats.processing-b.stats.admission_wait} aktif · {b.stats.waiting} antre</div>
                      {b.stats.waiting > 0 && <div className="small muted">Antrean {Math.round(b.stats.oldest_wait_seconds || 0)} dtk · defer {b.stats.defer_count || 0}×</div>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : hasDashboard ? <Empty>Belum ada batch. Buat proyek lalu tambahkan batch video.</Empty> : <Empty>Menunggu data batch dibaca dari database.</Empty>}
        </Card>
        <Card title="Perangkat aktif" actions={<a href="#/settings" className="btn btn-sm">Detail</a>}>
          <dl className="kv">
            <dt>Mode pemrosesan</dt><dd><StatusBadge status={hw.mode === "cuda" ? "done" : "paused"} label={hw.mode === "cuda" ? "GPU / CUDA" : "CPU"} /></dd>
            <dt>Nama perangkat</dt><dd>{hw.device_name || "–"}</dd>
            <dt>Status CUDA</dt><dd>{hw.cuda_status || "–"}</dd>
            <dt>Encoder GPU (NVENC)</dt><dd>{hw.nvenc_available ? "Tersedia" : "Tidak tersedia (libx264)"}</dd>
            <dt>RAM</dt><dd>{hw.ram_total_gb ? `${hw.ram_available_gb} / ${hw.ram_total_gb} GB tersedia` : "–"}</dd>
            <dt>CPU</dt><dd>{hw.cpu_cores} core</dd>
            <dt>Concurrency</dt><dd>rekomendasi {hw.recommended_concurrency}, maks {hw.max_concurrency}</dd>
          </dl>
        </Card>
      </div>
      <Card title="Ekspor terbaru" actions={<a href="#/exports" className="btn btn-sm">Riwayat ekspor</a>}>
        {d.recent_exports && d.recent_exports.length ? (
          <table className="table">
            <thead><tr><th>File</th><th>Jenis</th><th>Status</th><th>Waktu</th></tr></thead>
            <tbody>
              {d.recent_exports.map((e) => (
                <tr key={e.id}>
                  <td className="mono small">{e.output_path ? e.output_path.split(/[\\/]/).pop() : "–"}</td>
                  <td>{e.kind === "final" ? "Video hasil" : "Potongan individual"}</td>
                  <td><StatusBadge status={e.status === "done" ? "done" : e.status === "failed" ? "failed" : "running"} label={e.status} /></td>
                  <td className="small">{fmtDate(e.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : <Empty>Belum ada ekspor.</Empty>}
      </Card>
    </div>
  );
}
