import { useEffect, useState } from "react";
import { Card, ErrorBox, Field, Loading, Notice, Segmented, useAction, useToast } from "../components/ui.jsx";
import { useLoad, usePolling } from "../hooks/useApi.js";
import { api } from "../services/api.js";
import DurationSlider from "../components/DurationSlider.jsx";

export default function Settings() {
  const s = useLoad(api.settings, []);
  const hw = useLoad((signal) => api.hardware(true, { signal }), []);
  const [v, setV] = useState(null);
  const [run, busy] = useAction();
  const toast = useToast();
  const [cleanupPreview, setCleanupPreview] = useState(null);
  const [cleanupCategories, setCleanupCategories] = useState(["temporary", "cache", "previews", "dataset_archives", "source_zip_archives", "python_cache"]);
  const [cleanupConfirmation, setCleanupConfirmation] = useState("");
  const [cleanupBusy, setCleanupBusy] = useState(false);
  useEffect(() => { if (s.data) setV(s.data.values); }, [s.data]);
  usePolling(async () => hw.setData(await api.hardware(false)), 300000);
  const loadCleanupPreview = async () => {
    try { setCleanupPreview(await api.storageCleanupPreview()); }
    catch (e) { toast(e.message || String(e), "err"); }
  };
  useEffect(() => { void loadCleanupPreview(); }, []);
  const runCleanup = async () => {
    if (cleanupConfirmation !== "HAPUS PERMANEN" || !cleanupCategories.length) return;
    setCleanupBusy(true);
    try {
      const result = await api.storageCleanup({ categories: cleanupCategories, confirmation: cleanupConfirmation });
      toast(`${result.deleted_count} item dihapus · ${(result.freed_bytes / 1048576).toFixed(1)} MB dibebaskan`, "ok");
      setCleanupConfirmation("");
      await loadCleanupPreview();
    } catch (e) { toast(e.message || String(e), "err"); }
    finally { setCleanupBusy(false); }
  };
  if (!v) return <div className="page"><Loading /></div>;
  const set = (k) => (val) => setV({ ...v, [k]: val });
  const num = (k) => (e) => set(k)(Number(e.target.value));
  const h = hw.data || {};
  return (
    <div className="page">
      <header className="page-head"><div><h1>Pengaturan</h1><p className="muted">Disimpan di database lokal (SQLite).</p></div>
        <button className="btn btn-primary" disabled={busy} onClick={() => run(() => api.updateSettings(v), "Pengaturan disimpan").then(s.reload)}>Simpan pengaturan</button></header>
      <ErrorBox error={s.error} onRetry={s.reload} />
      <div className="grid-2">
        <Card title="Default batch">
          <div className="form">
            <Field label="Durasi default tiap video hasil"><DurationSlider value={v.default_final_duration} onChange={set("default_final_duration")} live /></Field>
            <Field label="Mode perjalanan default"><Segmented value={v.default_trip_mode} onChange={set("default_trip_mode")} options={[{ value: "outbound", label: "Pergi saja" }, { value: "round_trip", label: "Pergi & kembali" }]} /></Field>
            <Field label="Target worker global lintas proyek" hint={`Rekomendasi saat ini ${h.recommended_concurrency ?? "–"} worker · batas hardware ${h.max_concurrency ?? "–"} worker`}>
              <Segmented value={v.global_trimmer_concurrency ?? 3} onChange={set("global_trimmer_concurrency")} options={[1, 2, 3].map((c) => ({ value: c, label: String(c) }))} /></Field>
            <label className="check"><input type="checkbox" checked={!!v.adaptive_trimmer_concurrency} onChange={(e) => set("adaptive_trimmer_concurrency")(e.target.checked)} /> Adaptive concurrency — naik/turunkan worker global 1–3 video berdasarkan RAM bebas, CPU, dan kapasitas perangkat</label>
            <p className="small muted">Setiap worker wajib berasal dari simpul transportasi, proyek, dan batch yang berbeda. Maksimal satu video aktif dari satu simpul/proyek/batch. Jika hanya satu proyek atau satu simpul yang tersedia, hanya satu video yang diproses meskipun target global 3.</p>
          </div>
        </Card>
        <Card title="Analisis">
          <Field label="Profil analisis Trimmer"><input value="Presisi / Referensi (sampling penuh)" readOnly /></Field>
          <p className="small muted">Profil Presisi mengembalikan cakupan deteksi Rev135.3 (maks. 1 FPS tanpa batas 48 sampel) dan preflight 5 frame. Optimasi decoder, cache deteksi dan antrean tetap aktif. Video yang sudah dianalisis dengan profil cepat Rev135.4 perlu dianalisis ulang bila hasilnya kurang sesuai.</p>
          <p className="small muted">Profil analisis dikalibrasi otomatis per video setelah scan awal. Nilai berikut adalah batas kerja, bukan parameter yang perlu diubah operator. Rentang klip minimum dan maksimum dikunci: 4–16 detik.</p>
          <div className="form grid-2">
            <Field label="Sampling frame maksimum (fps)" hint="Sampling aktual dibatasi durasi dan jumlah maksimum sampel; resource tidak menurunkan kualitas secara otomatis"><input type="number" value={v.analysis_sample_fps} readOnly disabled /></Field>
            <Field label="Lebar frame maksimum analisis (px)" hint="Resolusi efektif dikalibrasi otomatis per video"><input type="number" value={v.analysis_width} readOnly disabled /></Field>
            <Field label="Deteksi objek maksimum (fps)" hint="Batas referensi; laju aktual mengikuti sampling frame dan pengaturan detektor"><input type="number" value={v.detector_sample_fps} readOnly disabled /></Field>
            <Field label="Durasi potongan minimum (dtk) · tetap"><input type="number" value={4} readOnly disabled /></Field>
            <Field label="Durasi potongan maksimum (dtk) · tetap"><input type="number" value={16} readOnly disabled /></Field>
            <Field label="Porsi momen pendukung" hint="Bagian durasi final untuk footage pendukung"><input type="number" step="0.05" min="0" max="0.5" value={v.support_share} onChange={num("support_share")} /></Field>
            <label className="check"><input type="checkbox" checked={!!v.include_home_point} onChange={(e) => set("include_home_point")(e.target.checked)} /> Sertakan footage Home Point</label>
            <label className="check"><input type="checkbox" checked={!!v.generate_preview_proxy} onChange={(e) => set("generate_preview_proxy")(e.target.checked)} /> Buat proxy preview (H.265/4K)</label>
          </div>
        </Card>
        <Card title="Ekspor sumber asli">
          <p className="small muted">Ekspor otomatis Trimmer menggunakan hard cut dan penggabungan langsung. Tidak ada crossfade, filter enhancement, interpolasi, atau pembuatan frame sintetis.</p>
          <div className="form grid-2">
            <Field label="Mode ekspor"><select value={v.export_mode} onChange={(e) => set("export_mode")(e.target.value)}>
              <option value="auto">Otomatis (stream copy bila kompatibel)</option><option value="reencode">Selalu re-encode (paling akurat)</option><option value="copy">Paksa stream copy (potong di keyframe)</option></select></Field>
            <Field label="Tinggi maksimum (px)"><select value={v.export_max_height} onChange={(e) => set("export_max_height")(Number(e.target.value))}>
              <option value={0}>Asli (sesuai sumber)</option>
              {[720, 1080, 1440, 2160].map((x) => <option key={x} value={x}>Maks {x}p</option>)}</select></Field>
            <Field label="Codec video"><select value={v.export_codec || "h264"} onChange={(e) => set("export_codec")(e.target.value)}>
              <option value="h264">H.264 (kompatibel luas)</option><option value="hevc">H.265 / HEVC (ukuran lebih kecil)</option></select></Field>
            <Field label="Bitrate audio AAC"><select value={v.export_audio_bitrate || 320} onChange={(e) => set("export_audio_bitrate")(Number(e.target.value))}>
              {[192, 256, 320].map((x) => <option key={x} value={x}>{x} kbps</option>)}</select></Field>
            <Field label="Frame rate (bila sumber berbeda)"><input type="number" value={v.export_fps} onChange={num("export_fps")} /></Field>
            <Field label="Kualitas CRF (14–18 = sangat tinggi)" hint="Angka kecil = kualitas lebih tinggi, file lebih besar"><input type="number" min="12" max="28" value={v.export_crf} onChange={num("export_crf")} /></Field>
            <Field label="Preset encoder (slow/veryslow = terbaik)"><select value={v.export_preset} onChange={(e) => set("export_preset")(e.target.value)}>
              {["medium", "slow", "slower", "veryslow"].map((x) => <option key={x}>{x}</option>)}</select></Field>
            <label className="check"><input type="checkbox" checked={!!v.use_gpu_encoder} onChange={(e) => set("use_gpu_encoder")(e.target.checked)} /> Gunakan encoder GPU (NVENC) bila tersedia — lebih cepat, kualitas per ukuran sedikit di bawah x264 slow</label>
            <Field label="Folder output" hint={`Kosong = ${s.data.exports_dir}`}><input className="mono" value={v.output_dir} onChange={(e) => set("output_dir")(e.target.value)} /></Field>
          </div>
        </Card>
        <Card title="Waktu kejadian">
          <div className="form">
            <label className="check"><input type="checkbox" checked={!!v.metadata_time_is_utc} onChange={(e) => set("metadata_time_is_utc")(e.target.checked)} /> Metadata creation_time video dalam UTC</label>
            <Field label="Zona waktu lokal (UTC+jam)" hint="WIB = 7, WITA = 8, WIT = 9"><input type="number" min="-12" max="14" value={v.local_utc_offset_hours} onChange={num("local_utc_offset_hours")} /></Field>
            <p className="small muted">Prioritas waktu nama file: input operator → metadata video yang valid. Waktu ekspor tidak pernah dipakai.</p>
          </div>
        </Card>
      </div>
      <Card title="Perangkat" actions={<button className="btn btn-sm" onClick={hw.reload}>Deteksi ulang</button>}>
        <dl className="kv kv-2">
          <dt>Mode pemrosesan</dt><dd>{h.mode === "cuda" ? "GPU (CUDA)" : "CPU"}</dd>
          <dt>Nama perangkat</dt><dd>{h.device_name}</dd>
          <dt>Status CUDA</dt><dd>{h.cuda_status}</dd>
          <dt>GPU NVIDIA</dt><dd>{h.gpus?.length ? h.gpus.map((g) => `${g.name} (${g.memory_used_mb}/${g.memory_total_mb} MB, ${g.utilization_pct}%)`).join(", ") : "–"}</dd>
          <dt>OpenCV CUDA</dt><dd>{h.opencv_cuda_devices} perangkat</dd>
          <dt>ONNX Runtime CUDA</dt><dd>{h.onnxruntime_cuda ? "Ya" : "Tidak"}</dd>
          <dt>NVENC</dt><dd>{h.nvenc_available ? "Tersedia" : "Tidak"}</dd>
          <dt>CPU</dt><dd>{h.cpu_name} · {h.cpu_cores} core · {h.usage?.cpu_percent ?? "–"}%</dd>
          <dt>RAM</dt><dd>{h.ram_available_gb} / {h.ram_total_gb} GB tersedia · {h.usage?.ram_percent ?? "–"}% terpakai</dd>
          <dt>Jaringan masuk</dt><dd>{h.usage?.network?.rx_bytes_per_sec == null ? "Mengumpulkan sampel…" : `${(h.usage.network.rx_bytes_per_sec / 1048576).toFixed(2)} MB/detik`} · total {(Number(h.usage?.network?.rx_bytes_total || 0) / 1073741824).toFixed(2)} GB</dd>
          <dt>Jaringan keluar</dt><dd>{h.usage?.network?.tx_bytes_per_sec == null ? "Mengumpulkan sampel…" : `${(h.usage.network.tx_bytes_per_sec / 1048576).toFixed(2)} MB/detik`} · total {(Number(h.usage?.network?.tx_bytes_total || 0) / 1073741824).toFixed(2)} GB</dd>
          <dt>Catatan jaringan</dt><dd>Akumulasi seluruh antarmuka perangkat, bukan kecepatan khusus YouTube atau hasil speed test.</dd>
          <dt>Platform</dt><dd>{h.platform}</dd>
          <dt>FFmpeg / FFprobe</dt><dd>{h.ffmpeg_available ? "✓" : "✗"} / {h.ffprobe_available ? "✓" : "✗"}</dd>
          <dt>Folder data</dt><dd className="mono small">{s.data.data_dir}</dd>
        </dl>
      </Card>
      <Card title="Pembersihan permanen · cache, temporary, ZIP sumber, dan ekspor" actions={<button className="btn btn-sm" onClick={loadCleanupPreview}>Perbarui pratinjau</button>}>
        <Notice tone="warn" title="Hapus permanen, bukan Recycle Bin">Pilih kategori, periksa jumlah dan ukuran file, lalu ketik HAPUS PERMANEN. Database SQLite, video asli, upload, media library, anotasi, model aktif, dan ekspor final non-ZIP dilindungi. Pembersihan temporary/preview ditolak saat proses Trimmer aktif.</Notice>
        <div className="grid-2">
          {Object.entries(cleanupPreview?.categories || {}).map(([key, info]) => {
            const labels = { temporary: "Temporary files", cache: "Cache aplikasi", previews: "Preview/enhanced/proxy", dataset_archives: "ZIP dataset training", export_archives: "ZIP ekspor", logs: "Log aplikasi", training_runtime: "Runtime training YOLOX", source_zip_archives: "ZIP impor cloud/Manajemen Sumber", runtime_temp: "Temporary runtime Python/npm", python_cache: "Python __pycache__/pyc" };
            return <label className="check" key={key} style={{ alignItems: "flex-start" }}>
              <input type="checkbox" checked={cleanupCategories.includes(key)} onChange={(e) => setCleanupCategories((current) => e.target.checked ? [...current, key] : current.filter((x) => x !== key))} />
              <span><b>{labels[key] || key}</b><span className="small muted" style={{ display: "block" }}>{info.count} item · {(info.bytes / 1048576).toFixed(1)} MB</span></span>
            </label>;
          })}
        </div>
        <Field label='Ketik "HAPUS PERMANEN" untuk konfirmasi'><input value={cleanupConfirmation} onChange={(e) => setCleanupConfirmation(e.target.value)} placeholder="HAPUS PERMANEN" /></Field>
        <div className="row wrap"><button className="btn btn-danger" disabled={cleanupBusy || cleanupConfirmation !== "HAPUS PERMANEN" || !cleanupCategories.length} onClick={runCleanup}>{cleanupBusy ? "Menghapus…" : "Hapus permanen kategori terpilih"}</button><span className="small muted">Pastikan ZIP sumber/ekspor yang masih dibutuhkan tidak dipilih. File ZIP cloud lama hanya dihapus jika kategori ZIP sumber dipilih.</span></div>
      </Card>
    </div>
  );
}
