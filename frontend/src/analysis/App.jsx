import { useCallback, useEffect, useMemo, useState } from "react";
import { Activity, AlertTriangle, Clock3, RefreshCw, ScanSearch, Video, CheckCircle2, CircleDashed, Image as ImageIcon } from "lucide-react";
import PlatformShell from "../shared/PlatformShell.jsx";
import "./analysis.css";

const API = "/api/analysis";
const statusLabels = { queued: "Dalam antrean", waiting_duplicate_scan: "Menunggu pemeriksaan duplikasi", waiting_identity_evidence: "Menunggu bukti identitas", skipped_duplicate: "Duplikat konten terkonfirmasi", skipped_irrelevant: "Tidak relevan · keputusan bukti kuat", pending_visual_screening: "Menunggu validasi visual", processing: "Sedang dianalisis", retry_wait: "Menunggu retry otomatis", completed: "Selesai", failed: "Perlu pemeriksaan", file_missing: "File tidak ditemukan", rejected: "Ditolak", rejected_visual: "Ditolak · visual", rejected_metadata: "Ditolak · metadata" };
const fmt = (n) => Number(n || 0).toLocaleString("id-ID");
const safeDisplay = (value, fallback = "—") => {
  if (value == null || value === "") return fallback;
  if (["string", "number", "boolean"].includes(typeof value)) return String(value);
  if (Array.isArray(value)) return value.map((item) => safeDisplay(item, "")).filter(Boolean).join(", ") || fallback;
  if (typeof value === "object") {
    // Detection records are structured evidence, never valid React children.
    const preferred = value.label ?? value.class_name ?? value.class_id ?? value.name ?? value.type ?? value.detail;
    if (preferred != null && preferred !== value) return safeDisplay(preferred, fallback);
    return fallback;
  }
  return fallback;
};

