import { useCallback, useEffect, useState } from "react";
import { Archive, CheckCircle2, Database, Download, FileArchive, HardDrive, Play, RefreshCw, ShieldCheck, UploadCloud, AlertTriangle } from "lucide-react";
import "./dataset-manager.css";

const API = "/api/v2/dataset-manager";
const TRAINING_API = "/api/training";
const fmt = (n) => {
  const value = Number(n || 0);
  if (value >= 1024 ** 3) return `${(value / 1024 ** 3).toFixed(2)} GB`;
  if (value >= 1024 ** 2) return `${(value / 1024 ** 2).toFixed(0)} MB`;
  return `${value.toLocaleString("id-ID")} byte`;
};

async function fileFingerprint(file) {
  if (!globalThis.crypto?.subtle) return "";
  const edge = 1024 * 1024;
  const first = new Uint8Array(await file.slice(0, Math.min(edge, file.size)).arrayBuffer());
  const last = new Uint8Array(await file.slice(Math.max(0, file.size - edge), file.size).arrayBuffer());
  const size = new TextEncoder().encode(String(file.size));
  const combined = new Uint8Array(first.length + last.length + size.length);
  combined.set(first, 0); combined.set(last, first.length); combined.set(size, first.length + last.length);
  const digest = new Uint8Array(await globalThis.crypto.subtle.digest("SHA-256", combined));
  return Array.from(digest, (byte) => byte.toString(16).padStart(2, "0")).join("");
}

async function request(path, options = {}, timeoutMs = 120000) {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const headers = { ...(options.body && !(options.body instanceof Blob) ? { "Content-Type": "application/json" } : {}), ...(options.headers || {}) };
    const response = await fetch(path, { cache: "no-store", ...options, headers, signal: controller.signal });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(body.detail || `HTTP ${response.status}`);
    return body;
  } finally { window.clearTimeout(timer); }
}

function Status({ value }) {
  const text = String(value || "unknown").replaceAll("_", " ");
  const tone = ["prepared", "integrity verified", "extracted", "completed"].includes(text) ? "ok"
    : ["quarantined", "failed", "blocked", "manual required"].includes(text) ? "bad"
      : ["uploaded", "downloaded", "prepared with blockers", "uploading", "downloading", "verifying", "extracting", "queued", "interrupted"].includes(text) ? "busy" : "neutral";
  return <span className={`dm-status dm-status-${tone}`}>{text}</span>;
}

