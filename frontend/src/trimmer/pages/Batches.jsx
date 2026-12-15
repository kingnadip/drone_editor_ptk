import { useEffect, useState } from "react";
import { DeleteBatchModal, ZipButton } from "../components/BatchActions.jsx";
import BatchFromDownloadModal from "../components/BatchFromDownloadModal.jsx";
import CreateBatchModal from "../components/CreateBatchModal.jsx";
import { Card, Empty, ErrorBox, Loading, ProgressBar, StatusBadge } from "../components/ui.jsx";
import { navigate, useLoad, usePolling } from "../hooks/useApi.js";
import { api, fmtDate, tripLabel } from "../services/api.js";

export default function Batches({ query = {} }) {
  const { data, error, loading, reload } = useLoad((signal) => api.batches(undefined, { signal }), [], { persist: true });
  const queue = useLoad(api.trimmerQueueStatus, [], { persist: true });
  usePolling(queue.reload, 60000);
  const liveQueue = useLoad(api.trimmerQueueLive, [], { persist: false });
  const live = liveQueue.data;
  const liveWorkers = Array.isArray(live?.worker_activity) ? live.worker_activity : [];
  const liveBusy = Number(live?.counts?.pending_total || 0) > 0 || Number(live?.counts?.worker_active || 0) > 0;
  usePolling(liveQueue.reload, liveBusy ? 3000 : 15000);
  const q = queue.data;
  const [open, setOpen] = useState(false);
  const [dlOpen, setDlOpen] = useState(!!query.import);
  const [delBatch, setDelBatch] = useState(null);
  useEffect(() => { if (query.import) setDlOpen(true); }, [query.import]);
  const hasActiveBatches = (data || []).some((batch) => ["queued", "running"].includes(batch.status));
  usePolling(reload, hasActiveBatches ? 10000 : 60000);
  const projectGroups = (data || []).reduce((groups, batch) => {
    const key = String(batch.project_id ?? `unassigned-${batch.id}`);
    if (!groups.has(key)) groups.set(key, { projectId: batch.project_id, projectName: batch.project_name || "Proyek belum teridentifikasi", batches: [] });
    groups.get(key).batches.push(batch);
    return groups;
  }, new Map());
  return (
    <div className="page">
      <header className="page-head">
        <div><h1>Batch Processing</h1><p className="muted">Batch dikelompokkan di dalam proyek simpul transportasi. Untuk proses otomatis, satu proyek mewakili satu simpul dan satu batch mewakili satu tanggal kejadian. Scheduler global dapat menjalankan hingga tiga proyek/simpul unik secara bersamaan jika headroom RAM, CPU, dan disk mengizinkan; kapasitas turun otomatis pada perangkat terbatas. Hanya satu video aktif per proyek, simpul, dan batch. Maksimal 24 video per batch. Setiap video dianalisis terpisah dan
          menghasilkan satu video hasil sendiri (24 video masuk → 24 video hasil, masing-masing 15–60 detik (kelipatan 5)).</p></div>
        <div className="row">
          <button className="btn" onClick={() => setDlOpen(true)}>Batch dari hasil unduhan</button>
          <button className="btn btn-primary" onClick={() => setOpen(true)}>Batch baru</button>
        </div>
      </header>
      <ErrorBox error={error} onRetry={reload} />
      <Card title="Antrean produksi & throughput (60 menit terakhir)">
        {live && <p className="small muted" role="status">
          Live {live.counts?.worker_active ?? 0} worker aktif · {live.counts?.processing ?? 0} diproses · {live.counts?.queued ?? 0} menunggu · {live.counts?.retry_wait ?? 0} retry tertunda · diperbarui {live.updated_at || "—"}
        </p>}
        {liveWorkers.length > 0 && <p className="small muted">
          Progres worker lokal: {liveWorkers.map((worker) => `#${worker.item_id} ${worker.stage || worker.phase || "aktif"}${worker.progress != null ? ` ${Math.round(worker.progress * 100)}%` : ""} · ${Math.round(worker.seconds_since_progress || 0)} dtk sejak progres${worker.watchdog_cancel_requested ? " · watchdog meminta berhenti aman" : ""}`).join(" | ")}
        </p>}
        {Number(live?.stall_watchdog?.cancel_requested || 0) > 0 && <p className="small" role="status">
          Watchdog telah meminta {live.stall_watchdog.cancel_requested} worker berhenti pada checkpoint aman. Reservasi tidak dilepas sebelum worker benar-benar keluar.
        </p>}
        <ErrorBox error={liveQueue.error} onRetry={liveQueue.reload} />
        <ErrorBox error={queue.error} onRetry={queue.reload} />
        {q?.snapshot_status === "warming" && <p className="small muted" role="status">Snapshot antrean sedang disiapkan di background. Halaman tetap dapat digunakan tanpa menunggu pemindaian riwayat selesai.</p>}
        {q?.snapshot_status === "stale" && <p className="small muted" role="status">Menampilkan snapshot antrean terakhir sambil pembaruan berjalan. Umur snapshot {q.snapshot_age_seconds ?? "?"} detik.{q.refresh_error ? ` Refresh: ${q.refresh_error}` : ""}</p>}
        {q?.snapshot_status === "error" && <p className="small muted" role="status">Snapshot antrean belum tersedia. Backend akan mencoba ulang otomatis. {q.refresh_error || ""}</p>}
        {q?.snapshot_status === "degraded" && <p className="small muted" role="status">
          Snapshot lengkap sedang dipulihkan; ringkasan historis sementara disembunyikan agar data lama tidak ditampilkan sebagai data terbaru.
          Antrean database saat ini: {q.counts?.active ?? "—"} worker lokal aktif · {q.counts?.queued ?? "—"} menunggu · {q.counts?.retry ?? "—"} retry.
          {q.full_snapshot_age_seconds != null ? ` Umur snapshot lengkap sebelumnya ${Math.round(q.full_snapshot_age_seconds)} detik.` : ""}
          {q.refresh_recovery_active ? " Pemulihan terisolasi sedang berjalan." : ""}
          {q.refresh_error ? ` ${q.refresh_error}` : ""}
        </p>}
        {q?.snapshot_status === "stale" && <p className="small muted" role="alert">
          Snapshot lengkap kedaluwarsa dan ringkasan live terbatas tidak tersedia. Data historis disembunyikan agar angka lama tidak dianggap kondisi saat ini.
          {q.snapshot_age_seconds != null ? ` Umur snapshot ${Math.round(q.snapshot_age_seconds)} detik.` : ""}
          {q.refresh_error ? ` ${q.refresh_error}` : ""}
        </p>}
        {q && q.snapshot_status !== "degraded" && q.snapshot_status !== "stale" && <><div className="grid-2" style={{gap:16}}>
          <div><strong>{q.hour.analyzed_videos} video selesai dianalisis</strong><p className="small muted">{q.hour.analyzed_master_nodes}/{q.master_nodes} simpul master unik</p></div>
          <div><strong>{q.hour.technical_qa_videos} video hasil lolos QA teknis</strong><p className="small muted">{q.hour.technical_qa_master_nodes}/{q.master_nodes} simpul master unik · {q.hour.outputs_needing_review} perlu review</p></div>
          <div><strong>{q.counts.active} aktif · {q.counts.queued} antre</strong><p className="small muted">{q.counts.admission_wait} menunggu resource · {q.counts.same_node_wait || 0} menunggu simpul yang sedang aktif · {q.counts.same_project_wait || 0} menunggu proyek aktif · {q.counts.same_batch_wait || 0} menunggu batch aktif · {q.counts.hourly_cooldown_wait || 0} menunggu slot simpul+tanggal+jam (data waktu lama: fallback 60 menit) · {q.counts.retry} retry · {q.counts.remote} milik PC lain · {q.counts.orphan} perlu pemeriksaan</p></div>
          <div><strong>CPU {q.cpu_percent ?? "—"}% · RAM bebas {q.ram_free_gb ?? "—"} GiB</strong><p className="small muted">Disk {q.disk_free_gib} GiB · slot bersama {q.admission.active_slots}/{q.capacity} · analisis efektif {q.concurrency?.effective_limit ?? q.capacity}/{q.concurrency?.global_target_limit ?? 3} · target global {q.concurrency?.global_target_limit ?? 3} · satu video per simpul/proyek/batch · ekspor prioritas menunggu {q.admission.render_waiters || 0} · aging background {q.admission.background_aging_seconds ?? 900}s · profil {q.profile}</p><p className="small muted">Budget Trimmer: {q.admission.capacity?.max_jobs ?? q.capacity} worker · reserve disk {q.admission.capacity?.minimum_free_disk_gb ?? 2} GiB · {q.admission.capacity?.reason || "kapasitas belum dihitung"}</p><p className="small muted">Aktif: {Object.entries(q.admission.active_roles||{}).map(([k,v])=>`${k}: ${v}`).join(" · ")||"—"} · Menunggu: {Object.entries(q.admission.waiting_roles||{}).map(([k,v])=>`${k}: ${v}`).join(" · ")||"—"}</p>{q.admission.recent_slots?.length>0&&<p className="small muted">Slot terakhir: {q.admission.recent_slots.at(-1).role} · tunggu {q.admission.recent_slots.at(-1).wait_seconds} dtk · kerja {q.admission.recent_slots.at(-1).work_seconds} dtk</p>}<p className="small muted">Slot cluster: {q.cluster_analysis_slots?.enforced ? `${q.cluster_analysis_slots.active_slots ?? "?"}/3 aktif · ${q.cluster_analysis_slots.free_slots ?? 0} tersedia` : `tidak ditegakkan lintas-PC (${q.cluster_analysis_slots?.mode || "independent"})`} · {q.cluster_analysis_slots?.note || ""}</p><p className="small muted">Dispatcher: {q.dispatcher?.last_candidate_rows ?? 0} kandidat dipindai · {q.dispatcher?.last_owned_candidates ?? 0} milik PC ini · query {q.dispatcher?.last_query_seconds ?? 0}s · ranking {q.dispatcher?.last_rank_seconds ?? 0}s · dispatch {q.dispatcher?.last_dispatch_seconds ?? 0}s · dipilih {q.dispatcher?.last_selected_count ?? 0}. Alasan skip: {Object.entries(q.dispatcher?.last_skip_counts || {}).map(([k,v])=>`${k} ${v}`).join(" · ") || "—"}</p></div>
        </div><p className="small muted">{q.reasons.length ? q.reasons.join(" · ") : "Tidak ada hambatan resource yang terdeteksi saat pemeriksaan."} · diperbarui {fmtDate(q.updated_at)}</p>
        {q.examples.map(x => <div key={x.id} className="small" style={{paddingBlock:6}}><strong>{x.filename}</strong> · {x.stage || x.queue_state} · {((x.progress || 0)*100).toFixed(1)}%{x.started_at && ` · mulai ${fmtDate(x.started_at)}`}{x.seconds_since_progress != null && ` · pembaruan progres ${x.seconds_since_progress}s lalu`}{x.seconds_since_progress >= 300 && " · periksa log (belum tentu hang)"}</div>)}
        <p className="small muted">QA teknis bukan verifikasi isi; hasil hitung dari auto-editorial lokal, bukan seluruh cluster. Target keberhasilan: 24 simpul unik/jam. Ambang 20 hanya peringatan minimum sementara, bukan target selesai; master harus memuat 24 simpul canonical aktif.</p></>}
      </Card>
      {loading && !data ? <Card><Loading /></Card> : data && data.length ? (
        [...projectGroups.values()].map((group) => (
          <Card key={String(group.projectId)} title={group.projectName}>
            <div className="small muted" style={{ marginBottom: 10 }}>{group.batches.length} batch · {group.batches.reduce((n, b) => n + b.stats.total, 0)} video · satu proyek untuk satu simpul transportasi pada proses otomatis</div>
            <div style={{overflowX:"auto"}}><table className="table">
              <thead><tr><th>Batch / tanggal kejadian</th><th>Template</th><th>Video</th><th>Durasi / video</th><th>Mode</th><th>Bersamaan</th><th>Status</th><th style={{ width: 160 }}>Progres</th><th>Aksi</th></tr></thead>
              <tbody>
                {group.batches.map((b) => (
                  <tr key={b.id} className="clickable" tabIndex={0} aria-label={`Buka batch ${b.name}`}
                    onClick={() => navigate(`/batches/${b.id}`)}
                    onKeyDown={(event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); navigate(`/batches/${b.id}`); } }}>
                    <td><strong>{b.name}</strong><div className="small muted">Dibuat {fmtDate(b.created_at)}</div></td>
                    <td>{b.template_name}</td>
                    <td>{b.stats.total} <span className="small muted">({b.stats.completed} dianalisis{b.stats.failed ? `, ${b.stats.failed} gagal` : ""})</span></td>
                    <td>{b.final_duration} dtk</td><td>{tripLabel(b.trip_mode)}</td><td>1 video/batch</td>
                    <td><StatusBadge status={b.status} label={b.status_label} />{b.recovered ? <div className="small muted">dipulihkan</div> : null}
                      {b.stats.wait_reason && <div className="small muted" title={b.stats.wait_reason}>{b.stats.wait_reason}</div>}</td>
                    <td><ProgressBar value={b.stats.progress} /><div className="small muted">{b.stats.processing-b.stats.admission_wait} aktif · {b.stats.waiting} antre</div>
                      {b.stats.active_stage && <div className="small muted">{b.stats.active_stage}</div>}
                      {b.stats.waiting > 0 && <div className="small muted">Antrean {Math.round(b.stats.oldest_wait_seconds || 0)} dtk · defer {b.stats.defer_count || 0}×{b.stats.next_retry_in_seconds != null ? ` · cek lagi ${Math.ceil(b.stats.next_retry_in_seconds)} dtk` : ""}</div>}</td>
                    <td className="nowrap" onClick={(e) => e.stopPropagation()}>
                      <ZipButton batchId={b.id} className="btn btn-sm" label="ZIP" />{" "}
                      <button className="btn btn-sm btn-danger-ghost" title="Hapus batch" onClick={() => setDelBatch(b)}>Hapus</button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table></div>
          </Card>
        ))
      ) : <Card><Empty>Belum ada batch.</Empty></Card>}
      {delBatch && <DeleteBatchModal batch={delBatch} onClose={() => setDelBatch(null)} onDeleted={reload} />}
      <CreateBatchModal open={open} onClose={() => setOpen(false)} onCreated={(b) => navigate(`/batches/${b.id}`)} />
      <BatchFromDownloadModal open={dlOpen} initialBatchId={query.import || null}
        onClose={() => { setDlOpen(false); if (query.import) navigate("/batches"); }}
        onCreated={(b) => navigate(`/batches/${b.id}`)} />
    </div>
  );
}