export default function AnalysisApp() {
  const [queue, setQueue] = useState({ items: [], counts: {}, total: 0, worker_running: false, delay_seconds: 144 });
  const [selectedKey, setSelectedKey] = useState(null);
  // Reports are keyed by file identity; switching files cannot overwrite another file's result.
  const [reportsByKey, setReportsByKey] = useState({});
  const [loading, setLoading] = useState(true);
  const [scanning, setScanning] = useState(false);
  const [error, setError] = useState("");
  const [page, setPage] = useState(1);
  const [selectedQueueKeys, setSelectedQueueKeys] = useState(() => new Set());
  const pageSize = 20;

  const refresh = useCallback(async () => {
    try {
      const response = await fetch(`${API}/queue?limit=500`, { cache: "no-store", signal: AbortSignal.timeout(20000) });
      if (!response.ok) throw new Error(`Backend menjawab HTTP ${response.status}`);
      const data = await response.json(); setQueue(data); setError("");
      const selected = data.items?.find((item) => item.key === selectedKey);
      if (!selectedKey && data.items?.length) setSelectedKey(data.items[0].key);
      if (selected?.status === "completed" && !reportsByKey[selected.key]) {
        const r = await fetch(`${API}/reports/${selected.key}`, { cache: "no-store", signal: AbortSignal.timeout(20000) });
        if (r.ok) {
          const payload = await r.json();
          setReportsByKey((previous) => ({ ...previous, [selected.key]: payload }));
        }
      }
    } catch (e) { setError(e.message || "Tidak dapat mengambil status antrean."); }
    finally { setLoading(false); }
  }, [selectedKey, reportsByKey]);

  useEffect(() => {
    let stopped = false;
    let inFlight = false;
    const load = async () => {
      if (stopped || inFlight) return;
      inFlight = true;
      try { await refresh(); } finally { inFlight = false; }
    };
    const onRestore = () => { if (!document.hidden) void load(); };
    void load();
    const timer = window.setInterval(() => { void load(); }, 30000);
    document.addEventListener('visibilitychange', onRestore);
    window.addEventListener('focus', onRestore);
    window.addEventListener('pageshow', onRestore);
    window.addEventListener('online', onRestore);
    return () => {
      stopped = true;
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onRestore);
      window.removeEventListener('focus', onRestore);
      window.removeEventListener('pageshow', onRestore);
      window.removeEventListener('online', onRestore);
    };
  }, [refresh]);

  const selectItem = async (item) => {
    setSelectedKey(item.key);
    if (item.status !== "completed" || reportsByKey[item.key]) return;
    try {
      const r = await fetch(`${API}/reports/${item.key}`, { cache: "no-store", signal: AbortSignal.timeout(20000) });
      if (!r.ok) throw new Error(r.status === 404 ? "Laporan belum tersedia untuk video ini." : `Gagal memuat laporan (${r.status}).`);
      const payload = await r.json();
      setReportsByKey((previous) => ({ ...previous, [item.key]: payload }));
      setError("");
    } catch (e) { setError(e.message || "Laporan tidak dapat dimuat."); }
  };

  const scan = async () => {
    setScanning(true);
    try {
      if (!queue.worker_running) {
        const started = await fetch(`${API}/worker/start`, { method: "POST" });
        if (!started.ok) throw new Error((await started.json()).detail || "Worker AI Analysis tidak dapat dijalankan.");
      }
      const r = await fetch(`${API}/scan`, { method: "POST" });
      if (!r.ok) throw new Error((await r.json()).detail || "Pemindaian pustaka gagal.");
      await refresh();
    } catch (e) { setError(e.message || "Pemindaian pustaka gagal."); }
    finally { setScanning(false); }
  };

  const selected = queue.items?.find((item) => item.key === selectedKey) || null;
  const report = selectedKey ? reportsByKey[selectedKey] || null : null;
  const classes = useMemo(() => {
    const counts = new Map();
    for (const row of Array.isArray(report?.classes) ? report.classes : []) {
      const label = safeDisplay(row?.label ?? row?.class_name ?? row?.class_id ?? row, "Objek");
      const count = Number(row?.count ?? row?.observations ?? 1);
      counts.set(label, (counts.get(label) || 0) + (Number.isFinite(count) ? count : 1));
    }
    return [...counts.entries()].map(([label, count]) => ({ label, count })).sort((a, b) => b.count - a.count);
  }, [report]);
  const patterns = useMemo(() => (Array.isArray(report?.patterns) ? report.patterns : []).map((row, index) => ({
    type: safeDisplay(row?.type, `pattern-${index}`), label: safeDisplay(row?.label ?? row?.class_name ?? row?.class_id, "Pola visual"),
    detail: safeDisplay(row?.detail ?? row?.description, "Bukti visual tersimpan."),
  })), [report]);
  const snapshots = useMemo(() => (Array.isArray(report?.snapshots) ? report.snapshots : []).map((row, index) => ({
    filename: safeDisplay(row?.filename, `frame-${index}`), url: typeof row?.url === "string" ? row.url : "",
    time: Number.isFinite(Number(row?.time)) ? Number(row.time) : 0,
    detections: Array.isArray(row?.detections) ? row.detections.length : Number(row?.detections || 0),
  })).filter((row) => row.url), [report]);
  const timeline = useMemo(() => (Array.isArray(report?.timeline) ? report.timeline : []).map((row, index) => ({
    time: Number.isFinite(Number(row?.time)) ? Number(row.time) : index,
    detections: Number.isFinite(Number(row?.detections)) ? Number(row.detections) : 0,
  })), [report]);
  const trackedObjects = useMemo(() => {
    const found = new Map();
    for (const frame of Array.isArray(report?.timeline) ? report.timeline : []) {
      const time = Number(frame?.time || 0);
      for (const object of Array.isArray(frame?.objects) ? frame.objects : []) {
        if (!object?.object_id) continue;
        const prior = found.get(object.object_id);
        found.set(object.object_id, { ...object, first_seen: prior?.first_seen ?? time, last_seen: time, observations: (prior?.observations || 0) + 1 });
      }
    }
    return [...found.values()].sort((a, b) => b.observations - a.observations).slice(0, 40);
  }, [report]);
  const totalPages = Math.max(1, Math.ceil((queue.items?.length || 0) / pageSize));
  const visibleItems = (queue.items || []).slice((page - 1) * pageSize, page * pageSize);
  useEffect(() => { if (page > totalPages) setPage(totalPages); }, [page, totalPages]);
  const stats = [
    { label: "Total video", value: fmt(queue.total), icon: Video },
    { label: "Selesai dianalisis", value: fmt(queue.counts?.completed), icon: CheckCircle2 },
    { label: "Antrean / pemeriksaan", value: fmt((queue.counts?.queued || 0) + (queue.counts?.retry_wait || 0) + (queue.counts?.waiting_duplicate_scan || 0) + (queue.counts?.waiting_identity_evidence || 0)), icon: Clock3 },
    { label: "Sedang diproses", value: fmt(queue.counts?.processing), icon: Activity },
  ];

  return <PlatformShell activePlatform="analysis" title="AI Analysis" contentMode="full" actions={<button className="dvp-module-header-action" onClick={scan} disabled={scanning}><RefreshCw size={15} className={scanning ? "spin" : ""}/>{scanning ? "Memindai…" : "Perbarui pustaka"}</button>}>
    <div className="analysis-page">
      <section className="analysis-intro"><div><div className="analysis-eyebrow">AUTOMATED VISUAL INTELLIGENCE</div><h2>Analisis video otomatis</h2><p>Setiap video dari sumber YouTube/WhatsApp diperiksa secara terpisah. Judul, metadata independen, LLM lokal, atau bukti visual positif dapat menjadi jalur penerimaan; kandidat yang belum cukup bukti tetap menunggu dan tidak otomatis dihapus. Deteksi per frame menjadi observasi visual, sedangkan jumlah kendaraan unik hanya berasal dari Multi-Object Tracking yang memiliki kontinuitas ID.</p></div><div className={`worker-pill ${queue.worker_running ? "is-live" : ""}`}><span/>{queue.worker_running ? "Worker aktif" : "Worker belum aktif"}</div></section>
      {error && <div className="analysis-alert"><AlertTriangle size={16}/><span>{error}</span></div>}
      <section className="analysis-stats">{stats.map((s) => <article className="analysis-stat" key={s.label}><span><s.icon size={17}/></span><div><small>{s.label}</small><b>{s.value}</b></div></article>)}</section>
      <section className="analysis-config-note"><div className="analysis-note-icon"><ScanSearch size={18}/></div><div><b>Antrean berjalan otomatis</b><p>Worker hanya memproses file dengan provenance sumber YouTube/WhatsApp dan metadata pantauan yang valid. Pemeriksaan duplikasi harus selesai lebih dulu. Jeda target antarvideo {Math.round((queue.delay_seconds || 120) / 60)} menit (sasaran internal 20–25 video analisis/jam untuk antrean terjadwal; ini berbeda dari metrik simpul transportasi unik/jam; durasi inferensi dan kemampuan CPU/GPU tetap menentukan kapasitas aktual). Kegagalan sementara, bukti identitas yang belum cukup, serta model yang belum siap masuk retry bertahap.</p></div></section>
      <div className="analysis-layout">
        <section className="analysis-panel analysis-queue-panel"><header><div><h3>Antrean & histori video</h3><p>Pustaka gabungan · {queue.total || 0} video unik</p></div><button className="analysis-quiet-button" onClick={refresh}><RefreshCw size={14}/>Muat ulang</button></header>
          {!loading && visibleItems.length > 0 && <div className="analysis-selection-toolbar"><label><input type="checkbox" checked={visibleItems.every((item) => selectedQueueKeys.has(item.key))} onChange={(event) => { const checked = event.target.checked; setSelectedQueueKeys((previous) => { const next = new Set(previous); visibleItems.forEach((item) => checked ? next.add(item.key) : next.delete(item.key)); return next; }); }}/> Pilih semua di halaman ini</label><span>{selectedQueueKeys.size} dipilih</span><button type="button" onClick={() => setSelectedQueueKeys(new Set())}>Kosongkan</button></div>}
          {loading ? <div className="analysis-empty">Memuat antrean…</div> : queue.items?.length ? <div className="analysis-queue-list">{visibleItems.map((item) => <div className="analysis-queue-row" key={item.key}><input type="checkbox" aria-label={`Pilih ${safeDisplay(item.filename, "video")}`} checked={selectedQueueKeys.has(item.key)} onChange={(event) => { const checked = event.target.checked; setSelectedQueueKeys((previous) => { const next = new Set(previous); checked ? next.add(item.key) : next.delete(item.key); return next; }); }}/><button type="button" className={`analysis-queue-item ${selectedKey === item.key ? "selected" : ""}`} onClick={() => selectItem(item)}><span className={`analysis-status-icon status-${item.status}`}>{item.status === "completed" ? <CheckCircle2 size={16}/> : item.status === "processing" ? <Activity size={16}/> : item.status === "failed" ? <AlertTriangle size={16}/> : <CircleDashed size={16}/>}</span><span className="analysis-item-copy"><b>{safeDisplay(item.filename, "Video tanpa nama")}</b><small>{(item.sources || []).map((s) => s.type === "media_library" ? "Downloader" : "Trimmer").filter((v,i,a)=>a.indexOf(v)===i).join(" · ") || "Pustaka video"}</small><em>{statusLabels[item.status] || safeDisplay(item.status)}{item.last_error ? ` · ${safeDisplay(item.last_error)}` : ""}</em></span><span className="analysis-item-count">{item.vehicle_count_unique != null ? `${fmt(item.vehicle_count_unique)} kendaraan unik` : item.total_detections != null ? `${fmt(item.total_detections)} observasi` : item.attempt_count ? `Percobaan ${item.attempt_count}` : "—"}</span></button></div>)}</div> : <div className="analysis-empty"><Video size={28}/><b>Belum ada video di pustaka</b><p>Tambahkan atau unduh video. Sistem akan menemukannya secara otomatis.</p></div>}
          {!loading && (queue.items?.length || 0) > pageSize && <div className="analysis-pagination"><span>Menampilkan {(page - 1) * pageSize + 1}–{Math.min(page * pageSize, queue.items.length)} dari {queue.items.length} video</span><div><button type="button" onClick={() => setPage((value) => Math.max(1, value - 1))} disabled={page <= 1}>Sebelumnya</button><label className="analysis-page-jump">Halaman <input aria-label="Lompat ke halaman antrean" type="number" min="1" max={totalPages} value={page} onChange={(event) => { const value = Number(event.target.value); if (Number.isFinite(value)) setPage(Math.max(1, Math.min(totalPages, value || 1))); }} /> / {totalPages}</label><button type="button" onClick={() => setPage((value) => Math.min(totalPages, value + 1))} disabled={page >= totalPages}>Berikutnya</button></div></div>}
        </section>
        <section className="analysis-panel analysis-result-panel"><header><div><h3>Hasil pengenalan AI</h3><p>{safeDisplay(report?.filename ?? selected?.filename, "Pilih video untuk melihat hasil")}</p></div>{report && <span className="analysis-detector-tag">{safeDisplay(report.detector, "Detektor")}{report.detector_available === false ? " · fallback" : ""}</span>}</header>
          {!selected ? <div className="analysis-empty"><ScanSearch size={28}/><b>Pilih video pada antrean</b><p>Preview dan pola objek akan muncul setelah analisis selesai.</p></div> : selected.status !== "completed" ? <div className="analysis-pending"><div className="analysis-pending-icon"><Activity size={25}/></div><b>{statusLabels[selected.status] || selected.status}</b><p>{selected.status === "retry_wait" ? "Sistem akan mencoba kembali otomatis saat jeda retry berakhir." : selected.status === "processing" ? "Frame sedang diperiksa dan hasilnya akan muncul di panel ini." : "Video menunggu giliran pemrosesan otomatis."}</p>{selected.last_error && <small>{selected.last_error}</small>}</div> : !report ? <div className="analysis-empty">Memuat laporan…</div> : <>
            {report.detector_available === false && <div className="analysis-alert"><AlertTriangle size={16}/><span>{safeDisplay(report.analysis_mode_note, "Detektor objek belum tersedia. Analisis frame/temporal tetap berjalan, tetapi hitungan kendaraan dan klaim objek ditahan.")}</span></div>}
            {report.detector_available !== false && (report.detector_domain_validation?.status === "generic_coco_not_drone_validated" || /coco/i.test(`${report.detector || ""} ${report.detector_dataset || ""} ${report.analysis_mode_note || ""}`)) && <div className="analysis-alert analysis-domain-warning"><AlertTriangle size={16}/><span><b>Catatan akurasi citra drone:</b> {safeDisplay(report.detector_domain_validation?.note, "Detektor menggunakan baseline COCO umum, bukan model yang divalidasi khusus untuk sudut pandang drone. Filter kelas mengeluarkan objek non-jalan, tetapi tidak dapat memperbaiki objek jalan yang salah diprediksi sebagai kapal, pesawat, atau kereta. Gunakan hasil sebagai estimasi sampai model drone-domain diuji dengan video berlabel.")}</span></div>}
            <div className="analysis-result-kpis"><div><small>Kendaraan unik (track)</small><b>{report.tracking_analysis?.vehicle_count_unique == null ? "—" : fmt(report.tracking_analysis.vehicle_count_unique)}</b></div><div><small>Seluruh objek unik</small><b>{report.unique_objects == null ? "—" : fmt(report.unique_objects)}</b></div><div><small>Observasi deteksi</small><b>{fmt(report.total_detections)}</b></div><div><small>Frame sampel</small><b>{fmt(report.sampled_frames)}</b></div><div><small>Rata-rata confidence</small><b>{report.mean_confidence == null ? "—" : `${(report.mean_confidence * 100).toFixed(1)}%`}</b></div><div><small>Durasi video</small><b>{Math.floor((report.duration_seconds || 0)/60)}:{String(Math.floor((report.duration_seconds || 0)%60)).padStart(2,"0")}</b></div></div>
            <div className="analysis-subsection analysis-tracking-subsection"><h4><Activity size={16}/>Tracking kendaraan · pencegahan hitung ganda</h4>
              <div className="analysis-tracking-grid">
                <article><small>Kendaraan unik (estimasi track)</small><b>{report.tracking_analysis?.vehicle_count_unique == null ? "Tidak dipastikan" : fmt(report.tracking_analysis.vehicle_count_unique)}</b><p>{safeDisplay(report.tracking_analysis?.counting_reliability_note, "Track minimal dua sampel; ID harus berkesinambungan pada keseluruhan sampel.")}</p></article>
                <article><small>Track objek stabil / kandidat</small><b>{report.stable_object_tracks == null ? "—" : fmt(report.stable_object_tracks)} / {report.candidate_object_tracks == null ? "—" : fmt(report.candidate_object_tracks)}</b><p>{fmt(report.tracking_analysis?.short_lived_track_count_excluded || 0)} track pendek dikecualikan. Bila ID terputus, kandidat tidak dipromosikan menjadi total unik.</p></article>
                <article><small>Peristiwa crossing</small><b>{report.tracking_analysis?.flow_measurement?.available ? fmt(report.tracking_analysis.flow_measurement.crossings || 0) : "Belum terkalibrasi"}</b><p>{safeDisplay(report.tracking_analysis?.flow_measurement?.note, "Counting line harus dikalibrasi sebelum volume arus dihitung.")}</p></article>
                <article><small>Kompensasi gerak kamera</small><b>{report.tracking_analysis?.camera_motion_compensation?.status === "active" ? "Aktif · best effort" : "Parsial / tidak tersedia"}</b><p>{report.tracking_analysis?.camera_motion_compensation ? `${fmt(report.tracking_analysis.camera_motion_compensation.successful_transforms || 0)} transformasi berhasil dari ${fmt((report.tracking_analysis.camera_motion_compensation.successful_transforms || 0) + (report.tracking_analysis.camera_motion_compensation.failed_transforms || 0))} percobaan.` : safeDisplay(report.tracking_analysis?.reason, "Tracking tidak berjalan.")}</p></article>
              </div>
              <p className="analysis-sampling-note">{safeDisplay(report.tracking_analysis?.note ?? report.tracking_analysis?.reason, "Tracking ID lintas frame diproses sebagai tahap berbeda dari ringkasan deteksi frame.")} Model tracker: {safeDisplay(report.tracking_analysis?.tracker, "—")}.</p>
            </div>
            <div className="analysis-subsection"><h4><ImageIcon size={16}/>Preview hasil deteksi</h4><div className="analysis-previews">{snapshots.map((shot) => <figure key={shot.filename}><img src={shot.url} alt={`Deteksi AI pada ${shot.time} detik`} loading="lazy"/><figcaption>{shot.time.toFixed(1)} dtk · {shot.detections} objek</figcaption></figure>)}{!snapshots.length && <p className="analysis-no-detection">Tidak ada bounding box pada frame sampel. Ini merupakan hasil inferensi kosong, bukan berarti video tidak memiliki objek.</p>}</div></div>
            <div className="analysis-subsection"><h4>Identitas objek unik per kelas</h4><p className="analysis-sampling-note">ID dibuat per video dari asosiasi bounding box antarframe. ID bersifat lokal untuk satu sesi video; oklusi, perpindahan kamera, dan jarak sampling dapat memecah satu objek menjadi lebih dari satu ID.</p><div className="analysis-class-list">{Object.entries(report.unique_objects_by_class || {}).sort((a,b)=>b[1]-a[1]).slice(0,12).map(([label,count])=><div key={label}><span>{safeDisplay(label)}</span><b>{fmt(count)} unik</b></div>)}</div></div>
            <div className="analysis-subsection"><h4>Daftar ID objek yang dilacak</h4><div className="table-wrap"><table><thead><tr><th>ID objek</th><th>Kelas</th><th>Confidence</th><th>Observasi</th><th>Waktu terlihat</th></tr></thead><tbody>{trackedObjects.map((object) => <tr key={object.object_id}><td className="mono">{object.object_id}</td><td>{safeDisplay(object.label)}</td><td>{object.confidence == null ? "—" : `${(Number(object.confidence) * 100).toFixed(1)}%`}</td><td>{fmt(object.observations)}</td><td>{Number(object.first_seen).toFixed(1)}–{Number(object.last_seen).toFixed(1)} dtk</td></tr>)}</tbody></table>{!trackedObjects.length && <p className="analysis-no-detection">Belum ada ID stabil yang dapat ditampilkan. Objek yang hanya muncul pada satu frame tetap tercatat sebagai kandidat track.</p>}</div></div>
            <div className="analysis-subsection"><h4>Pola kendaraan terdeteksi</h4><div className="analysis-patterns">{patterns.map((p) => <article key={p.type}><b>{safeDisplay(p.label)}</b><p>{safeDisplay(p.detail)}</p></article>)}</div></div>
            <div className="analysis-subsection"><h4>Penilaian aktivitas lalu lintas visual</h4><div className="analysis-assessment-grid">
              <article><small>Aktivitas kendaraan</small><b>{safeDisplay(report.traffic_visual_assessment?.label, "Belum cukup bukti")}</b><p>{safeDisplay(report.traffic_visual_assessment?.detail, "Tidak ada penilaian visual.")}</p></article>
              <article><small>Indeks kepadatan visual</small><b>{report.traffic_congestion_index_visual == null ? "—" : `${report.traffic_congestion_index_visual}/100`}</b><p>Indikator dari rasio frame kendaraan dan rata-rata kendaraan per frame; bukan pengukuran resmi.</p></article>
              <article><small>Kandidat antrean / sebaran kendaraan</small><b>{report.queue_visual_assessment?.max_queue_extent_px != null ? `${report.queue_visual_assessment.max_queue_extent_px} px (kandidat)` : report.queue_visual_assessment?.frames_with_multiple_vehicles ? `${fmt(report.queue_visual_assessment.frames_with_multiple_vehicles)} frame multi-kendaraan` : "Belum cukup bukti"}</b><p>{safeDisplay(report.queue_visual_assessment?.note, "Panjang antrean dalam meter memerlukan kalibrasi kamera.")}</p></article>
              <article><small>Kondisi pencahayaan / visibilitas</small><b>{safeDisplay(report.weather_visual_assessment?.visibility, "Belum dinilai")}</b><p>{safeDisplay(report.weather_visual_assessment?.note, "Cue visual tidak memastikan hujan, kabut, atau cuaca aktual.")}</p></article>
            </div><p className="analysis-sampling-note">Sampling: {fmt(report.sampled_frames)} frame dari seluruh durasi · interval rata-rata {Number(report.sample_interval_seconds || 0).toFixed(1)} detik · {report.sampling_strategy === "duration_aware_evenly_spaced_full_timeline" ? "tersebar dari awal hingga akhir video" : "strategi sampling tercatat"}.</p></div>
            <div className="analysis-subsection"><h4>Pengguna jalan yang terdeteksi</h4><p className="analysis-sampling-note">Analisis utama hanya memasukkan orang, sepeda, mobil, sepeda motor, bus, truk, van, dan kendaraan roda tiga. Kapal, kereta, pesawat, laptop, payung, serta objek COCO non-jalan tidak masuk overlay, distribusi kelas, tracking, atau kepadatan lalu lintas.</p>{classes.length ? <div className="analysis-class-list">{classes.slice(0,12).map((c) => <div key={c.label}><span>{safeDisplay(c.label)}</span><b>{fmt(c.count)}</b><i><span style={{width:`${Math.max(2, c.count / Math.max(1, classes[0].count) * 100)}%`}}/></i></div>)}</div> : <p className="analysis-no-detection">Belum ada pengguna jalan yang memenuhi ambang deteksi pada frame sampel.</p>}{report.detection_filter && <p className="analysis-sampling-note">Filter {safeDisplay(report.detection_filter.policy_version)}: {fmt(report.detection_filter.accepted_road_user_observations || report.total_detections)} observasi pengguna jalan diterima dari {fmt(report.detection_filter.raw_detector_observations || 0)} keluaran detector; {fmt(report.detection_filter.excluded_non_road_observations || 0)} observasi non-jalan dikeluarkan.</p>}</div>
            <div className="analysis-subsection"><h4>Timeline per frame sampel</h4><div className="analysis-timeline">{timeline.map((t, i) => <div key={`${t.time}-${i}`} title={`${t.time}s · ${t.detections} detections`}><span style={{height:`${Math.max(4,Math.min(100,t.detections*9))}%`}}/></div>)}</div><div className="analysis-timeline-labels"><span>Awal video</span><span>Akhir video</span></div></div>
            <p className="analysis-quality-note">{safeDisplay(report.quality_note, "Kualitas analisis tercatat.")}</p>
          </>}
        </section>
      </div>
    </div>
  </PlatformShell>;
}