export default function DatasetManagerPanel() {
  const [manager, setManager] = useState(null);
  const [catalog, setCatalog] = useState([]);
  const [downloadJobs, setDownloadJobs] = useState([]);
  const [file, setFile] = useState(null);
  const [form, setForm] = useState({ dataset_id: "", name: "", version: "1.0", license: "Belum diverifikasi", license_status: "unknown", source_url: "", category: "aerial_traffic", notes: "" });
  const [busy, setBusy] = useState("");
  const [progress, setProgress] = useState(0);
  const [uploadId, setUploadId] = useState("");
  const [splitReviews, setSplitReviews] = useState({});
  const [epochs, setEpochs] = useState(58);
  const [batchSize, setBatchSize] = useState(2);
  const [training, setTraining] = useState(null);
  const [licenseEdits, setLicenseEdits] = useState({});
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");

  const refresh = useCallback(async () => {
    const [snapshot, trainingStatus, catalogStatus, jobStatus] = await Promise.all([
      request(API, {}, 30000),
      request(`${TRAINING_API}/rtdetrv4/training/status`, {}, 30000).catch(() => null),
      request(`${API}/catalog`, {}, 30000).catch(() => ({ datasets: [] })),
      request(`${API}/download-jobs`, {}, 30000).catch(() => ({ jobs: [] })),
    ]);
    setManager(snapshot);
    setTraining(trainingStatus);
    setCatalog(catalogStatus.datasets || []);
    setDownloadJobs(jobStatus.jobs || []);
  }, []);

  useEffect(() => {
    let active = true;
    const load = async () => { try { if (active) await refresh(); } catch (e) { if (active) setError(e.message || String(e)); } };
    void load();
    const timer = window.setInterval(() => { if (document.visibilityState === "visible") void load(); }, 30000);
    return () => { active = false; window.clearInterval(timer); };
  }, [refresh]);

  useEffect(() => {
    const active = downloadJobs.some((job) => ["queued", "downloading", "verifying", "extracting"].includes(job.status));
    if (!active) return undefined;
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") void refresh().catch(() => {});
    }, 2500);
    return () => window.clearInterval(timer);
  }, [downloadJobs, refresh]);

  const datasets = manager?.datasets || [];
  const pending = manager?.pending_uploads || [];
  const storage = manager?.storage || {};
  function updateForm(key, value) { setForm((current) => ({ ...current, [key]: value })); }

  async function uploadChunks(id, currentFile, chunkSize, missingChunks) {
    const chunks = missingChunks || Array.from({ length: Math.ceil(currentFile.size / chunkSize) }, (_, i) => i);
    for (let cursor = 0; cursor < chunks.length; cursor += 1) {
      const index = chunks[cursor];
      const start = index * chunkSize;
      const end = Math.min(currentFile.size, start + chunkSize);
      const chunk = currentFile.slice(start, end);
      let sent = false;
      let lastError = null;
      for (let attempt = 0; attempt < 3 && !sent; attempt += 1) {
        try {
          const response = await fetch(`${API}/uploads/${id}/chunks/${index}`, {
            method: "PUT", headers: { "Content-Type": "application/octet-stream" }, body: chunk,
          });
          const result = await response.json().catch(() => ({}));
          if (!response.ok) throw new Error(result.detail || `HTTP ${response.status}`);
          sent = true;
        } catch (e) { lastError = e; if (attempt < 2) await new Promise((resolve) => window.setTimeout(resolve, 700 * (attempt + 1))); }
      }
      if (!sent) throw lastError || new Error(`Chunk ${index} gagal diunggah.`);
      setProgress(Math.round(((cursor + 1) / Math.max(1, chunks.length)) * 100));
    }
  }

  async function startUpload(existingUploadId = "") {
    if (!file) { setError("Pilih arsip dataset terlebih dahulu."); return; }
    if (!form.dataset_id.trim() || !form.name.trim()) { setError("Dataset ID dan nama dataset wajib diisi."); return; }
    const rightsApproved = ["commercial_allowed", "research_only"].includes(form.license_status);
    if (!existingUploadId && rightsApproved && !window.confirm(`Konfirmasi: Anda sudah memeriksa lisensi dan menyetujui status ${form.license_status === "commercial_allowed" ? "penggunaan komersial" : "riset/nonkomersial"} untuk dataset ini?`)) return;
    setBusy(existingUploadId ? "resume" : "upload"); setError(""); setNotice(""); setProgress(0);
    try {
      let id = existingUploadId;
      let session;
      const fingerprint = await fileFingerprint(file);
      if (id) {
        session = await request(`${API}/uploads/${id}`, {}, 30000);
        if (session.filename !== file.name || Number(session.size_bytes) !== file.size) throw new Error("File yang dipilih tidak cocok dengan sesi upload. Pilih file dengan nama dan ukuran yang sama.");
        if (session.upload_fingerprint && fingerprint && session.upload_fingerprint !== fingerprint) throw new Error("Isi file berbeda dari sesi upload sebelumnya meskipun nama dan ukurannya sama. Jangan lanjutkan sesi ini.");
      } else {
        session = await request(`${API}/uploads/init`, { method: "POST", body: JSON.stringify({
          ...form, filename: file.name, size_bytes: file.size, rights_review_confirmed: rightsApproved, fingerprint,
        }) });
        id = session.upload_id;
      }
      setUploadId(id);
      const state = existingUploadId ? session : await request(`${API}/uploads/${id}`, {}, 30000);
      await uploadChunks(id, file, Number(state.chunk_size_bytes || session.chunk_size_bytes), state.missing_chunks || []);
      await request(`${API}/uploads/${id}/complete`, { method: "POST" }, 180000);
      setNotice(`Upload ${file.name} selesai. Lanjutkan verifikasi integritas dan ekstraksi.`);
      setUploadId(""); setProgress(100);
      await refresh();
    } catch (e) {
      setError(e.message || String(e));
      try { await refresh(); } catch { /* retain current UI state */ }
    } finally { setBusy(""); }
  }

  async function startDatasetDownload(dataset) {
    if (!window.confirm(`Unduh ${dataset.name} dari sumber resmi? Batas otomatis 10 GB per dataset. File parsial akan dipertahankan jika koneksi terputus.`)) return;
    setBusy(`download:${dataset.dataset_id}`); setError(""); setNotice("");
    try {
      const job = await request(`${API}/catalog/${encodeURIComponent(dataset.dataset_id)}/download`, { method: "POST" }, 30000);
      setNotice(`Download dimulai: ${dataset.name}. Job ${job.job_id}. Setelah selesai dataset otomatis diverifikasi, diekstrak, dan diregistrasikan.`);
      await refresh();
    } catch (e) { setError(e.message || String(e)); }
    finally { setBusy(""); }
  }

  async function resumeDatasetDownload(job) {
    setBusy(`resume-download:${job.job_id}`); setError(""); setNotice("");
    try {
      const next = await request(`${API}/download-jobs/${encodeURIComponent(job.job_id)}/resume`, { method: "POST" }, 30000);
      setNotice(`Melanjutkan unduhan ${job.dataset_id}. Job ${next.job_id}.`);
      await refresh();
    } catch (e) { setError(e.message || String(e)); }
    finally { setBusy(""); }
  }

  function downloadJobFor(datasetId) {
    return downloadJobs.find((job) => job.dataset_id === datasetId && ["queued", "downloading", "verifying", "extracting"].includes(job.status));
  }

  function splitReviewFor(dataset) {
    return splitReviews[`${dataset.dataset_id}:${dataset.version}`] || { confirmed: false, count: 3 };
  }

  function updateSplitReview(dataset, field, value) {
    const key = `${dataset.dataset_id}:${dataset.version}`;
    setSplitReviews((current) => ({ ...current, [key]: { ...(current[key] || { confirmed: false, count: 3 }), [field]: value } }));
  }

  async function prepareWithReview(dataset) {
    const review = splitReviewFor(dataset);
    await datasetAction(dataset, "prepare", { source_grouping_confirmed: review.confirmed, source_group_count: Number(review.count) });
  }

  async function datasetAction(dataset, action, payload = {}) {
    const key = `${dataset.dataset_id}:${dataset.version}:${action}`;
    setBusy(key); setError(""); setNotice("");
    try {
      const result = await request(`${API}/datasets/${encodeURIComponent(dataset.dataset_id)}/${encodeURIComponent(dataset.version)}/${action}`, {
        method: "POST", ...(action === "prepare" ? { body: JSON.stringify(payload) } : {}),
      }, action === "verify" ? 600000 : 900000);
      if (action === "prepare") {
        const blockers = result.preparation?.training_blockers || [];
        setNotice(result.training_ready ? `${dataset.name}: training-ready untuk RT-DETRv4-S.` : `${dataset.name}: persiapan selesai, masih ada ${blockers.length} penghalang training.`);
      } else setNotice(`${dataset.name}: ${action} berhasil.`);
      await refresh();
    } catch (e) { setError(e.message || String(e)); }
    finally { setBusy(""); }
  }

  async function saveLicense(dataset) {
    const key = `${dataset.dataset_id}:${dataset.version}`;
    const nextStatus = licenseEdits[key] ?? dataset.license_status ?? "unknown";
    const approved = ["commercial_allowed", "research_only"].includes(nextStatus);
    if (approved && !window.confirm(`Konfirmasi: ketentuan lisensi ${dataset.license || "dataset ini"} sudah Anda periksa dan mengizinkan ${nextStatus === "commercial_allowed" ? "penggunaan komersial" : "training untuk riset/nonkomersial"}?`)) return;
    setBusy(`license:${key}`); setError(""); setNotice("");
    try {
      await request(`${API}/datasets/${encodeURIComponent(dataset.dataset_id)}/${encodeURIComponent(dataset.version)}/license`, {
        method: "POST", body: JSON.stringify({ license: dataset.license || "Belum diverifikasi", license_status: nextStatus,
          source_url: dataset.source_url || "", rights_review_confirmed: approved }),
      });
      setNotice(`${dataset.name}: review lisensi diperbarui. Jalankan persiapan ulang jika status training sebelumnya sudah berubah.`);
      await refresh();
    } catch (e) { setError(e.message || String(e)); }
    finally { setBusy(""); }
  }

  async function startTraining(dataset) {
    if (!window.confirm(`Mulai training RT-DETRv4-S untuk ${dataset.name} versi ${dataset.version}? Model hasil training tetap menjadi kandidat dan tidak diaktifkan otomatis.`)) return;
    setBusy(`train:${dataset.dataset_id}:${dataset.version}`); setError(""); setNotice("");
    try {
      const result = await request(`${TRAINING_API}/external-datasets/${encodeURIComponent(dataset.dataset_id)}/${encodeURIComponent(dataset.version)}/train-rtdetrv4`, {
        method: "POST", body: JSON.stringify({ epochs: Number(epochs), batch_size: Number(batchSize), workers: 2 }),
      }, 60000);
      setNotice(`Training dimulai: ${result.job_id}. Periksa status job di bawah.`);
      await refresh();
    } catch (e) { setError(e.message || String(e)); }
    finally { setBusy(""); }
  }

  const activeTraining = training?.active_job;

  return <section className="uaip-panel dm-dataset-manager">
    <div className="uaip-panel-title"><div><h2><Database size={17} /> Dataset Manager · Upload & Training</h2>
      <p>Unduh otomatis dataset publik yang terverifikasi berukuran maksimal 10 GB per dataset, atau unggah arsip yang Anda unduh sendiri. Download dan upload dapat dilanjutkan setelah koneksi terputus.</p></div>
      <button className="btn btn-sm" type="button" onClick={() => void refresh()} disabled={!!busy}><RefreshCw size={13} /> Refresh</button>
    </div>
    {error && <div className="dm-message dm-message-error"><AlertTriangle size={15} />{error}</div>}
    {notice && <div className="dm-message dm-message-ok"><CheckCircle2 size={15} />{notice}</div>}

    <div className="dm-storage-grid">
      <div><span><HardDrive size={14} /> Lokasi penyimpanan persisten</span><b>{storage.storage_root || "Memuat…"}</b><small>Upload web: {storage.incoming_path || "—"} · Impor CMD: {storage.inbox_path || "—"} · Hasil ekstrak: {storage.raw_path || "—"}</small></div>
      <div><span>Storage bebas</span><b>{fmt(storage.free_bytes)}</b><small>Setelah reserve + reservasi upload: {fmt(storage.available_after_reserve_bytes)} · reservasi: {fmt(storage.reserved_pending_upload_bytes)}</small></div>
      <div><span>Batas upload / download</span><b>{fmt(storage.effective_max_upload_bytes)}</b><small>Download otomatis maks. 10 GB per dataset · upload chunk {fmt(storage.chunk_size_bytes)}</small></div>
      <div><span>Dataset siap training</span><b>{manager?.summary?.training_ready ?? 0}</b><small>{manager?.summary?.total ?? 0} dataset terdaftar</small></div>
    </div>

    <div className="dm-catalog-panel">
      <div className="dm-catalog-heading"><div><h3><Database size={16} /> Katalog dataset drone · download dan instalasi</h3><p>Tekan Download untuk mengambil file dari sumber resmi. Sistem otomatis melanjutkan file parsial, memeriksa checksum/arsip, mengekstrak, dan mendaftarkan dataset. Batas 10 GB berlaku untuk setiap dataset; dataset lebih besar diarahkan ke impor manual.</p></div></div>
      <div className="dm-catalog-list">
        {catalog.map((item) => {
          const job = downloadJobFor(item.dataset_id);
          const installed = item.installed;
          const supported = !!item.download?.supported;
          const jobPct = job?.file_total_bytes ? Math.min(100, Math.round(100 * Number(job.file_bytes || 0) / Number(job.file_total_bytes))) : 0;
          return <div className="dm-catalog-row" key={item.dataset_id}>
            <div className="dm-catalog-main"><b>{item.name}</b><small>{item.dataset_id} · {item.license || "Lisensi belum dicatat"}</small><small>{item.download?.estimated_size_label || (item.metadata?.download_size_gb ? `~${item.metadata.download_size_gb} GiB` : "Ukuran diperiksa saat download")}</small>
              {item.download?.manual_reason && <small className="dm-manual-reason">{item.download.manual_reason}</small>}
              {job && <div className="dm-job-progress"><Status value={job.status} /><span>{job.message || job.stage || "Memproses"}</span>{jobPct > 0 && <small>{jobPct}% file saat ini</small>}<div className="dm-progress"><span style={{ width: `${jobPct}%` }} /></div></div>}
            </div>
            <div className="dm-catalog-actions">
              {installed && <Status value={installed.status} />}
              {job && <Status value={job.status} />}
              {supported && !installed?.extraction_path && !job && <button className="btn btn-sm btn-primary" disabled={!!busy} onClick={() => void startDatasetDownload(item)}><Download size={13} /> Download</button>}
              {!supported && <a href={item.source_url} target="_blank" rel="noreferrer">Sumber resmi</a>}
              {installed?.extraction_path && <small className="dm-installed-path">Terpasang</small>}
            </div>
          </div>;
        })}
      </div>
      {downloadJobs.filter((job) => ["failed", "interrupted"].includes(job.status)).length > 0 && <div className="dm-pending"><h3>Download gagal/terputus · file parsial dipertahankan</h3>{downloadJobs.filter((job) => ["failed", "interrupted"].includes(job.status)).slice(0, 8).map((job) => <div className="dm-pending-row" key={job.job_id}><div><b>{job.dataset_id}</b><small>{job.error || job.message || job.status}</small></div><button className="btn btn-sm" disabled={!!busy} onClick={() => void resumeDatasetDownload(job)}>Resume download</button></div>)}</div>}
    </div>

    <div className="dm-upload-grid">
      <div className="dm-upload-form">
        <h3><UploadCloud size={16} /> Unggah dataset yang sudah diunduh</h3>
        <div className="dm-form-grid">
          <label>Dataset ID<input value={form.dataset_id} onChange={(e) => updateForm("dataset_id", e.target.value)} placeholder="songdo_vision_v2" /></label>
          <label>Versi<input value={form.version} onChange={(e) => updateForm("version", e.target.value)} placeholder="2026-v2" /></label>
          <label className="dm-span-2">Nama dataset<input value={form.name} onChange={(e) => updateForm("name", e.target.value)} placeholder="Songdo Vision v2" /></label>
          <label>Lisensi / ketentuan<input value={form.license} onChange={(e) => updateForm("license", e.target.value)} placeholder="CC BY 4.0" /></label>
          <label>Status hak penggunaan<select value={form.license_status} onChange={(e) => updateForm("license_status", e.target.value)}>
            <option value="unknown">Belum diverifikasi</option><option value="commercial_allowed">Komersial diizinkan · sudah diverifikasi</option><option value="research_only">Riset/nonkomersial saja</option><option value="permission_required">Perlu izin tertulis</option>
          </select></label>
          <label className="dm-span-2">Sumber resmi URL (opsional)<input value={form.source_url} onChange={(e) => updateForm("source_url", e.target.value)} placeholder="https://zenodo.org/..." /></label>
          <label>Kategori<select value={form.category} onChange={(e) => updateForm("category", e.target.value)}>
            <option value="aerial_traffic">Transportasi / aerial traffic</option><option value="object_detection">Object detection</option><option value="object_tracking">Object tracking</option><option value="camera_motion">Camera motion / stabilization</option><option value="multimodal">Multimodal / RGB-thermal-depth</option><option value="other">Lainnya</option>
          </select></label>
          <label className="dm-span-2">Catatan (opsional)<textarea value={form.notes} onChange={(e) => updateForm("notes", e.target.value)} rows={2} placeholder="Citation, split asli, hak penggunaan, atau catatan sumber…" /></label>
        </div>
        <label className="dm-file-picker"><FileArchive size={18} /><span>{file ? `${file.name} · ${fmt(file.size)}` : "Pilih arsip ZIP / TAR / TAR.GZ / TGZ"}</span><input type="file" accept=".zip,.tar,.tar.gz,.tgz" onChange={(e) => setFile(e.target.files?.[0] || null)} /></label>
        <div className="dm-upload-actions"><button type="button" className="btn btn-primary" disabled={!!busy || !file} onClick={() => void startUpload()}><UploadCloud size={14} /> {busy === "upload" ? "Mengunggah…" : "Upload dataset"}</button>
          <span>{progress > 0 ? `Upload ${progress}%` : "Resume otomatis per chunk jika koneksi gagal"}</span></div>
        {progress > 0 && <div className="dm-progress"><span style={{ width: `${progress}%` }} /></div>}
        <p className="dm-hint">File upload disimpan di <code>{storage.incoming_path || "data/datasets/incoming"}</code>. Impor lokal CMD memakai <code>{storage.inbox_path || "data/datasets/inbox"}</code>. Maksimum mengikuti kapasitas disk dan reserve. Untuk folder dataset, ZIP seluruh folder beserta anotasi dan split aslinya. File sumber tidak diubah.</p>
      </div>
      <div className="dm-upload-side">
        <h3><ShieldCheck size={16} /> Alur keamanan dan training</h3>
        <ol><li><b>Upload / resume</b><small>Chunk 8 MiB, pemeriksaan ukuran dan SHA-256.</small></li><li><b>Verifikasi</b><small>CRC arsip, path traversal, symlink, ukuran ekstraksi, dan ruang disk.</small></li><li><b>Ekstraksi</b><small>Staging terpisah dan pemindahan atomik ke folder raw.</small></li><li><b>Persiapan</b><small>Deteksi COCO, YOLO, MOT, video, multimodal, label, split, dan duplikasi.</small></li><li><b>Training</b><small>RT-DETRv4-S hanya untuk paket YOLO yang lulus preflight dan review lisensi.</small></li></ol>
        <div className="dm-license-warning"><AlertTriangle size={15} /> Gratis diunduh tidak otomatis berarti boleh untuk komersial. Status lisensi default tetap belum diverifikasi.</div>
      </div>
    </div>

    {pending.length > 0 && <div className="dm-pending"><h3>Upload tertunda · dapat dilanjutkan</h3>{pending.map((item) => <div className="dm-pending-row" key={item.upload_id}><div><b>{item.filename}</b><small>{item.dataset_id}:{item.version} · {fmt(item.size_bytes)} · {item.progress_percent || 0}%</small></div><button type="button" className="btn btn-sm" disabled={!!busy || !file} onClick={() => void startUpload(item.upload_id)}>Lanjutkan upload</button></div>)}</div>}

    <div className="dm-training-options">
      <div><h3>Parameter training eksternal</h3><p>Konfirmasi split sumber/video dilakukan per dataset pada tabel. Training hanya tersedia jika train/val/test terpisah dari video/sesi sumber yang sama.</p></div>
      <label>Epoch<input type="number" min="5" max="300" value={epochs} onChange={(e) => setEpochs(Math.min(300, Math.max(5, Number(e.target.value))))} /></label>
      <label>Batch size<input type="number" min="1" max="8" value={batchSize} onChange={(e) => setBatchSize(Math.min(8, Math.max(1, Number(e.target.value))))} /></label>
    </div>

    <div className="dm-dataset-table-head"><h3><Archive size={16} /> Katalog dataset dan status proses</h3><span>Unggah · Verifikasi · Ekstrak · Persiapan · Training</span></div>
    <div className="uaip-table-wrap"><table><thead><tr><th>Dataset</th><th>Lisensi</th><th>Status</th><th>Isi / hasil analisis</th><th>Aksi</th></tr></thead><tbody>
      {datasets.map((dataset) => <tr key={`${dataset.dataset_id}:${dataset.version}`}>
        <td><b>{dataset.name}</b><small>{dataset.dataset_id} · v{dataset.version}</small><small>{fmt(dataset.archive_size_bytes)} · {dataset.archive_filename || "arsip katalog"}</small></td>
        <td>{dataset.license || "Belum diverifikasi"}<small>Hak: {dataset.license_status || "unknown"}</small>
          {dataset.archive_path && <div className="dm-license-edit"><select aria-label={`Review lisensi ${dataset.name}`} value={licenseEdits[`${dataset.dataset_id}:${dataset.version}`] ?? dataset.license_status ?? "unknown"} onChange={(e) => setLicenseEdits((current) => ({ ...current, [`${dataset.dataset_id}:${dataset.version}`]: e.target.value }))}>
            <option value="unknown">Belum diverifikasi</option><option value="commercial_allowed">Komersial diizinkan</option><option value="research_only">Riset/nonkomersial</option><option value="permission_required">Perlu izin</option>
          </select><button className="btn btn-sm" disabled={!!busy} onClick={() => void saveLicense(dataset)}>Simpan</button></div>}
        </td>
        <td><Status value={dataset.status} />{dataset.training_ready && <small className="dm-ready-label">Training ready</small>}</td>
        <td><small>{dataset.preparation?.file_counts ? `${dataset.preparation.file_counts.images} gambar · ${dataset.preparation.file_counts.videos} video · ${dataset.preparation.file_counts.json} JSON` : dataset.verification ? `${dataset.verification.entry_count} entri · ekstrak ${fmt(dataset.verification.uncompressed_bytes)}` : dataset.source_url || "Belum dianalisis"}</small>
          {dataset.preparation?.dataset_adapter && <small>Adapter: {dataset.preparation.dataset_adapter.adapter} · {dataset.preparation.dataset_adapter.ok === false ? dataset.preparation.dataset_adapter.error : "konversi tercatat"}</small>}
          {(dataset.preparation?.training_blockers || []).slice(0, 2).map((blocker) => <small className="dm-blocker" key={blocker}>{blocker}</small>)}
          {dataset.extraction_path && <div className="dm-split-review"><label><input type="checkbox" checked={splitReviewFor(dataset).confirmed} onChange={(e) => updateSplitReview(dataset, "confirmed", e.target.checked)} /> Split sumber/video sudah diverifikasi</label><input aria-label={`Jumlah grup sumber ${dataset.name}`} type="number" min="0" max="1000000" value={splitReviewFor(dataset).count} onChange={(e) => updateSplitReview(dataset, "count", Math.max(0, Number(e.target.value)))} /></div>}</td>
        <td><div className="dm-row-actions">
          {dataset.archive_path && ["uploaded", "quarantined"].includes(dataset.status) && <button className="btn btn-sm" disabled={!!busy} onClick={() => void datasetAction(dataset, "verify")}>Verifikasi</button>}
          {dataset.status === "integrity_verified" && <button className="btn btn-sm" disabled={!!busy} onClick={() => void datasetAction(dataset, "extract")}>Ekstrak</button>}
          {dataset.extraction_path && !dataset.preparation && <button className="btn btn-sm" disabled={!!busy} onClick={() => void prepareWithReview(dataset)}>Persiapkan</button>}
          {dataset.status === "prepared_with_blockers" && <button className="btn btn-sm" disabled={!!busy} onClick={() => void prepareWithReview(dataset)}>Ulangi persiapan</button>}
          {dataset.training_ready && <button className="btn btn-sm btn-primary" disabled={!!busy || !!activeTraining} onClick={() => void startTraining(dataset)}><Play size={12} /> Train RT-DETRv4</button>}
        </div></td>
      </tr>)}
      {!datasets.length && <tr><td colSpan="5" className="uaip-empty">Belum ada dataset unggahan. Dataset katalog resmi tetap tersedia pada bagian Dataset Registry.</td></tr>}
    </tbody></table></div>

    {activeTraining && <div className="dm-training-active"><b>Training aktif · {activeTraining.job_id}</b><Status value={activeTraining.status} /><span>{activeTraining.stage || "Memproses"}</span></div>}
    <p className="dm-hint">Training eksternal saat ini mendukung dataset deteksi berformat YOLO <code>data.yaml</code> dengan train/val/test, label lengkap, tanpa gambar duplikat lintas split, dan minimal tiga grup sumber yang dikonfirmasi operator. COCO, MOT, video-only, thermal, serta multimodal tetap dikatalogkan dan dianalisis, tetapi perlu adapter khusus sebelum training langsung. Model hasil training tidak dipromosikan otomatis ke produksi.</p>
  </section>;
}
