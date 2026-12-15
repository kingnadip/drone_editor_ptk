import { useEffect, useRef, useState } from "react";
import { Activity, AlertTriangle, ArrowDownToLine, BadgeCheck, CarFront, Check, Clock3, Copy, Crosshair, FileText, Gauge, MapPinned, RefreshCw, Save, ScanSearch, TrafficCone, MousePointerClick, RotateCcw, ImagePlus } from "lucide-react";
import { api } from "../services/api.js";
import { Card, Empty, ErrorBox, Loading, Notice, ProgressBar, Stat, Tag, useToast } from "../components/ui.jsx";

const EXAMPLE_CALIBRATION = {
  node_key: "rest_area_km_57_cam_01",
  name: "Rest Area KM 57 - Kamera 01",
  image_points: [[0.18,0.28],[0.82,0.28],[0.91,0.82],[0.09,0.82]],
  world_points_m: [[0,0],[45,0],[45,180],[0,180]],
  centerline_image_points: [[0.50,0.28],[0.51,0.82]],
  lane_centerlines_image_points: [[[0.40,0.28],[0.41,0.82]],[[0.60,0.28],[0.61,0.82]]],
  road_polygon_image: [[0.18,0.28],[0.82,0.28],[0.91,0.82],[0.09,0.82]],
  counting_line_station_m: 90,
  direction_positive_label: "Menuju ekor centerline",
  direction_negative_label: "Menuju kepala centerline",
  queue_head_visible_confirmed: false,
  queue_tail_visible_confirmed: false,
  min_queue_vehicles: 3,
  slow_speed_threshold_kmh: 5,
  max_vehicle_gap_m: 28,
  lane_buffer_m: 12
};

const detectionCountValue = (value) => {
  if (Array.isArray(value)) return value.length;
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (value && typeof value === "object") {
    if (Array.isArray(value.items)) return value.items.length;
    if (Number.isFinite(Number(value.count))) return Number(value.count);
    // A single detection object (class_id/label/confidence/box) is one detection,
    // never a React child.
    if ("class_id" in value || "label" in value || "box" in value) return 1;
    return 0;
  }
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : 0;
};

const WEATHER_OPTIONS = ["Cerah", "Berawan", "Mendung", "Hujan", "Berkabut", "Tidak Teridentifikasi"];
function weatherLabel(value) {
  const labels = { sunny: "Cerah", cloudy: "Berawan", overcast: "Mendung", rain: "Hujan", fog: "Berkabut", unknown: "Tidak Teridentifikasi" };
  return labels[String(value || "unknown").toLowerCase()] || "Tidak Teridentifikasi";
}

function formatDuration(value) {
  const seconds = Math.max(0, Number(value || 0));
  return `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2,"0")}`;
}

function Metric({ label, value, hint }) {
  return <div className="stat"><div className="stat-value">{value ?? "—"}</div><div className="stat-label">{label}</div>{hint && <div className="stat-hint">{hint}</div>}</div>;
}

function CalibrationFrame({ src, points, onAddPoint, onClear, loadingKey }) {
  const labels = ["Kepala kiri", "Kepala kanan", "Ekor kanan", "Ekor kiri", "Titik validasi independen"];
  const [imageError, setImageError] = useState(false);
  const [keyboardCursor, setKeyboardCursor] = useState([0.5, 0.5]);
  const footprintPoints = points.slice(0, 4);
  const handleCanvasKeyDown = (event) => {
    const step = event.shiftKey ? 0.05 : 0.01;
    const [x, y] = keyboardCursor;
    const next = {
      ArrowLeft: [Math.max(0, x - step), y],
      ArrowRight: [Math.min(1, x + step), y],
      ArrowUp: [x, Math.max(0, y - step)],
      ArrowDown: [x, Math.min(1, y + step)],
    }[event.key];
    if (next) {
      event.preventDefault();
      setKeyboardCursor(next);
      return;
    }
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      if (points.length >= 4) return;
      const rect = event.currentTarget.getBoundingClientRect();
      onAddPoint?.({
        currentTarget: event.currentTarget,
        clientX: rect.left + keyboardCursor[0] * rect.width,
        clientY: rect.top + keyboardCursor[1] * rect.height,
      });
    }
  };
  const draftComplete = footprintPoints.length === 4;
  useEffect(() => setImageError(false), [src, loadingKey]);
  return <div className="form">
    <div className="row wrap"><b>Penandaan bidang jalan dan titik validasi</b><Tag tone={draftComplete ? "warn" : "warn"}>{footprintPoints.length}/4 sudut draft · {Math.max(0, points.length - 4)} titik validasi</Tag></div>
    {src ? <div style={{ position: "relative", width: "100%", lineHeight: 0, background: "#0f172a", borderRadius: 12, overflow: "hidden" }}>
      <img key={loadingKey} src={src} alt="Frame video untuk kalibrasi kamera" style={{ width: "100%", height: "auto", display: "block" }} onError={() => setImageError(true)} />
      {imageError && <div style={{position:"absolute",inset:0,display:"grid",placeItems:"center",padding:18,background:"rgba(15,23,42,.88)",color:"white",textAlign:"center",lineHeight:1.5}}>Frame tidak dapat dimuat. Pastikan video sudah berada di pustaka Trimmer dan OpenCV dapat membacanya, lalu coba ambil ulang frame.</div>}
      <svg viewBox="0 0 1000 1000" preserveAspectRatio="none" onClick={onAddPoint} onKeyDown={handleCanvasKeyDown} role="application" tabIndex={0} aria-label="Kanvas kalibrasi. Gunakan tombol panah untuk memindahkan kursor, lalu Enter atau Spasi untuk menambahkan titik. Tekan Shift bersama tombol panah untuk langkah lebih besar." aria-describedby="calibration-keyboard-help" className="calibration-point-canvas" style={{ position: "absolute", inset: 0, width: "100%", height: "100%", cursor: points.length < 4 ? "crosshair" : "default" }}>
        {footprintPoints.length >= 2 && <polyline points={footprintPoints.map(p => `${p[0]*1000},${p[1]*1000}`).join(" ")} fill="none" stroke="#22d3ee" strokeWidth="5" strokeDasharray={draftComplete ? "0" : "12 8"} />}
        {draftComplete && <polygon points={footprintPoints.map(p => `${p[0]*1000},${p[1]*1000}`).join(" ")} fill="rgba(34,211,238,.12)" stroke="#22d3ee" strokeWidth="5" />}
        {points.map((p,i)=><g key={i}><circle cx={p[0]*1000} cy={p[1]*1000} r="16" fill={i < 4 ? "#f59e0b" : "#a78bfa"} stroke="#fff" strokeWidth="5"/><text x={p[0]*1000+20} y={p[1]*1000-18} fill="#fff" fontSize="30" fontWeight="700" stroke="#0f172a" strokeWidth="3" paintOrder="stroke">{i+1}</text></g>)}
        <g className="calibration-keyboard-cursor" aria-hidden="true" pointerEvents="none">
          <circle cx={keyboardCursor[0]*1000} cy={keyboardCursor[1]*1000} r="24" fill="none" stroke="#fff" strokeWidth="5" strokeDasharray="8 6"/>
          <circle cx={keyboardCursor[0]*1000} cy={keyboardCursor[1]*1000} r="5" fill="#fff"/>
        </g>
      </svg>
    </div> : <div className="notice notice-warn">Pilih video dari katalog Downloader atau Trimmer, lalu ambil frame untuk mulai menandai titik kalibrasi.</div>}
    <div className="row wrap"><span id="calibration-keyboard-help" className="small muted"><MousePointerClick size={13} style={{display:"inline",verticalAlign:"-2px"}}/> Klik untuk menandai. Akses keyboard: Tab ke kanvas, panah untuk menggeser kursor, Enter/Spasi untuk menambahkan titik, Shift + panah untuk langkah 5%.</span><button type="button" className="btn btn-sm" onClick={onClear} disabled={!points.length}><RotateCcw size={13}/> Hapus titik</button></div>
    {points.length > 0 && <div className="small muted">{points.map((p,i)=>`${i+1}. ${labels[i] || `Titik validasi ${i-3}`} (${(p[0]*100).toFixed(1)}%, ${(p[1]*100).toFixed(1)}%)`).join(" · ")}</div>}
  </div>;
}

export default function Intelligence({ query = {} }) {
  const toast = useToast();
  const [title, setTitle] = useState("REST AREA KM 57 | 08:45 WIB | SELASA, 24 NOVEMBER 2026 | PADAT");
  const [description, setDescription] = useState("");
  const [channelTitle, setChannelTitle] = useState("");
  const [nodeKeywords, setNodeKeywords] = useState("Rest Area KM 57, Gerbang Tol Cikampek Utama, Pelabuhan Merak");
  const [timezone, setTimezone] = useState("");
  const [metadata, setMetadata] = useState(null);
  const [metadataBusy, setMetadataBusy] = useState(false);
  const [calibrationText, setCalibrationText] = useState(JSON.stringify(EXAMPLE_CALIBRATION, null, 2));
  const [calibrationAdvanced, setCalibrationAdvanced] = useState(false);
  const [calibrationName, setCalibrationName] = useState("Kamera pantauan");
  const [calibrationFrameTime, setCalibrationFrameTime] = useState("0");
  const [calibrationFrameKey, setCalibrationFrameKey] = useState(0);
  const [calibrationImagePoints, setCalibrationImagePoints] = useState([]);
  const [calibrationRoadWidth, setCalibrationRoadWidth] = useState("45");
  const [calibrationRoadLength, setCalibrationRoadLength] = useState("180");
  const [calibrationCountingLine, setCalibrationCountingLine] = useState("90");
  const [calibrationHeadVisible, setCalibrationHeadVisible] = useState(false);
  const [calibrationTailVisible, setCalibrationTailVisible] = useState(false);
  const [calibrations, setCalibrations] = useState([]);
  const [calBusy, setCalBusy] = useState(false);
  const [videoId, setVideoId] = useState(query?.videoId || query?.video_id || "");
  const [videoCatalog, setVideoCatalog] = useState("source_videos");
  const [sourceVideos, setSourceVideos] = useState([]);
  const [videoListBusy, setVideoListBusy] = useState(false);
  const [nodeKey, setNodeKey] = useState("rest_area_km_57_cam_01");
  const [sceneKey, setSceneKey] = useState("scene_001");
  const [roadReferences, setRoadReferences] = useState([]);
  const [roadReferenceBusy, setRoadReferenceBusy] = useState(false);
  const [roadReferenceText, setRoadReferenceText] = useState(JSON.stringify({
    node_key: "rest_area_km_57_cam_01", scene_key: "scene_001", name: "Referensi visual jalan - scene 001",
    frame_size: { width: 1920, height: 1080 },
    road_polygon_image: [[0.10,0.28],[0.90,0.28],[0.99,0.95],[0.01,0.95]],
    detection_zone_polygon: [[0.12,0.35],[0.88,0.35],[0.96,0.92],[0.04,0.92]],
    lane_corridors: [], virtual_counting_line: null, stop_line: null, queue_corridors: [],
    settings: { min_queue_vehicles: 3, stopped_confirm_seconds: 3, slow_motion_px_per_second: 4 }
  }, null, 2));
  const [sampleFps, setSampleFps] = useState("0.5");
  const [detectorRuntime, setDetectorRuntime] = useState(null);
  const [detectorPrepareBusy, setDetectorPrepareBusy] = useState(false);
  const [maxSeconds, setMaxSeconds] = useState("0");
  const [reportReloadBusy, setReportReloadBusy] = useState(false);
  const [job, setJob] = useState(null);
  const [timelineLimit, setTimelineLimit] = useState(50);
  const [analysisBusy, setAnalysisBusy] = useState(false);
  const [history, setHistory] = useState([]);
  const [autoTransport, setAutoTransport] = useState({ items: [], published_count: 0, worker_running: false });
  const [autoTransportError, setAutoTransportError] = useState("");
  useEffect(() => {
    let stopped = false, busy = false, lastRefreshAt = 0;
    const refresh = async (force = false) => {
      if (stopped || busy || (!force && Date.now() - lastRefreshAt < 30000)) return;
      busy = true; lastRefreshAt = Date.now();
      try { const result = await api.autonomousTransport(); if (!stopped) { setAutoTransport(result); setAutoTransportError(""); } }
      catch (err) { if (!stopped) setAutoTransportError(err.message || "Status publikasi belum tersedia"); }
      finally { busy = false; }
    };
    let lastForegroundAt = 0;
    const onRestore = () => { if (!document.hidden && Date.now() - lastForegroundAt >= 1500) { lastForegroundAt = Date.now(); void refresh(true); } };
    void refresh(true); const timer = setInterval(() => { void refresh(false); }, 30000);
    document.addEventListener("visibilitychange", onRestore);
    window.addEventListener("focus", onRestore);
    window.addEventListener("pageshow", onRestore);
    window.addEventListener("online", onRestore);
    return () => {
      stopped = true; clearInterval(timer);
      document.removeEventListener("visibilitychange", onRestore);
      window.removeEventListener("focus", onRestore);
      window.removeEventListener("pageshow", onRestore);
      window.removeEventListener("online", onRestore);
    };
  }, []);
  const openAutoReport = async (id) => {
    try { const report = await api.trafficAnalysisReport(id); setJob({ job_id: id, status: "completed", progress: 1, stage: "Publikasi otomatis", report }); }
    catch (err) { toast(err.message || "Laporan belum dapat dibuka", "err"); }
  };
  const [feedbackCondition, setFeedbackCondition] = useState("Tidak Teridentifikasi");
  const [feedbackWeather, setFeedbackWeather] = useState("Tidak Teridentifikasi");
  const [feedbackQueue, setFeedbackQueue] = useState("");
  const [feedbackNote, setFeedbackNote] = useState("");
  const [feedbackBusy, setFeedbackBusy] = useState(false);
  const [visualQueue, setVisualQueue] = useState({ items: [], counts: {}, worker_running: false, delay_seconds: 0, discovery_interval_seconds: 15, worker_count: 0, configured_worker_count: 1 });
  const [visualReports, setVisualReports] = useState({});
  const [visualSelected, setVisualSelected] = useState("");
  const [visualQueueError, setVisualQueueError] = useState("");
  const [visualReportErrors, setVisualReportErrors] = useState({});
  const [visualReportLoading, setVisualReportLoading] = useState({});
  const [duplicateQueue, setDuplicateQueue] = useState({ items: [], counts: {}, worker_running: false, delay_seconds: 5, discovery_interval_seconds: 45, max_attempts: 4 });
  const [recognitionQueue, setRecognitionQueue] = useState({ items: [], counts: {}, worker_running: false, delay_seconds: 2, discovery_interval_seconds: 30, max_attempts: 4 });
  const [duplicateReports, setDuplicateReports] = useState([]);
  const [preanalysisReviews, setPreanalysisReviews] = useState({ items: [], counts: {} });
  const [strategyDuplicateReviews, setStrategyDuplicateReviews] = useState({ items: [], counts: {} });
  const [duplicateReviewBusy, setDuplicateReviewBusy] = useState(null);
  const [duplicateBusy, setDuplicateBusy] = useState(false);
  const pollRef = useRef(null);
  const visualQueueLoadRef = useRef(false);
  const visualReportLoadRef = useRef(new Set());
  const trafficReportLoadRef = useRef(new Set());

  const loadCalibrations = async () => {
    try { const data = await api.trafficCalibrations(); setCalibrations(data.items || []); }
    catch (error) { toast(error.message || "Kalibrasi tidak dapat dimuat.", "err"); }
  };
  const loadRoadReferences = async (key = nodeKey) => {
    try { const data = await api.roadReferences(key || ""); setRoadReferences(data.items || []); }
    catch (error) { toast(error.message || "Referensi jalan/lajur tidak dapat dimuat.", "err"); }
  };
  const openRoadReference = async (key = nodeKey, scene = sceneKey) => {
    if (!key.trim() || !scene.trim()) return;
    try {
      const data = await api.getRoadReference(key.trim(), scene.trim());
      setRoadReferenceText(JSON.stringify(data, null, 2));
      toast("Referensi visual scene dimuat.", "ok");
    } catch (error) {
      toast(error.status === 404 ? "Belum ada referensi untuk simpul/scene ini." : (error.message || "Referensi tidak dapat dimuat."), error.status === 404 ? "warn" : "err");
    }
  };
  const saveRoadReference = async () => {
    setRoadReferenceBusy(true);
    try {
      const parsed = JSON.parse(roadReferenceText);
      const saved = await api.saveRoadReference({ ...parsed, node_key: nodeKey.trim(), scene_key: sceneKey.trim() });
      setRoadReferenceText(JSON.stringify(saved, null, 2));
      await loadRoadReferences(nodeKey);
      toast(`Road ROI dan referensi lajur ${saved.node_key}/${saved.scene_key} tersimpan.`, "ok");
    } catch (error) {
      toast(error instanceof SyntaxError ? "JSON referensi jalan tidak valid." : (error.message || "Referensi jalan gagal disimpan."), "err");
    } finally { setRoadReferenceBusy(false); }
  };
  const loadHistory = async () => {
    try { const data = await api.trafficReports(nodeKey || ""); setHistory(data.items || []); }
    catch { setHistory([]); }
  };
  const loadVisualQueue = async (discover = false) => {
    if (visualQueueLoadRef.current) return;
    visualQueueLoadRef.current = true;
    try {
      if (discover) await api.scanAIAnalysisLibrary();
      const data = await api.aiAnalysisQueue(60);
      setVisualQueue(data);
      setVisualQueueError("");
      const items = Array.isArray(data.items) ? data.items : [];
      setVisualSelected(previous => previous && items.some(item => item.key === previous)
        ? previous
        : (items.find(item => item.status === "completed") || items[0])?.key || "");
    } catch (error) {
      const message = error.message || "Worker/API AI Analysis belum dapat dijangkau.";
      setVisualQueueError(message);
      if (discover) toast(message, "err");
    } finally {
      visualQueueLoadRef.current = false;
    }
  };
  const loadDuplicateState = async () => {
    try {
      const [queueData, reportData, eventReviewData, strategyReviewData] = await Promise.all([
        api.duplicateQueue(25), api.duplicateReports(15), api.preanalysisDuplicateReviews(100), api.strategyDuplicateReviews(100),
      ]);
      setDuplicateQueue(queueData || { items: [], counts: {} });
      setDuplicateReports(reportData.items || []);
      setPreanalysisReviews(eventReviewData || { items: [], counts: {} });
      setStrategyDuplicateReviews(strategyReviewData || { items: [], counts: {} });
    } catch { /* queue status may be temporarily unavailable while backend is starting */ }
  };
  const decideEventDuplicate = async (reviewId, decision) => {
    if (!reviewId || duplicateReviewBusy) return;
    const note = decision === "approve"
      ? "Operator memeriksa identitas dan menyatakan kejadian berbeda/layak diproses."
      : "Operator mengonfirmasi rekaman sebagai duplikat.";
    setDuplicateReviewBusy(reviewId);
    try {
      const result = await api.decidePreanalysisDuplicate(reviewId, decision, note);
      toast(decision === "approve"
        ? `Video #${result.candidate_video_id} dilepas ke antrean analisis.`
        : `Video #${result.candidate_video_id} ditandai duplikat; file tetap disimpan.`, "ok");
      await loadDuplicateState();
    } catch (error) {
      toast(error.message || "Keputusan review duplikat gagal disimpan.", "err");
    } finally { setDuplicateReviewBusy(null); }
  };
  const decideStrategyEventDuplicate = async (reviewId, decision) => {
    if (!reviewId || duplicateReviewBusy) return;
    const note = decision === "approve"
      ? "Operator memeriksa data Strategi dan menyatakan rekaman layak diunduh/diproses."
      : "Operator mengonfirmasi rekaman Strategi sebagai duplikat.";
    setDuplicateReviewBusy(`strategy-${reviewId}`);
    try {
      const result = await api.decideStrategyDuplicate(reviewId, decision, note);
      toast(decision === "approve"
        ? `Video ${result.candidate_video_id} dilepas ke antrean sumber/unduhan.`
        : `Video ${result.candidate_video_id} ditandai duplikat; data sumber tetap tersimpan.`, "ok");
      await loadDuplicateState();
    } catch (error) {
      toast(error.message || "Keputusan review duplikat sumber DB gagal disimpan.", "err");
    } finally { setDuplicateReviewBusy(null); }
  };

  const fingerprintEventPair = async (review) => {
    setDuplicateReviewBusy(review.id);
    try {
      await api.scanVisualDuplicates({ video_ids: [Number(review.candidate_video_id), Number(review.existing_video_id)] });
      toast(`Fingerprint metadata/visual dijadwalkan untuk video #${review.candidate_video_id} dan #${review.existing_video_id}.`, "ok");
      await loadDuplicateState();
    } catch (error) { toast(error.message || "Fingerprint tidak dapat dijadwalkan.", "err"); }
    finally { setDuplicateReviewBusy(null); }
  };
  const loadRecognitionQueue = async () => {
    try { setRecognitionQueue(await api.monitoringMetadataQueue(40)); }
    catch { /* queue status may be temporarily unavailable while backend is starting */ }
  };
  const refreshRecognitionRows = async () => {
    try { const data = await api.intelligenceVideos(40); setSourceVideos(data.items || []); }
    catch { /* keep the last successful library snapshot */ }
  };
  const loadSourceVideos = async () => {
    setVideoListBusy(true);
    try {
      const data = await api.intelligenceVideos(40);
      setSourceVideos(data.items || []);
    } catch (error) { toast(error.message || "Pustaka video Downloader/Trimmer tidak dapat dimuat.", "err"); }
    finally { setVideoListBusy(false); }
  };
  useEffect(() => {
    let cancelled = false;
    let timer = null;
    const refreshDetector = async () => {
      try {
        const payload = await api.transportAIRuntime();
        if (cancelled) return;
        // Reading the status endpoint must remain read-only. Model installation
        // is owned by backend startup and is never restarted just because an
        // operator opened this page or a status poll ran.
        setDetectorRuntime(payload.detector || null);
      } catch (error) {
        if (!cancelled) setDetectorRuntime(current => current || { state: "unavailable", ready: false, error: error.message || "Status model tidak tersedia." });
      }
    };
    const initialDelay = window.setTimeout(refreshDetector, 400);
    const onVisibility = () => { void refreshDetector(); };
    timer = window.setInterval(() => { void refreshDetector(); }, 60000);
    document.addEventListener('visibilitychange', onVisibility);window.addEventListener('focus',onVisibility);window.addEventListener('pageshow',onVisibility);window.addEventListener('online',onVisibility);
    return () => { cancelled = true; if (timer) clearInterval(timer); clearTimeout(initialDelay); document.removeEventListener('visibilitychange', onVisibility);window.removeEventListener('focus',onVisibility);window.removeEventListener('pageshow',onVisibility);window.removeEventListener('online',onVisibility); };
  }, []);

  useEffect(() => {
    // Render the workspace from lightweight read-only endpoints first. Full library
    // reconciliation is owned by background workers and is only requested manually.
    const calibrationDelay = window.setTimeout(loadCalibrations, 1200);
    loadSourceVideos();
    loadRecognitionQueue();
    loadVisualQueue(false);
    const visualTimer = setInterval(() => { loadVisualQueue(false); }, 15000);
    const recognitionTimer = setInterval(() => { loadRecognitionQueue(); }, 15000);
    // Secondary duplicate reports are intentionally deferred so the main
    // workspace can render and become interactive before optional history data.
    const duplicateDelay = window.setTimeout(() => { void loadDuplicateState(); }, 2500);
    const duplicateTimer = setInterval(() => { void loadDuplicateState(); }, 180000);
    const recognitionRowsTimer = setInterval(() => { void refreshRecognitionRows(); }, 30000);
    const onVisibility = () => {
      void loadVisualQueue(false);
      void loadRecognitionQueue();
      void loadDuplicateState();
      void refreshRecognitionRows();
    };
    document.addEventListener('visibilitychange', onVisibility);window.addEventListener('focus',onVisibility);window.addEventListener('pageshow',onVisibility);window.addEventListener('online',onVisibility);
    return () => { document.removeEventListener('visibilitychange', onVisibility);window.removeEventListener('focus',onVisibility);window.removeEventListener('pageshow',onVisibility);window.removeEventListener('online',onVisibility); clearInterval(visualTimer); clearInterval(duplicateTimer); clearInterval(recognitionTimer); clearInterval(recognitionRowsTimer); clearTimeout(duplicateDelay); clearTimeout(calibrationDelay); clearInterval(pollRef.current); };
  }, []);

  const loadVisualReport = async (key) => {
    if (!key || visualReportLoadRef.current.has(key) || visualReports[key]) return;
    visualReportLoadRef.current.add(key);
    setVisualReportLoading(previous => ({ ...previous, [key]: true }));
    setVisualReportErrors(previous => ({ ...previous, [key]: "" }));
    try {
      const report = await api.aiAnalysisReport(key);
      setVisualReports(previous => ({ ...previous, [key]: report }));
    } catch (error) {
      setVisualReportErrors(previous => ({ ...previous, [key]: error.message || "Laporan AI belum dapat dimuat." }));
    } finally {
      visualReportLoadRef.current.delete(key);
      setVisualReportLoading(previous => ({ ...previous, [key]: false }));
    }
  };

  useEffect(() => {
    const selected = visualQueue.items?.find(item => item.key === visualSelected);
    if (!selected || selected.status !== "completed" || visualReports[visualSelected]
        || visualReportLoadRef.current.has(visualSelected) || visualReportErrors[visualSelected]) return;
    void loadVisualReport(visualSelected);
  }, [visualSelected, visualQueue.items, visualReports, visualReportErrors]);
  useEffect(() => {
    const optionalHistoryDelay = window.setTimeout(() => { loadHistory(); loadRoadReferences(nodeKey); }, 1500);
    return () => clearTimeout(optionalHistoryDelay);
  }, [nodeKey]);
  useEffect(() => {
    const requested = query?.videoId || query?.video_id;
    if (requested) setVideoId(String(requested));
  }, [query?.videoId, query?.video_id]);
  useEffect(() => {
    if (videoId && sourceVideos.some(item => String(item.id) === String(videoId) && (item.catalog_type || "source_videos") === videoCatalog)) {
      const chosen = sourceVideos.find(item => String(item.id) === String(videoId) && (item.catalog_type || "source_videos") === videoCatalog);
      if (chosen?.location_name && (!nodeKey || nodeKey === "rest_area_km_57_cam_01")) {
        const slug = String(chosen.location_name).toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_|_$/g, "").slice(0, 55);
        if (slug) setNodeKey(`${slug}_cam_01`);
      }
    }
  }, [videoId, videoCatalog, sourceVideos]);

  const normalize = async () => {
    setMetadataBusy(true);
    try {
      const result = await api.normalizeMonitoringMetadata({
        title, description, channel_title: channelTitle,
        node_keywords: nodeKeywords.split(/[,;\n]/).map(x => x.trim()).filter(Boolean),
        source_timezone: timezone || null
      });
      setMetadata(result);
    } catch (error) { toast(error.message || "Normalisasi metadata gagal.", "err"); }
    finally { setMetadataBusy(false); }
  };

  const copyText = async (value) => {
    try { await navigator.clipboard.writeText(value); toast("Teks disalin.", "ok"); }
    catch { toast("Clipboard tidak dapat diakses browser.", "warn"); }
  };

  const buildCalibrationPayload = () => {
    const width = Number(calibrationRoadWidth);
    const length = Number(calibrationRoadLength);
    if (!nodeKey.trim()) throw new Error("Kode simpul/kamera wajib diisi.");
    if (calibrationImagePoints.length !== 4) throw new Error("Tandai tepat empat sudut bidang jalan pada frame.");
    if (!(width > 0 && length > 0)) throw new Error("Lebar dan panjang bidang referensi harus lebih besar dari nol.");
    const [headLeft, headRight, tailRight, tailLeft] = calibrationImagePoints;
    const headMid = [(headLeft[0] + headRight[0]) / 2, (headLeft[1] + headRight[1]) / 2];
    const tailMid = [(tailLeft[0] + tailRight[0]) / 2, (tailLeft[1] + tailRight[1]) / 2];
    const counting = calibrationCountingLine.trim() ? Number(calibrationCountingLine) : null;
    if (counting != null && (!Number.isFinite(counting) || counting < 0 || counting > length)) {
      throw new Error("Posisi garis hitung harus berada antara 0 dan panjang bidang jalan.");
    }
    return {
      node_key: nodeKey.trim(), name: calibrationName.trim() || nodeKey.trim(),
      image_points: calibrationImagePoints,
      world_points_m: [[0,0],[width,0],[width,length],[0,length]],
      centerline_image_points: [headMid, tailMid],
      lane_centerlines_image_points: [], road_polygon_image: calibrationImagePoints,
      counting_line_station_m: counting,
      queue_head_visible_confirmed: calibrationHeadVisible,
      queue_tail_visible_confirmed: calibrationTailVisible,
      min_queue_vehicles: 3, slow_speed_threshold_kmh: 5, max_vehicle_gap_m: 28, lane_buffer_m: 12,
    };
  };

  const saveCalibration = async () => {
    setCalBusy(true);
    try {
      const body = calibrationAdvanced ? JSON.parse(calibrationText) : buildCalibrationPayload();
      const saved = await api.saveTrafficCalibration(body);
      const hasIndependentPairs = Array.isArray(body.image_points) && body.image_points.length >= 5 &&
        Array.isArray(body.world_points_m) && body.world_points_m.length === body.image_points.length;
      toast(hasIndependentPairs
        ? `Kalibrasi ${saved.node_key} tersimpan. Metrik fisik baru aktif setelah validasi scene lolos.`
        : `Draft kalibrasi ${saved.node_key} tersimpan. Empat titik belum mengaktifkan meter/km/jam; tambahkan titik ukur independen melalui JSON lanjutan.`,
      hasIndependentPairs ? "ok" : "warn");
      setNodeKey(saved.node_key);
      await loadCalibrations();
    } catch (error) {
      toast(error instanceof SyntaxError ? "JSON kalibrasi tidak valid." : (error.message || "Kalibrasi gagal disimpan."), "err");
    } finally { setCalBusy(false); }
  };

  const loadCalibration = async (key) => {
    if (!key) return;
    try {
      const data = await api.getTrafficCalibration(key);
      setCalibrationText(JSON.stringify(data, null, 2));
      setCalibrationAdvanced(true);
      setCalibrationImagePoints(data.image_points || []);
      setCalibrationName(data.name || key);
      setNodeKey(key);
      const pts = data.world_points_m || [];
      const dist = (a,b) => Math.hypot(Number(a?.[0]||0)-Number(b?.[0]||0), Number(a?.[1]||0)-Number(b?.[1]||0));
      if (pts.length >= 4) { setCalibrationRoadWidth(String(dist(pts[0],pts[1]).toFixed(2))); setCalibrationRoadLength(String(dist(pts[1],pts[2]).toFixed(2))); }
      setCalibrationCountingLine(data.counting_line_station_m == null ? "" : String(data.counting_line_station_m));
      setCalibrationHeadVisible(!!data.queue_head_visible_confirmed);
      setCalibrationTailVisible(!!data.queue_tail_visible_confirmed);
      toast("Konfigurasi kalibrasi dimuat.", "ok");
    } catch (error) { toast(error.message || "Kalibrasi tidak ditemukan.", "err"); }
  };

  const submitFeedback = async () => {
    if (!job?.job_id) return;
    setFeedbackBusy(true);
    try {
      await api.saveTrafficFeedback(job.job_id, {
        job_id: job.job_id, verified_traffic_condition: feedbackCondition,
        verified_weather_condition: feedbackWeather,
        corrected_queue_length_m: feedbackQueue.trim() ? Number(feedbackQueue) : null,
        note: feedbackNote, operator_label: "Operator",
      });
      toast("Koreksi operator tersimpan untuk evaluasi berikutnya.", "ok");
    } catch (error) { toast(error.message || "Koreksi gagal disimpan.", "err"); }
    finally { setFeedbackBusy(false); }
  };

  const refreshDuplicateLibrary = async () => {
    setDuplicateBusy(true);
    try {
      const data = await api.enqueueDuplicateLibrary({ library_limit: 500 });
      setDuplicateQueue(data);
      await loadDuplicateState();
      toast(`Antrean diperbarui: ${data.summary?.queued ?? 0} video baru masuk antrean.`, "ok");
    } catch (error) { toast(error.message || "Antrean fingerprint gagal diperbarui.", "err"); }
    finally { setDuplicateBusy(false); }
  };
  const useSourceRecognition = (item) => {
    setTitle(item.source_title_raw || item.original_youtube_title || "");
    setChannelTitle(item.source_channel_title || "");
    setDescription(item.source_description || "");
    setTimezone(["WIB", "WITA", "WIT"].includes(item.source_timezone || item.event_timezone) ? (item.source_timezone || item.event_timezone) : "");
    setMetadata(item.monitoring_recognition || null);
    toast(`Metadata video #${item.id} dimuat ke workspace pengenalan.`, "ok");
  };

  const startAnalysis = async () => {
    setAnalysisBusy(true); setJob(null);
    try {
      const result = await api.startTrafficAnalysis({
        video_id: Number(videoId), video_catalog: videoCatalog, node_key: nodeKey, scene_key: sceneKey,
        sample_fps: Number(sampleFps), max_seconds: Number(maxSeconds)
      });
      setJob(result);
      toast("Analisis lalu lintas masuk antrean.", "ok");
    } catch (error) { toast(error.message || "Analisis tidak dapat dimulai.", "err"); }
    finally { setAnalysisBusy(false); }
  };

  const reloadTrafficReport = async () => {
    if (!job?.job_id || reportReloadBusy) return;
    setReportReloadBusy(true);
    setJob(current => ({ ...current, report_loading: true, report_error: null }));
    try {
      const report = await api.trafficAnalysisReport(job.job_id);
      setJob(current => current?.job_id === job.job_id
        ? { ...current, status: "completed", progress: 1, report, report_loading: false, report_error: null }
        : current);
    } catch (error) {
      setJob(current => current?.job_id === job.job_id
        ? { ...current, report_loading: false, report_error: error.message || "Laporan selesai tetapi gagal dibuka." }
        : current);
    } finally { setReportReloadBusy(false); }
  };

  useEffect(() => {
    if (!job?.job_id || !["queued", "running"].includes(job.status)) return undefined;
    let cancelled = false;
    let inFlight = false;
    let failures = 0;
    const poll = async () => {
      if (inFlight) return;
      inFlight = true;
      try {
        const next = await api.trafficAnalysisJobStatus(job.job_id);
        failures = 0;
        if (cancelled) return;
        if (next.status === "completed") {
          if (!trafficReportLoadRef.current.has(job.job_id)) {
            trafficReportLoadRef.current.add(job.job_id);
            try {
              const report = await api.trafficAnalysisReport(job.job_id);
              if (!cancelled) setJob({ ...next, report, report_loading: false });
            } catch (error) {
              if (!cancelled) setJob({ ...next, report_loading: false, report_error: error.message || "Laporan selesai tetapi gagal dibuka." });
            } finally { trafficReportLoadRef.current.delete(job.job_id); }
          }
        } else {
          setJob(next);
        }
      } catch (error) {
        failures += 1;
        if (!cancelled && failures >= 3) {
          setJob(current => ({ ...current, poll_warning: error.message || "Koneksi sementara terputus; status akan dicoba kembali." }));
        }
      } finally { inFlight = false; }
    };
    void poll();
    const onVisibility = () => { void poll(); };
    pollRef.current = setInterval(() => { void poll(); }, 3000);
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('focus', onVisibility);
    window.addEventListener('pageshow', onVisibility);
    window.addEventListener('online', onVisibility);
    return () => {
      cancelled = true;
      clearInterval(pollRef.current);
      document.removeEventListener('visibilitychange', onVisibility);
      window.removeEventListener('focus', onVisibility);
      window.removeEventListener('pageshow', onVisibility);
      window.removeEventListener('online', onVisibility);
    };
  }, [job?.job_id, job?.status]);

  useEffect(() => {
    if (job?.status === "completed") loadHistory();
  }, [job?.status, nodeKey]);

  const retryTransportDetector = async () => {
    if (detectorPrepareBusy) return;
    setDetectorPrepareBusy(true);
    try {
      const result = await api.prepareTransportAIRuntime();
      setDetectorRuntime(current => ({ ...(current || {}), ...result }));
      toast(result?.ready ? "Model Transport AI siap digunakan." : "Bootstrap model dimulai; status akan diperbarui otomatis.", result?.ready ? "ok" : "info");
    } catch (error) { toast(error.message || "Persiapan model gagal dimulai.", "err"); }
    finally { setDetectorPrepareBusy(false); }
  };

  const report = job?.report;
  const queue = report?.queue_measurement;
  useEffect(() => { setTimelineLimit(50); }, [job?.job_id, report?.timeline?.length]);
  const allSnapshots = report?.snapshots || [];
  const outputTitle = metadata?.canonical_title || "";
  const selectedSourceVideo = sourceVideos.find(item => String(item.id) === String(videoId) && (item.catalog_type || "source_videos") === videoCatalog);
  const recognitionTone = metadata?.recognition_status === "identified" ? "ok" : metadata?.recognition_status === "needs_review" ? "warn" : "muted";

  return (
    <div className="page page-wide">
      <div className="page-head">
        <div>
          <h1><TrafficCone size={22}/> Transport Monitoring Intelligence</h1>
          <div className="muted">Normalisasi metadata pantauan, deduplikasi kejadian, kalibrasi kamera, dan pengukuran antrean kendaraan lokal.</div>
        </div>
        <Tag tone="ok">Local · No API key · No login AI</Tag>
      </div>

      <Card title="Kesiapan AI Transport Intelligence" actions={<Tag tone={detectorRuntime?.ready ? "ok" : detectorRuntime?.state === "failed" ? "err" : "warn"}>{detectorRuntime?.ready ? "Model siap" : detectorRuntime?.state || "Memeriksa model"}</Tag>}>
        <div className="form">
          <div className="row wrap"><b>{detectorRuntime?.model_name || "RT-DETRv4-S COCO utama · YOLOX-S fallback"}</b><span className="small muted">{detectorRuntime?.active_license || "Apache-2.0"} · lokal · ONNX Runtime CPU</span></div>
          <ProgressBar value={detectorRuntime?.ready ? 1 : Math.max(0, Math.min(1, Number(detectorRuntime?.progress_percent || 0) / 100))} />
          <div className="small muted">{detectorRuntime?.ready ? `Model tervalidasi dan siap (${detectorRuntime.runtime || "runtime lokal"}).` : detectorRuntime?.error || "Model neural sedang disiapkan. Analisis tetap dapat berjalan dalam mode OpenCV motion/quality-only."}</div>
          {!detectorRuntime?.ready && <div className="small muted"><b>Mode fallback aktif:</b> analisis frame, gerak kamera, kontinuitas temporal, dan kualitas visual tersedia. Deteksi kendaraan, jumlah kendaraan, arus, serta antrean berbasis objek akan ditahan sampai model tervalidasi.</div>}
          {detectorRuntime?.downloaded_bytes > 0 && <div className="small muted">Unduhan: {(detectorRuntime.downloaded_bytes / 1048576).toFixed(2)} MB{detectorRuntime.total_bytes ? ` / ${(detectorRuntime.total_bytes / 1048576).toFixed(2)} MB` : ""}</div>}
          {!detectorRuntime?.ready && <><p className="small muted">Backend menyiapkan model di latar belakang. Membuka halaman ini tidak akan memulai ulang unduhan atau bootstrap model. Analisis OpenCV fallback tetap tersedia untuk frame, gerak kamera, kontinuitas waktu, dan kualitas visual.</p>{detectorRuntime?.state === "failed" && <button className="btn btn-sm" onClick={retryTransportDetector} disabled={detectorPrepareBusy}><RefreshCw size={13}/>{detectorPrepareBusy ? "Menyiapkan model…" : "Coba siapkan model lagi"}</button>}</>}

        </div>
      </Card>

      <Card title="Autonomous Transport · Monitoring & Ekspor" actions={<Tag tone={autoTransport.worker_running ? "ok" : "warn"}>{autoTransport.worker_running ? "Worker aktif" : "Worker tidak aktif"}</Tag>}>
        <p className="muted small">Video yang lolos identifikasi dan selesai dianalisis diterbitkan otomatis sebagai JSON, CSV dan XLSX. Operator tidak perlu memilih video atau menyetujui laporan. Tanpa bukti kalibrasi, hasil visual tetap diekspor; meter, km/jam dan arus lajur tidak diisi.</p>
        <div className="stats"><Metric label="Publikasi selesai" value={autoTransport.published_count || 0}/><Metric label="Retry ekspor" value={autoTransport.retry_count || 0}/></div>
        {autoTransportError && <Notice tone="warn">{autoTransportError}</Notice>}{autoTransport.retries?.slice(0,3).map(row=><Notice key={row.key} tone="warn">{row.video}: {row.error} · retry otomatis</Notice>)}
        {autoTransport.items?.length ? <div className="table-wrap"><table><thead><tr><th>Video / simpul</th><th>Bukti</th><th>Hasil lokal</th></tr></thead><tbody>{autoTransport.items.map(row=><tr key={row.job_id}><td>{row.video}<div className="small muted">{row.node_key || "Simpul belum diketahui"}</div></td><td><Tag tone={row.detector_available ? "info" : "warn"}>{row.detector_available ? "Estimasi visual" : "Fallback · tanpa hitungan"}</Tag><div className="small">{row.queue_extent_px!=null?`Kandidat antrean: ${row.queue_extent_px} px`:"Rentang antrean belum tersedia"}</div><div className="small">Track unik: {row.vehicle_count_unique??"Tidak dipastikan"}</div></td><td><div className="row wrap"><button className="btn btn-sm" onClick={()=>openAutoReport(row.job_id)}>Periksa</button>{["json","csv","xlsx"].map(kind=><a key={kind} className="btn btn-sm" href={api.autonomousTransportExportUrl(row.job_id,kind)}>{kind.toUpperCase()}</a>)}</div></td></tr>)}</tbody></table></div> : <Empty>Publikasi otomatis menunggu bukti AI dari pustaka.</Empty>}
      </Card>

      <Notice tone="info" title="Mode analisis dan batas pengukuran">
        Pengenalan judul memakai metadata dan aturan. Jika RT-DETRv4-S utama atau YOLOX-S fallback tersedia dan lolos self-test, deteksi objek kendaraan dijalankan. Jika model belum tersedia, OpenCV tetap menganalisis frame, gerak kamera, kontinuitas temporal, dan kualitas visual; sistem tidak mengarang bounding box atau hitungan kendaraan. Angka meter dan km/jam hanya diterbitkan jika homography scene, centerline, dan stabilitas kamera memenuhi validasi.
      </Notice>

      <Card title="1. Intelligent Monitoring Recognition" actions={<Tag tone="info">Metadata otomatis per video</Tag>}>
        <Notice tone="info" title="Pengenalan berjalan otomatis">
          Metadata judul, channel, tanggal, waktu, zona waktu, dan simpul ditentukan dari metadata sumber yang tersedia. AI visual menganalisis isi frame pada antrean di bagian berikutnya. Jika sumber tidak menyediakan metadata, sistem menandai komponen sebagai belum diketahui dan tidak mengarangnya.
        </Notice>
        <details className="monitoring-manual-tools"><summary>Alat normalisasi manual (opsional, untuk koreksi/pengujian)</summary>
        <div className="grid-2">
          <div className="form">
            <label className="field"><span className="field-label">Judul asli YouTube</span><textarea rows={3} value={title} onChange={e => setTitle(e.target.value)} placeholder="Nama simpul | Jam | Hari, tanggal bulan tahun | Kondisi" /></label>
            <div className="grid-2">
              <label className="field"><span className="field-label">Nama channel</span><input value={channelTitle} onChange={e => setChannelTitle(e.target.value)} placeholder="Nama channel" /></label>
              <label className="field"><span className="field-label">Zona waktu default sumber</span><select value={timezone} onChange={e => setTimezone(e.target.value)}><option value="">Tidak diketahui (tidak diasumsikan)</option><option value="WIB">WIB</option><option value="WITA">WITA</option><option value="WIT">WIT</option></select></label>
            </div>
            <label className="field"><span className="field-label">Kata kunci / master simpul (pisahkan koma)</span><input value={nodeKeywords} onChange={e => setNodeKeywords(e.target.value)} /></label>
            <label className="field"><span className="field-label">Deskripsi YouTube (opsional)</span><textarea rows={2} value={description} onChange={e => setDescription(e.target.value)} placeholder="Informasi kejadian yang ditulis pada deskripsi" /></label>
            <div className="row wrap"><button className="btn btn-primary" onClick={normalize} disabled={metadataBusy || !title.trim()}><ScanSearch size={15}/>{metadataBusy ? "Memeriksa…" : "Kenali & standarkan judul"}</button><button className="btn" onClick={() => { setMetadata(null); }}><RefreshCw size={14}/> Reset hasil</button></div>
            <div className="form" style={{ marginTop: 16 }}>
              <div className="row wrap" style={{ justifyContent: "space-between" }}><b>Pengenalan otomatis per video</b><div className="row wrap"><span className="small muted">Retry otomatis aktif</span><button className="btn btn-sm" onClick={loadSourceVideos} disabled={videoListBusy}><RefreshCw size={13}/>{videoListBusy ? "Memuat…" : "Muat ulang pustaka"}</button></div></div>
              <p className="small muted">Setiap video masuk antrean metadata-only otomatis. Antrean metadata berjalan independen dengan jeda {recognitionQueue.delay_seconds ?? 0} detik, penemuan pustaka tiap {recognitionQueue.discovery_interval_seconds ?? 30} detik, dan {(recognitionQueue.max_attempts ?? 0) === 0 ? "retry otomatis tanpa batas untuk gangguan sementara" : `maksimum ${recognitionQueue.max_attempts} percobaan`}. Hasil disimpan per video dan diperbarui saat metadata sumber berubah.</p>
              <div className="stats"><Metric label="Menunggu" value={recognitionQueue.counts?.queued || 0}/><Metric label="Diproses" value={recognitionQueue.counts?.processing || 0}/><Metric label="Retry terjadwal" value={recognitionQueue.counts?.retry_wait || 0}/><Metric label="Selesai" value={recognitionQueue.counts?.completed || 0}/><Metric label="Gagal" value={recognitionQueue.counts?.failed || 0}/></div>
              {sourceVideos.length ? <div className="table-wrap"><table><thead><tr><th>Video sumber</th><th>Judul standar</th><th>Status antrean</th><th>Aksi</th></tr></thead><tbody>{sourceVideos.slice(0, 20).map(item => {
                const recognition = item.monitoring_recognition || {};
                const queueItem = item.monitoring_recognition_queue || {};
                const identified = item.recognition_status === "identified" || recognition.recognition_status === "identified";
                const queueStatus = queueItem.status;
                const statusLabel = queueStatus === "queued" ? "Dalam antrean" : queueStatus === "processing" ? "Memproses" : queueStatus === "retry_wait" ? "Retry terjadwal" : queueStatus === "failed" ? "Gagal" : identified ? "Teridentifikasi" : "Perlu review";
                const statusTone = queueStatus === "failed" ? "err" : ["queued", "processing", "retry_wait"].includes(queueStatus) ? "info" : identified ? "ok" : "warn";
                return <tr key={item.id}><td><b>#{item.id}</b> · {item.filename}<div className="small muted">{item.source_channel_title || "Channel tidak tersedia"}</div></td><td className="wrap-any">{item.canonical_title || "Belum cukup metadata"}</td><td><Tag tone={statusTone}>{statusLabel}</Tag>{queueItem.last_error && <div className="small muted">{queueItem.last_error}</div>}</td><td><button className="btn btn-sm" onClick={() => useSourceRecognition(item)}>Gunakan</button></td></tr>;
              })}</tbody></table></div> : <Empty>Belum ada video di pustaka Trimmer. Impor video dari Downloader atau manajemen sumber.</Empty>}
            </div>
          </div>
          <div>
            {metadata ? <div className="form">
              <div className="row wrap"><Tag tone={recognitionTone}>{metadata.recognition_status === "identified" ? "Teridentifikasi" : metadata.recognition_status === "needs_review" ? "Perlu pemeriksaan" : "Tidak teridentifikasi"}</Tag><Tag tone="muted">Format {metadata.title_format_version}</Tag></div>
              <div className="notice notice-info"><strong>Judul kanonis</strong><div className="mono wrap-any">{outputTitle}</div><div className="row"><button className="btn btn-sm" onClick={() => copyText(outputTitle)}><Copy size={13}/> Salin judul</button><button className="btn btn-sm" onClick={() => copyText(JSON.stringify(metadata, null, 2))}><FileText size={13}/> Salin metadata JSON</button></div></div>
              <div className="stats"><Metric label="Kelengkapan metadata" value={`${metadata.completeness_score}%`} /><Metric label="Kecocokan konteks" value={`${metadata.metadata_match_score}%`} /><Metric label="Separator" value={metadata.separator_detected} /><Metric label="Komponen" value={`${metadata.parts_detected}/4`} /></div>
              <div className="small muted">Skor merupakan kelengkapan/kecocokan metadata, bukan probabilitas bahwa video benar-benar berisi pantauan.</div>
              <div className="kv"><dt>Nama simpul</dt><dd>{metadata.node_name || "Belum diketahui"}</dd><dt>Waktu kejadian</dt><dd>{metadata.event_time ? `${metadata.event_time} ${metadata.timezone || "(zona waktu belum ada)"}` : "Belum diketahui"}</dd><dt>Tanggal kejadian</dt><dd>{metadata.event_date || "Belum diketahui"}</dd><dt>Hari</dt><dd>{metadata.weekday || "Belum diketahui"}</dd><dt>Kondisi lalin</dt><dd>{metadata.traffic_condition || "Belum diketahui"}</dd><dt>Event key</dt><dd className="mono">{metadata.event_key || "Belum cukup metadata"}</dd></div>
              {metadata.warnings?.length > 0 && <Notice tone="warn" title="Catatan validasi"><ul>{metadata.warnings.map((x,i)=><li key={i}>{x}</li>)}</ul></Notice>}
            </div> : <Empty>Masukkan judul YouTube untuk memeriksa pola empat bagian dan membuat judul standar.</Empty>}
          </div>
        </div>
        </details>
      </Card>

      <Card title="2. AI Visual Monitoring Otomatis" actions={<Tag tone={visualQueue.worker_running ? "ok" : "warn"}>{visualQueue.worker_running ? "Worker aktif" : "Worker tidak aktif"}</Tag>}>
        <Notice tone="info" title="AI menentukan hasil visual secara otomatis">
          Semua video di pustaka bersama dianalisis tanpa Video ID, pilihan simpul, sampling FPS, atau tombol mulai manual. AI menampilkan kelas objek, sebaran posisi, kemunculan temporal, objek yang muncul bersamaan, dan bukti frame beranotasi. Status kepadatan merupakan estimasi visual; meter dan km/jam tetap memerlukan kalibrasi lapangan yang tervalidasi.
        </Notice>
        <div className="stats">
          <Metric label="Menunggu" value={visualQueue.counts?.queued || 0}/>
          <Metric label="Diproses" value={visualQueue.counts?.processing || 0}/>
          <Metric label="Retry otomatis" value={visualQueue.counts?.retry_wait || 0}/>
          <Metric label="Selesai" value={visualQueue.counts?.completed || 0}/>
          <Metric label="Gagal permanen" value={visualQueue.counts?.failed || 0}/>
        </div>
        <div className="row wrap"><b>Antrean AI lintas sumber</b><span className="small muted">{(visualQueue.delay_seconds ?? 0) <= 0 ? "Tanpa jeda buatan antarvideo" : `Jeda ${visualQueue.delay_seconds} detik`} · pemindaian pustaka {visualQueue.discovery_interval_seconds ?? 15} detik · {visualQueue.worker_count ?? 0} worker aktif · {visualQueue.active_jobs ?? 0} pekerjaan berjalan</span><button className="btn btn-sm" onClick={() => loadVisualQueue(true)}><RefreshCw size={13}/> Sinkronkan pustaka</button></div>
        {visualQueueError && <div className="notice notice-warn" role="status">{visualQueueError} Data terakhir yang berhasil dimuat tetap dipertahankan; coba sinkronkan kembali setelah backend aktif.</div>}
        {visualQueue.items?.length ? <div className="grid-2" style={{marginTop:12}}>
          <div className="table-wrap"><table><thead><tr><th>Video</th><th>Status</th><th>Hasil</th></tr></thead><tbody>{visualQueue.items.slice(0,80).map(item => <tr key={item.key} tabIndex={0} aria-label={`Pilih hasil AI ${item.filename}`} aria-selected={visualSelected===item.key}
              onClick={() => setVisualSelected(item.key)}
              onKeyDown={(event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); setVisualSelected(item.key); } }}
              style={{cursor:"pointer",background:visualSelected===item.key?"var(--surface-2, rgba(100,116,139,.12))":undefined}}><td><b>{item.filename}</b><div className="small muted">{(item.sources||[]).map(x=>x.type==="media_library"?"Downloader":"Trimmer").filter((x,i,a)=>a.indexOf(x)===i).join(" · ")}{item.reused_from_trimmer ? " · bukti Trimmer digunakan ulang" : ""}</div></td><td><Tag tone={item.status==="completed"?"ok":item.status==="failed"?"err":item.status==="processing"?"info":"warn"}>{item.status}</Tag>{(item.skip_reason || item.last_error) && <div className="small muted">{item.skip_reason || item.last_error}</div>}</td><td>{item.total_detections ?? "—"} objek</td></tr>)}</tbody></table></div>
          {(() => { const item=visualQueue.items.find(x=>x.key===visualSelected) || visualQueue.items.find(x=>x.status==="completed"); const report=item && visualReports[item.key]; return <div className="form">{!item ? <Empty>Menunggu video masuk antrean.</Empty> : !report ? <><b>{item.filename}</b><p className="small muted">{item.status==="retry_wait"?(item.skip_reason || item.last_error || "Gangguan sementara; sistem akan mencoba kembali otomatis."):item.status==="processing"?"AI sedang menganalisis frame video.":item.status==="completed"?(visualReportLoading[item.key]?"Memuat laporan AI…":"Laporan AI selesai."):"Menunggu giliran analisis."}</p>{item.status === "completed" && visualReportErrors[item.key] && <Notice tone="err" title="Hasil AI belum dapat dibuka">{visualReportErrors[item.key]}<div className="row wrap" style={{marginTop:8}}><button className="btn btn-sm" onClick={() => loadVisualReport(item.key)} disabled={!!visualReportLoading[item.key]}><RefreshCw size={13}/>{visualReportLoading[item.key]?"Memuat ulang…":"Coba muat hasil lagi"}</button></div></Notice>}{item.status === "completed" && !visualReportErrors[item.key] && !visualReportLoading[item.key] && <button className="btn btn-sm" onClick={() => loadVisualReport(item.key)}><RefreshCw size={13}/> Muat hasil</button>}{item.last_error && <Notice tone="warn">{item.last_error}</Notice>}</> : <>
            <b>{report.filename}</b><div className="stats"><Metric label="Deteksi" value={report.total_detections}/><Metric label="Frame" value={report.sampled_frames}/><Metric label="Confidence rata-rata" value={report.mean_confidence==null?"—":`${(report.mean_confidence*100).toFixed(1)}%`}/></div>
            <b>Penilaian aktivitas lalu lintas visual</b><div className="notice notice-info"><strong>{report.traffic_visual_assessment?.label || "Belum cukup bukti kendaraan"}</strong><div className="small">{report.traffic_visual_assessment?.detail || "Model belum mengidentifikasi cukup kelas kendaraan pada frame sampel."}</div></div><b>Pattern object recognition</b>{(report.patterns||[]).map((pattern,i)=><div key={i} className="notice notice-info"><strong>{pattern.label}</strong><div className="small">{pattern.detail}</div></div>)}
            <b>Preview deteksi AI</b><div className="grid-2">{(report.snapshots||[]).slice(0,4).map(shot=><figure key={shot.filename}><img src={shot.url} alt={`Deteksi ${shot.time}s`} style={{width:"100%",borderRadius:8}}/><figcaption className="small muted">{shot.time}s · {detectionCountValue(shot.detections)} objek</figcaption></figure>)}</div>
            <b>Distribusi kelas</b>{(report.classes||[]).slice(0,8).map((c,i)=><div key={c.label} className="row" style={{justifyContent:"space-between"}}><span>{c.label}</span><b>{c.count}</b></div>)}
            <p className="small muted">{report.quality_note}</p>
          </>}</div>; })()}
        </div> : <Empty>Belum ada video pada pustaka bersama. Video yang diunduh atau diimpor akan ditemukan otomatis.</Empty>}
      </Card>

      <details className="monitoring-manual-tools"><summary>Pengaturan kalibrasi, ROI & lajur (opsional untuk pengukuran fisik)</summary>
      <Card title="3. Camera Calibration Workspace · opsional" actions={<Tag tone={calibrations.length ? "ok" : "warn"}>{calibrations.length} konfigurasi tersimpan</Tag>}>
        <Notice tone="warn" title="Empat titik hanya draft; pengukuran meter memerlukan validasi independen">
          Penandaan empat sudut menyimpan draft geometri. Agar km/jam dan meter dapat diterbitkan, buka JSON lanjutan lalu tambahkan minimal satu pasangan titik kelima yang posisi gambar dan jarak bidang nyatanya diukur secara independen—jangan menginterpolasi titik kelima dari empat sudut yang sama. Sistem mensyaratkan leave-one-out RMSE ≤ 1 m, rasio inlier ≥ 80%, kamera stabil, dan kontinuitas ID yang valid. Jika gagal, metrik image-space tetap tersedia.
        </Notice>
        <div className="grid-2">
          <div className="form">
            <label className="field"><span className="field-label">Pilih video untuk mengambil frame kalibrasi</span><select value={videoId ? `${videoCatalog}:${videoId}` : ""} onChange={e => { const [catalog, id] = e.target.value.split(":"); setVideoCatalog(catalog || "source_videos"); setVideoId(id || ""); }}><option value="">Pilih video sumber…</option>{sourceVideos.map(item=><option key={`${item.catalog_type || "source_videos"}:${item.id}`} value={`${item.catalog_type || "source_videos"}:${item.id}`}>[{item.catalog_type === "media_library" ? "Downloader" : "Trimmer"}] #{item.id} · {item.filename} · {item.location_name || "Simpul belum diisi"}</option>)}</select></label>
            <div className="grid-2">
              <label className="field"><span className="field-label">Waktu frame (detik)</span><input type="number" min="0" step="1" value={calibrationFrameTime} onChange={e=>setCalibrationFrameTime(e.target.value)}/></label>
              <div className="field"><span className="field-label">Frame</span><button className="btn btn-sm" onClick={()=>setCalibrationFrameKey(x=>x+1)} disabled={!videoId}><ImagePlus size={13}/> Ambil / muat ulang frame</button></div>
            </div>
            {videoId && <CalibrationFrame key={String(videoId)} src={`${api.trafficVideoFrameUrl(videoId, calibrationFrameTime, videoCatalog)}&r=${calibrationFrameKey}`} loadingKey={calibrationFrameKey} points={calibrationImagePoints} onAddPoint={e=>{
              if(calibrationImagePoints.length>=4)return;
              const rect=e.currentTarget.getBoundingClientRect();
              const point=[Math.max(0,Math.min(1,(e.clientX-rect.left)/rect.width)),Math.max(0,Math.min(1,(e.clientY-rect.top)/rect.height))];
              setCalibrationImagePoints(old=>[...old,point]);
            }} onClear={()=>setCalibrationImagePoints([])}/>}
            <div className="grid-2">
              <label className="field"><span className="field-label">Nama simpul / kamera</span><input value={calibrationName} onChange={e=>setCalibrationName(e.target.value)} placeholder="Rest Area KM 57 - Kamera 01"/></label>
              <label className="field"><span className="field-label">Kode simpul / kamera</span><input value={nodeKey} onChange={e=>setNodeKey(e.target.value)} placeholder="rest_area_km_57_cam_01"/></label>
              <label className="field"><span className="field-label">Lebar referensi (meter)</span><input type="number" min="0.1" step="0.1" value={calibrationRoadWidth} onChange={e=>setCalibrationRoadWidth(e.target.value)}/></label>
              <label className="field"><span className="field-label">Panjang referensi (meter)</span><input type="number" min="0.1" step="0.1" value={calibrationRoadLength} onChange={e=>setCalibrationRoadLength(e.target.value)}/></label>
              <label className="field"><span className="field-label">Garis hitung dari kepala (meter, opsional)</span><input type="number" min="0" step="0.1" value={calibrationCountingLine} onChange={e=>setCalibrationCountingLine(e.target.value)}/></label>
            </div>
            <div className="form"><b>Konfirmasi batas antrean</b>
              <label className="row"><input type="checkbox" checked={calibrationHeadVisible} onChange={e=>setCalibrationHeadVisible(e.target.checked)}/> Kepala antrean benar-benar terlihat dalam frame</label>
              <label className="row"><input type="checkbox" checked={calibrationTailVisible} onChange={e=>setCalibrationTailVisible(e.target.checked)}/> Ekor antrean benar-benar terlihat dalam frame</label>
              <span className="small muted">Centang hanya jika batas terkait dapat dilihat penuh. Kedua tanda dibutuhkan sebelum sistem menyebut hasil sebagai panjang antrean penuh.</span>
            </div>
            <div className="row wrap"><button className="btn btn-primary" onClick={saveCalibration} disabled={calBusy || (!calibrationAdvanced && (calibrationImagePoints.length!==4 || !videoId))}><Save size={14}/>{calBusy ? "Menyimpan…" : calibrationAdvanced ? "Simpan JSON / validasi saat analisis" : "Simpan draft 4 titik"}</button><button className="btn" onClick={()=>{setCalibrationImagePoints([]);setCalibrationAdvanced(false);}}><RotateCcw size={14}/> Kalibrasi baru</button></div>
            <details><summary className="small">Mode lanjutan: lihat / edit JSON kalibrasi</summary><p className="small muted">Tambahkan minimal lima pasangan image_points/world_points_m yang benar-benar terukur. Titik kelima harus merupakan referensi lapangan independen, bukan titik tengah yang dihitung dari empat sudut.</p><textarea className="mono" rows={14} spellCheck="false" value={calibrationText} onChange={e=>setCalibrationText(e.target.value)} /><label className="row"><input type="checkbox" checked={calibrationAdvanced} onChange={e=>setCalibrationAdvanced(e.target.checked)}/> Simpan menggunakan JSON lanjutan</label></details>
          </div>
          <div className="form">
            <label className="field"><span className="field-label">Pilih kalibrasi tersimpan</span><select value="" onChange={e => e.target.value && loadCalibration(e.target.value)}><option value="">Pilih simpul / kamera…</option>{calibrations.map(x=><option key={x.node_key} value={x.node_key}>{x.name} ({x.node_key})</option>)}</select></label>
            <div className="row wrap"><button className="btn" onClick={loadCalibrations}><RefreshCw size={14}/> Muat daftar</button></div>
            <div className="notice notice-info"><strong>Urutan dan bidang referensi</strong><ol><li>Kepala kiri</li><li>Kepala kanan</li><li>Ekor kanan</li><li>Ekor kiri</li></ol>Masukkan lebar dan panjang bidang jalan yang benar-benar diketahui. Sistem membentuk centerline dari tengah batas kepala ke tengah batas ekor. Gunakan titik pada permukaan jalan yang sama, bukan objek di ketinggian berbeda.</div>
            <div className="kv"><dt>Mode</dt><dd>Homography planar untuk kamera statis</dd><dt>Level 1</dt><dd>Image-space selalu tersedia sesuai evidence</dd><dt>Level 2</dt><dd>Vehicle-equivalent belum diaktifkan</dd><dt>Level 3</dt><dd>≥5 pasangan terukur, LOO RMSE ≤1 m, inlier ≥80%</dd><dt>Drone bergerak</dt><dd>Metrik fisik statis dinonaktifkan bila gerak kamera terdeteksi</dd></div>
            <Notice tone="info" title="Hasil aman saat kalibrasi tidak tersedia">Sistem tetap dapat menghitung objek dan rentang visual dalam piksel. Meter dan km/jam harus kosong sampai geometri terkalibrasi dan kamera lolos pemeriksaan gerak.</Notice>
            {calibrations.length ? <div className="table-wrap"><table><thead><tr><th>Simpul/kamera</th><th>Nama</th><th>Diperbarui</th></tr></thead><tbody>{calibrations.map(x=><tr key={x.node_key}><td className="mono">{x.node_key}</td><td>{x.name}</td><td>{x.updated_at || "—"}</td></tr>)}</tbody></table></div> : <Empty>Belum ada kalibrasi kamera.</Empty>}
          </div>
        </div>
      </Card>

      <Card title="4. Road ROI & Lane Reference Manager · opsional" actions={<Tag tone={roadReferences.length ? "ok" : "warn"}>{roadReferences.length} referensi tersimpan</Tag>}>
        <Notice tone="info" title="Referensi visual per simpul dan scene">
          Koordinat seluruh polygon berada pada ruang gambar ternormalisasi 0–1. Definisikan road ROI, detection zone, koridor lajur, virtual counting line dan stop line dari frame referensi yang benar. Referensi tidak otomatis diwariskan ke scene lain atau video dengan rasio frame berbeda.
        </Notice>
        <div className="grid-2">
          <div className="form">
            <label className="field"><span className="field-label">Kode simpul / kamera</span><input value={nodeKey} onChange={e=>setNodeKey(e.target.value)} /></label>
            <label className="field"><span className="field-label">Scene key</span><input value={sceneKey} onChange={e=>setSceneKey(e.target.value)} placeholder="scene_001" /></label>
            <div className="row wrap">
              <button className="btn btn-sm" onClick={()=>openRoadReference()}><FileText size={13}/> Muat referensi scene</button>
              <button className="btn btn-sm" onClick={()=>loadRoadReferences(nodeKey)}><RefreshCw size={13}/> Refresh daftar</button>
            </div>
            {roadReferences.length ? <div className="table-wrap"><table><thead><tr><th>Scene</th><th>Nama</th><th>Lajur</th><th>Diperbarui</th></tr></thead><tbody>{roadReferences.map(item=><tr key={`${item.node_key}:${item.scene_key}`}><td><button className="btn btn-sm" onClick={()=>{setSceneKey(item.scene_key);void openRoadReference(item.node_key,item.scene_key);}}>{item.scene_key}</button></td><td>{item.name}</td><td>{item.lane_corridors?.length || 0}</td><td>{item.updated_at || "—"}</td></tr>)}</tbody></table></div> : <Empty>Belum ada road ROI / lane reference untuk simpul ini.</Empty>}
          </div>
          <div className="form">
            <label className="field"><span className="field-label">Editor JSON referensi visual</span><textarea className="mono" rows={19} spellCheck="false" value={roadReferenceText} onChange={e=>setRoadReferenceText(e.target.value)} /></label>
            <div className="small muted">Isi road_polygon_image dan detection_zone_polygon dengan minimal tiga titik. Setiap lajur mempunyai lane_id unik serta polygon. Virtual counting line dan stop line masing-masing tepat dua titik. Template ini adalah contoh koordinat, bukan hasil deteksi jalan otomatis.</div>
            <div className="row wrap"><button className="btn btn-primary" onClick={saveRoadReference} disabled={roadReferenceBusy || !nodeKey.trim() || !sceneKey.trim()}><Save size={14}/>{roadReferenceBusy ? "Menyimpan…" : "Validasi & simpan referensi"}</button><button className="btn" onClick={()=>setRoadReferenceText(JSON.stringify({node_key:nodeKey,scene_key:sceneKey,frame_size:{width:1920,height:1080},road_polygon_image:[],detection_zone_polygon:[],lane_corridors:[],virtual_counting_line:null,stop_line:null,queue_corridors:[],settings:{}},null,2))}><RotateCcw size={14}/> JSON kosong</button></div>
          </div>
        </div>
      </Card>

      </details>
      <Card title="5. Traffic Intelligence · pemeriksaan & analisis lanjutan opsional" actions={<Tag tone="info">RT-DETRv4-S / ONNX Runtime + ByteTrack</Tag>}>
        <div className="grid-2">
          <div className="form">
            <div className="notice notice-info"><strong>Video terpilih</strong><div>{selectedSourceVideo?.filename || (videoId ? `Video ID ${videoId}` : "Belum ada video dipilih")}</div>{selectedSourceVideo?.canonical_title && <div className="small muted">{selectedSourceVideo.canonical_title} · {selectedSourceVideo.recognition_status === "identified" ? "Teridentifikasi" : "Perlu pemeriksaan"}</div>}<div className="row wrap"><button className="btn btn-sm" onClick={loadSourceVideos} disabled={videoListBusy}><RefreshCw size={13}/>{videoListBusy ? "Memuat video…" : "Perbarui pustaka video"}</button><a className="btn btn-sm" href="/sources/">Buka manajemen sumber</a></div><span className="small muted">{sourceVideos.length} video di katalog Downloader/Trimmer. Pilih video di Camera Calibration Workspace di atas.</span></div>
            <label className="field"><span className="field-label">Atau masukkan Video ID secara manual</span><input type="number" min="1" step="1" value={videoId} onChange={e => setVideoId(e.target.value)} placeholder="Contoh: 125" /></label>
            <label className="field"><span className="field-label">Kode simpul / kamera</span><input value={nodeKey} onChange={e => setNodeKey(e.target.value)} placeholder="rest_area_km_57_cam_01" /></label>
            <div className="grid-2"><label className="field"><span className="field-label">Sampling (frame/detik)</span><select value={sampleFps} onChange={e => setSampleFps(e.target.value)}><option value="0.25">0,25 (hemat)</option><option value="0.5">0,5</option><option value="1">1</option><option value="2">2 (hemat)</option><option value="5">5 (seimbang)</option><option value="10">10 (lebih rinci)</option><option value="15">15 (maksimum)</option></select></label><label className="field"><span className="field-label">Batas durasi (detik; 0 = seluruh video)</span><input type="number" min="0" max="86400" value={maxSeconds} onChange={e => setMaxSeconds(e.target.value)} /></label></div>
            <Notice tone="info">Seluruh rentang video dicakup secara temporal, tetapi jumlah inferensi dibatasi 480 frame secara default agar CPU tidak terbebani. Bila video sangat panjang, jarak antarsampel otomatis melebar; kendaraan yang melintas cepat dapat terlewat. Untuk pemeriksaan lebih rinci, naikkan DVP_TRANSPORT_MAX_SAMPLE_FRAMES (maksimal 2.000). Definisikan Road ROI dan virtual counting line untuk metrik ruang gambar. Video harus sudah masuk ke pustaka/proyek Trimmer. Tanpa kalibrasi scene yang valid, meter, km/jam dan kendaraan/km/lajur tidak diterbitkan.</Notice>
            <button className="btn btn-primary" disabled={analysisBusy || !Number(videoId) || !nodeKey.trim()} onClick={startAnalysis}><Activity size={15}/>{analysisBusy ? "Menyiapkan…" : "Analisis ulang opsional"}</button>
          </div>
          <div>
            {job ? <div className="form">
              <div className="row wrap"><Tag tone={job.status === "completed" ? "ok" : job.status === "failed" ? "err" : "info"}>{job.status}</Tag><span className="small muted">{job.stage || "Menunggu"}</span></div>
              <ProgressBar value={job.progress || 0} />
              {job.error && <Notice tone="err" title="Analisis gagal">{job.error}</Notice>}
              {job.poll_warning && <Notice tone="warn" title="Koneksi sementara terganggu">{job.poll_warning}</Notice>}
              {job.status === "queued" || job.status === "running" ? <Loading text="Analisis lokal berjalan. Status diperbarui otomatis."/> : null}
              {job.report_loading && <Loading text="Analisis selesai. Memuat laporan hasil…"/>}
              {job.report_error && <Notice tone="err" title="Laporan belum dapat dibuka">{job.report_error}<div className="row wrap" style={{marginTop:8}}><button className="btn btn-sm" onClick={reloadTrafficReport} disabled={reportReloadBusy}><RefreshCw size={13}/>{reportReloadBusy ? "Memuat ulang…" : "Coba muat laporan lagi"}</button></div></Notice>}
              {report && <>
                <Notice tone={report.coverage_complete ? "info" : "warn"} title={`Cakupan analisis: ${report.coverage_complete ? "seluruh durasi video" : "belum seluruh durasi"}`}>Diperiksa {formatDuration(report.analyzed_duration_s)} dari {formatDuration(report.duration_s)} ({Math.round((report.coverage_fraction || 0) * 100)}% cakupan durasi), menggunakan sampling efektif {report.effective_sample_fps ?? report.sample_fps} frame/detik{report.sampling_capped ? ` (dibatasi dari target ${report.sample_fps} fps untuk menjaga waktu dan memori)` : ""}. {report.analysis_note || "Hasil merupakan analisis frame sampel sepanjang video."}</Notice>
                {report.detector_available === false && <Notice tone="warn" title="Mode OpenCV fallback — deteksi kendaraan belum aktif">Frame, gerak kamera, dan kontinuitas temporal sudah dianalisis. Model deteksi objek belum lolos validasi, sehingga jumlah kendaraan, kelas objek, arus, dan antrean berbasis deteksi tidak tersedia. Hasil ini bukan kesimpulan bahwa jalan kosong.</Notice>}
                <div className="stats"><Metric label="Kendaraan unik" value={report.detector_available === false ? "Belum tersedia" : report.vehicle_count_unique} /><Metric label="Confidence analisis" value={`${report.confidence_index}%`} hint={report.confidence_type} /><Metric label="Estimasi rentang antrean maksimum" value={queue?.queue_length_max_m != null ? `${queue.queue_length_max_m} m (estimasi)` : queue?.visible_queue_span_max_m != null ? `${queue.visible_queue_span_max_m} m (estimasi segmen terlihat)` : "Tidak tersedia"} /><Metric label="Indeks bukti estimasi antrean" value={`${queue?.confidence_index ?? 0}%`} hint="Bukan probabilitas terkalibrasi" /><Metric label="Kecepatan median (estimasi)" value={report.median_speed_kmh != null ? `${report.median_speed_kmh} km/jam` : "Tidak tersedia"} /><Metric label="Arus kendaraan (estimasi)" value={report.flow_measurement?.vehicles_per_minute != null ? `${report.flow_measurement.vehicles_per_minute} kendaraan/menit` : "Belum ada garis hitung"} /><Metric label="Okupansi area jalan" value={report.vehicle_bbox_occupancy_mean_pct != null ? `${report.vehicle_bbox_occupancy_mean_pct}%` : "Belum dikonfigurasi"} /></div>
                {report.image_space_metrics && report.detector_available !== false && <div className="form"><h4>Metrik visual tanpa kalibrasi fisik</h4><Notice tone="info" title="Image-space only">Nilai berikut berasal dari frame sampel dan referensi visual. Ini bukan km/jam, meter, ataupun kendaraan/km/lajur.</Notice><div className="stats"><Metric label="Kendaraan aktif rata-rata" value={report.image_space_metrics.active_vehicle_count_mean ?? "—"}/><Metric label="Maksimum aktif dalam sampel" value={report.image_space_metrics.active_vehicle_count_max ?? "—"}/><Metric label="Track unik" value={report.image_space_metrics.unique_track_count ?? "Tidak andal"} hint={report.image_space_metrics.unique_track_count_status}/><Metric label="Kecepatan relatif median" value={report.image_space_metrics.median_relative_speed_px_s != null ? `${report.image_space_metrics.median_relative_speed_px_s} px/s` : "—"}/><Metric label="Kepadatan relatif" value={report.image_space_metrics.relative_density_vehicles_per_1000_pixels ?? "—"} hint="kendaraan / 1000 piksel ROI"/><Metric label="Okupansi temporal sampel" value={`${report.image_space_metrics.time_occupancy_sampled_pct ?? 0}%`}/><Metric label="Cakupan bbox jalan" value={report.image_space_metrics.visual_road_coverage_mean_pct != null ? `${report.image_space_metrics.visual_road_coverage_mean_pct}%` : "—"}/><Metric label="Rentang kandidat antrean visual maksimum" value={report.image_space_queue_measurement?.max_queue_extent_px != null ? `${report.image_space_queue_measurement.max_queue_extent_px} px` : "Tidak tersedia"}/></div><div className="small muted">Status metrik fisik: {report.image_space_metrics.physical_metric_status || "unavailable"}. Arus lintas garis: {report.image_space_flow_measurement?.available ? `${report.image_space_flow_measurement.crossings} crossing · ${report.image_space_flow_measurement.vehicles_per_minute} kendaraan/menit (rate dari sampel)` : "Tidak tersedia; definisikan virtual counting line dan pastikan tracking berkesinambungan."}</div></div>}
                {report.lane_measurements?.available && <div className="form"><h4>Pengukuran per lajur (image-space)</h4><div className="table-wrap"><table><thead><tr><th>Lajur</th><th>Track unik</th><th>Crossing</th></tr></thead><tbody>{Object.entries(report.lane_measurements.unique_tracks_by_lane || {}).map(([lane,count])=><tr key={lane}><td>{lane}</td><td>{count}</td><td>{report.lane_measurements.visual_crossings_by_lane?.[lane]?.total ?? "—"}</td></tr>)}</tbody></table></div><div className="small muted">{report.lane_measurements.note}</div></div>}
                {report.detector_available !== false && report.vehicle_count_unique === 0 && <Notice tone="warn" title="Belum ada objek kendaraan terdeteksi">Hasil nol tidak otomatis berarti jalan kosong. Periksa status model, kualitas frame, sudut kamera, ukuran objek, dan ambang confidence. {report.detector_video_preflight_note || "Sistem telah memeriksa frame sampel, tetapi tidak memperoleh deteksi kendaraan yang dapat dikonfirmasi."}</Notice>}
                {report.vehicle_counts_by_class && Object.keys(report.vehicle_counts_by_class).length > 0 && <div className="form"><h4>Jumlah kendaraan per kelas (ID unik yang terlacak)</h4><div className="table-wrap"><table><thead><tr><th>Kelas objek</th><th>Jumlah unik</th></tr></thead><tbody>{Object.entries(report.vehicle_counts_by_class).sort((a,b)=>b[1]-a[1]).map(([label,count])=><tr key={label}><td>{label}</td><td>{count}</td></tr>)}</tbody></table></div></div>}
                <div className="kv"><dt>Mode analisis</dt><dd>{report.analysis_mode === "motion_quality_only" ? "OpenCV motion/quality-only · tanpa deteksi objek" : report.detector}</dd><dt>Tracker</dt><dd>{report.tracker}</dd><dt>Kalibrasi valid</dt><dd>{report.calibration?.valid_for_meter_measurement ? "Ya" : "Tidak"}</dd><dt>Confidence deteksi</dt><dd>{report.confidence_components?.detection_confidence ?? "—"}%</dd><dt>Tracking persistence</dt><dd>{report.confidence_components?.tracking_persistence ?? "—"}%</dd><dt>Kualitas kalibrasi</dt><dd>{report.confidence_components?.geometric_calibration ?? "—"}%</dd><dt>Visibilitas bukti</dt><dd>{report.confidence_components?.road_visibility ?? "—"}%</dd><dt>Head track</dt><dd>{queue?.head?.track_id ?? "Belum teridentifikasi"}</dd><dt>Tail track</dt><dd>{queue?.tail?.track_id ?? "Belum teridentifikasi"}</dd><dt>Arah positif</dt><dd>{report.vehicle_directions?.positive ?? "—"} · {report.vehicle_directions?.positive_label || "—"}</dd><dt>Arah negatif</dt><dd>{report.vehicle_directions?.negative ?? "—"} · {report.vehicle_directions?.negative_label || "—"}</dd></div>
                {queue?.lane_results?.length > 0 && <div className="form"><h4>Antrean per lajur</h4><div className="table-wrap"><table><thead><tr><th>Lajur</th><th>Rentang terlihat (m)</th><th>Kendaraan</th><th>Kecepatan rata-rata</th></tr></thead><tbody>{queue.lane_results.map((lane,i)=><tr key={i}><td>{lane.lane_id}</td><td>{lane.visible_queue_span_m}</td><td>{lane.vehicle_count}</td><td>{lane.mean_speed_kmh} km/jam</td></tr>)}</tbody></table></div></div>}
                {queue && <Notice tone={queue.full_queue_length_available ? "info" : "warn"} title={queue.full_queue_length_available ? "Estimasi batas antrean penuh — titik kepala dan ekor dikonfirmasi" : "Estimasi hanya pada rentang antrean yang terlihat"}>{queue.interpretation} Kepala terlihat: {queue.head_visibility_confirmed ? "Ya" : "Belum dikonfirmasi"}; ekor terlihat: {queue.tail_visibility_confirmed ? "Ya" : "Belum dikonfirmasi"}. {queue.limitation} Angka ini adalah estimasi berbasis model dan kalibrasi, bukan pengukuran survei tersertifikasi.</Notice>}
                {report.traffic_condition_recommendation && <div className="form"><div className="row wrap" style={{justifyContent:"space-between"}}><b>✦ Saran AI — kondisi lalu lintas</b><Tag tone={report.traffic_condition_recommendation.evidence_level === "sedang-tinggi" ? "ok" : report.traffic_condition_recommendation.evidence_level === "sedang" ? "info" : "warn"}>Bukti {report.traffic_condition_recommendation.evidence_level || "rendah"}</Tag></div><div className="row wrap"><strong>{report.traffic_condition_recommendation.value || "Tidak Teridentifikasi"}</strong><span className="small muted">{report.traffic_condition_recommendation.method === "calibrated_speed_and_tracking" ? "Kecepatan dan tracking terkalibrasi" : "Estimasi kepadatan visual"}</span></div><p className="muted small">{report.traffic_condition_recommendation.basis}</p><button className="btn btn-sm" disabled={!report.traffic_condition_recommendation.value} onClick={() => setFeedbackCondition(report.traffic_condition_recommendation.value)}>Gunakan saran untuk isian kondisi lalin</button></div>}
                {report.queue_growth && <Notice tone="info" title="Tren antrean deskriptif">Perubahan: {report.queue_growth.change_m_per_min != null ? `${report.queue_growth.change_m_per_min} m/menit` : "Belum cukup frame valid"}; tren: {report.queue_growth.trend}.</Notice>}
                {report.weather_visual_assessment && <div className="form"><div className="row wrap" style={{justifyContent:"space-between"}}><b>✦ Saran AI — kondisi cuaca visual</b><Tag tone={report.weather_visual_assessment.available ? "info" : "warn"}>{report.weather_visual_assessment.available ? `Confidence model ${Math.round((report.weather_visual_assessment.confidence || 0)*100)}%` : "Model vision belum aktif"}</Tag></div><strong>{weatherLabel(report.weather_visual_assessment.weather_condition)}</strong><p className="muted small">{report.weather_visual_assessment.available ? `${report.weather_visual_assessment.evidence || "Tidak ada uraian bukti."} ${report.weather_visual_assessment.qualification || "Estimasi visual lokal; bukan data meteorologi resmi."} Frame representatif: ${report.weather_visual_assessment.frames_reviewed || 0}.` : (report.weather_visual_assessment.reason || "Model vision lokal tidak aktif; cuaca tidak dianalisis.")}</p><button className="btn btn-sm" disabled={!report.weather_visual_assessment.available || weatherLabel(report.weather_visual_assessment.weather_condition) === "Tidak Teridentifikasi"} onClick={() => setFeedbackWeather(weatherLabel(report.weather_visual_assessment.weather_condition))}>Gunakan saran untuk isian cuaca</button></div>}
                {report.recommendations?.length > 0 && <div className="form"><h4>Rekomendasi tindak lanjut (aturan transparan)</h4>{report.recommendations.map((item,i)=><Notice key={i} tone={item.priority === "high" ? "warn" : "info"} title={`${item.priority.toUpperCase()} · ${item.action}`}>{item.basis}</Notice>)}</div>}
                {report.anomalies?.length > 0 && <Notice tone="warn" title="Anomali perubahan antrean">{report.anomalies.map((item,i)=><div key={i}>{item.type}: +{item.delta_m} m ({item.change_pct}%) pada {formatDuration(item.from_s)}–{formatDuration(item.to_s)}.</div>)}</Notice>}
                <div className="row wrap"><a className="btn" href={api.exportTrafficReportUrl(job.job_id)}><ArrowDownToLine size={14}/> Unduh laporan Excel</a><button className="btn" onClick={loadHistory}><RefreshCw size={14}/> Perbarui histori simpul</button></div>
                <div className="form"><h4>Evaluasi operator (opsional)</h4><div className="grid-2"><label className="field"><span className="field-label">Kondisi lalu lintas terverifikasi</span><select value={feedbackCondition} onChange={e=>setFeedbackCondition(e.target.value)}>{["Normal","Normal Lancar","Lancar","Ramai Lancar","Ramai","Padat","Padat Merayap","Macet","Tidak Teridentifikasi"].map(x=><option key={x}>{x}</option>)}</select></label><label className="field"><span className="field-label">Cuaca terverifikasi</span><select value={feedbackWeather} onChange={e=>setFeedbackWeather(e.target.value)}>{WEATHER_OPTIONS.map(x=><option key={x}>{x}</option>)}</select></label><label className="field"><span className="field-label">Koreksi rentang antrean (m), bila ada ukuran lapangan</span><input type="number" min="0" value={feedbackQueue} onChange={e=>setFeedbackQueue(e.target.value)} placeholder="Kosongkan jika tidak ada"/></label></div><label className="field"><span className="field-label">Catatan / bukti operator</span><textarea rows={2} value={feedbackNote} onChange={e=>setFeedbackNote(e.target.value)} placeholder="Catatan verifikasi lapangan, titik kepala/ekor, kondisi kamera…"/></label><button className="btn btn-primary" onClick={submitFeedback} disabled={feedbackBusy}><Check size={14}/>{feedbackBusy ? "Menyimpan…" : "Simpan verifikasi operator"}</button></div>
                {report.warnings?.length > 0 && <Notice tone="warn" title="Batas dan peringatan"><ul>{report.warnings.map((x,i)=><li key={i}>{x}</li>)}</ul></Notice>}
              </>}
            </div> : <Empty>Hasil analisis, confidence, saran lalu lintas, dan bukti frame akan ditampilkan di sini.</Empty>}
          </div>
        </div>
        {report?.snapshots?.length > 0 && <div className="form"><h4>Bukti inferensi aktual</h4><div className="cards">{report.snapshots.map((item, index)=><div className="project-card" key={`${item.filename}-${index}`}><img src={item.url} alt={`Frame hasil inferensi ${formatDuration(item.time_s)}`} loading="lazy" style={{width:"100%",borderRadius:8,background:"#0f172a"}}/><div className="row" style={{justifyContent:"space-between"}}><b>{formatDuration(item.time_s)}</b><Tag tone="info">{report.detector_available === false ? "Frame visual · detector belum aktif" : `${item.detections} deteksi`}</Tag></div>{item.visible_queue_span_m != null && <span className="small">Rentang antrean terlihat {item.visible_queue_span_m} m</span>}</div>)}</div></div>}
        {report?.timeline?.length > 0 && <div className="table-wrap"><table><thead><tr><th>Waktu</th><th>Deteksi</th><th>Okupansi bbox</th><th>Kandidat antrean (px)</th><th>Rentang antrean terlihat (m)</th><th>Panjang penuh (m)</th><th>Kendaraan antre</th><th>Gerak kamera (px)</th></tr></thead><tbody>{report.timeline.slice(0, timelineLimit).map((row,i)=><tr key={i}><td>{formatDuration(row.time_s)}</td><td>{report.detector_available === false ? "—" : detectionCountValue(row.detections)}</td><td>{report.detector_available === false || row.vehicle_bbox_occupancy_pct == null ? "—" : `${row.vehicle_bbox_occupancy_pct}%`}</td><td>{row.queue?.queue_extent_px ?? "—"}</td><td>{row.queue?.visible_queue_span_m ?? "—"}</td><td>{row.queue?.queue_length_m == null ? "—" : row.queue.queue_length_m}</td><td>{row.queue?.vehicle_count ?? "—"}</td><td>{row.camera_motion_median_px}</td></tr>)}</tbody></table></div>}{report?.timeline?.length > timelineLimit && <div className="row wrap" style={{justifyContent:"center",marginTop:10}}><span className="small muted">Menampilkan {Math.min(timelineLimit, report.timeline.length)} dari {report.timeline.length} titik waktu</span><button className="btn btn-sm" onClick={() => setTimelineLimit(value => Math.min(report.timeline.length, value + 100))}>Tampilkan 100 berikutnya</button></div>}
      </Card>

      <Card title="6. Histori kinerja simpul & deteksi duplikasi lintas sumber">
        <div className="grid-2">
          <div className="form"><div className="row wrap"><b>Histori analisis simpul</b><button className="btn btn-sm" onClick={loadHistory}><RefreshCw size={13}/> Muat ulang</button></div>{history.length ? <div className="table-wrap"><table><thead><tr><th>Tanggal analisis</th><th>Video</th><th>Kendaraan</th><th>Antrean maks.</th><th>Confidence</th></tr></thead><tbody>{history.slice(0,30).map((row,i)=><tr key={row.job_id || i}><td>{row.created_at || "—"}</td><td>{row.video || row.video_id || "—"}</td><td>{row.vehicle_count_unique ?? "—"}</td><td>{row.queue_measurement?.queue_length_max_m != null ? `${row.queue_measurement.queue_length_max_m} m (penuh)` : row.queue_measurement?.visible_queue_span_max_m != null ? `${row.queue_measurement.visible_queue_span_max_m} m (terlihat)` : "—"}</td><td>{row.confidence_index ?? "—"}%</td></tr>)}</tbody></table></div> : <Empty>Belum ada laporan untuk simpul ini. Publikasi otomatis tersedia di panel atas.</Empty>}</div>
          <div className="form">
            <div className="row wrap" style={{ justifyContent: "space-between" }}><b>Antrean perceptual fingerprint lintas sumber</b><Tag tone={duplicateQueue.worker_running ? "ok" : "warn"}>{duplicateQueue.worker_running ? "Worker aktif" : "Worker tidak aktif"}</Tag></div>
            <p className="muted small">Pemeriksaan pra-analisis menerapkan gerbang identitas simpul canonical + tanggal kalender + jam HH:MM. Kecocokan persis ditahan untuk keputusan operator (tidak menghapus file). Identitas tidak lengkap tidak ditebak sebagai duplikat dan tetap melewati pemeriksaan metadata, SHA-256, serta fingerprint visual yang sudah tersedia.</p>
            <div className="stats">
              <Metric label="Review pra-analisis menunggu" value={preanalysisReviews.counts?.pending ?? 0}/>
              <Metric label="Disetujui untuk diproses" value={preanalysisReviews.counts?.approved ?? 0}/>
              <Metric label="Dikonfirmasi duplikat" value={preanalysisReviews.counts?.rejected ?? 0}/>
            </div>
            {preanalysisReviews.items?.filter(item => item.status === "pending").length > 0 ? <div className="table-wrap"><table><thead><tr><th>Simpul · Tanggal · Jam</th><th>Video kandidat</th><th>Rekaman yang cocok</th><th>Bukti identitas</th><th>Keputusan operator</th></tr></thead><tbody>{preanalysisReviews.items.filter(item => item.status === "pending").map(item => <tr key={item.id}>
              <td><b>{item.node_name}</b><div className="small muted">{item.event_date} · {item.event_time} · {item.evidence?.weekday || "Hari diturunkan dari tanggal"}</div></td>
              <td>#{item.candidate_video_id}<div className="small muted">{item.candidate_filename || "Nama file tidak tersedia"}</div></td>
              <td>#{item.existing_video_id}<div className="small muted">{item.existing_filename || "Nama file tidak tersedia"}</div></td>
              <td><Tag tone="warn">Identitas kejadian sama persis</Tag><div className="small muted">Status antrean ditahan; file tidak dihapus.</div></td>
              <td><div className="row wrap"><button className="btn btn-sm" disabled={!!duplicateReviewBusy} onClick={() => fingerprintEventPair(item)}>Periksa fingerprint</button><button className="btn btn-sm btn-primary" disabled={!!duplicateReviewBusy} onClick={() => decideEventDuplicate(item.id,"approve")}>Tetap proses</button><button className="btn btn-sm" disabled={!!duplicateReviewBusy} onClick={() => decideEventDuplicate(item.id,"reject")}>Tandai duplikat</button></div></td>
            </tr>)}</tbody></table></div> : <Empty>Tidak ada kandidat duplikat pra-analisis yang menunggu keputusan operator.</Empty>}
            <div className="form" style={{marginTop:14}}>
              <div className="row wrap" style={{justifyContent:"space-between"}}><b>Review duplikat saat impor basis data Strategi</b><Tag tone={(strategyDuplicateReviews.counts?.pending || 0) > 0 ? "warn" : "ok"}>{strategyDuplicateReviews.counts?.pending || 0} menunggu</Tag></div>
              <p className="muted small">Pemeriksaan dijalankan sebelum job unduhan dibuat. Kunci cocok adalah simpul canonical + tanggal lokal + jam HH:MM. Kandidat yang cocok tidak diunduh otomatis sampai operator memilih Tetap proses; penolakan hanya menandai duplikat dan tidak menghapus baris sumber maupun file lain.</p>
              {strategyDuplicateReviews.items?.filter(item => item.status === "pending").length ? <div className="table-wrap"><table><thead><tr><th>Simpul · Tanggal · Jam</th><th>Kandidat DB</th><th>Rekaman terdahulu</th><th>Bukti</th><th>Keputusan</th></tr></thead><tbody>{strategyDuplicateReviews.items.filter(item => item.status === "pending").map(item => <tr key={`strategy-${item.id}`}>
                <td><b>{item.node_name}</b><div className="small muted">{item.event_date} · {item.event_time} · {item.evidence?.weekday || "Hari diturunkan dari tanggal"}</div></td>
                <td>{item.candidate_video_id || "—"}<div className="small muted">Sumber #{item.candidate_source_id}</div><div className="small">{item.candidate_title || "Judul belum tersedia"}</div></td>
                <td>{item.existing_video_id || "—"}<div className="small muted">Sumber #{item.existing_source_id}</div><div className="small">{item.existing_title || "Judul belum tersedia"}</div></td>
                <td><Tag tone="warn">Kecocokan identitas persis</Tag><div className="small muted">Job unduhan belum dibuat.</div></td>
                <td><div className="row wrap"><button className="btn btn-sm btn-primary" disabled={!!duplicateReviewBusy} onClick={() => decideStrategyEventDuplicate(item.id,"approve")}>Tetap proses</button><button className="btn btn-sm" disabled={!!duplicateReviewBusy} onClick={() => decideStrategyEventDuplicate(item.id,"reject")}>Tandai duplikat</button></div></td>
              </tr>)}</tbody></table></div> : <Empty>Tidak ada kandidat duplikat impor DB Strategi yang menunggu keputusan.</Empty>}
              <div className="small muted">Total review: {Object.values(strategyDuplicateReviews.counts || {}).reduce((sum, value) => sum + Number(value || 0), 0)} · disetujui: {strategyDuplicateReviews.counts?.approved || 0} · ditolak: {strategyDuplicateReviews.counts?.rejected || 0}</div>
            </div>
            <div className="stats">
              <Metric label="Menunggu" value={duplicateQueue.counts?.queued ?? 0}/>
              <Metric label="Diproses" value={duplicateQueue.counts?.processing ?? 0}/>
              <Metric label="Selesai" value={duplicateQueue.counts?.completed ?? 0}/>
              <Metric label="Relasi duplikat terkonfirmasi" value={duplicateReports.reduce((sum, report) => sum + Number(report.confirmed_duplicate_count || 0), 0)}/>
              <Metric label="Relasi kemungkinan duplikat — review" value={duplicateReports.reduce((sum, report) => sum + Number(report.possible_duplicate_count || 0), 0)}/>
              <Metric label="Kecocokan metadata" value={duplicateReports.reduce((sum, report) => sum + Number(report.metadata_match_count || 0), 0)}/>
              <Metric label="Menunggu retry" value={duplicateQueue.counts?.retry_wait ?? 0}/>
              <Metric label="Gagal" value={duplicateQueue.counts?.failed ?? 0}/>
            </div>
            <div className="row wrap"><button className="btn btn-primary" onClick={refreshDuplicateLibrary} disabled={duplicateBusy}><RefreshCw size={14}/>{duplicateBusy ? "Memperbarui…" : "Perbarui / antrekan pustaka"}</button><span className="small muted">Retry otomatis aktif</span><button className="btn" onClick={loadDuplicateState}><RefreshCw size={14}/> Muat status</button></div>
            <div className="small muted">Jeda antarvideo sekitar {duplicateQueue.delay_seconds ?? 5} detik · penemuan video baru setiap {duplicateQueue.discovery_interval_seconds ?? 45} detik · {(duplicateQueue.max_attempts ?? 0) === 0 ? "retry otomatis tanpa batas untuk gangguan sementara" : `maksimal ${duplicateQueue.max_attempts} percobaan`}. Pemrosesan berlangsung di backend dan antrean disimpan lintas restart.</div>
            {duplicateQueue.items?.length ? <div className="table-wrap"><table><thead><tr><th>Video</th><th>Status pemrosesan</th><th>Percobaan</th><th>Hasil duplikasi</th><th>Terakhir diperbarui</th><th>Aksi</th></tr></thead><tbody>{duplicateQueue.items.slice(0, 100).map(item => {
              const report = duplicateReports.find(value => String(value.video_id) === String(item.video_id));
              const candidates = report?.candidates || [];
              const confirmed = candidates.filter(candidate => candidate.classification === "confirmed_duplicate");
              const possible = candidates.filter(candidate => candidate.classification !== "confirmed_duplicate");
              const status = item.status === "completed" ? "Selesai" : item.status === "processing" ? "Diproses" : item.status === "queued" ? "Menunggu" : item.status === "retry_wait" ? "Menunggu retry" : item.status === "failed" ? "Gagal" : item.status === "skipped_duplicate" ? "Duplikat dilewati" : item.status;
              const tone = item.status === "completed" ? "ok" : item.status === "failed" ? "err" : item.status === "processing" ? "info" : item.status === "skipped_duplicate" ? "muted" : "warn";
              return <tr key={item.video_id}><td><b>#{item.video_id}</b> · {item.filename}{report?.is_canonical === false && <div className="small muted">Bukan kanonis · gunakan video #{report.canonical_video_id}</div>}</td><td><Tag tone={tone}>{status}</Tag>{item.last_error && <div className="small text-err">{item.last_error}</div>}</td><td>{item.attempt_count || 0}/{item.max_attempts || duplicateQueue.max_attempts || "∞"}</td><td>{report ? <><div><Tag tone="ok">Terkonfirmasi: {confirmed.length}</Tag> <Tag tone="warn">Review: {possible.length}</Tag></div>{candidates.slice(0, 2).map(candidate => <div className="small" key={candidate.video_id}>#{candidate.video_id} · {Math.round((candidate.match_ratio || 0) * 100)}% · {candidate.classification === "confirmed_duplicate" ? "terkonfirmasi" : "perlu review"}</div>)}{report.metadata_match_count > 0 && <div className="small muted">Metadata cocok: {report.metadata_match_count}</div>}</> : "Belum ada laporan"}</td><td>{item.updated_at || item.enqueued_at || "—"}</td><td>{item.status === "completed" && (candidates.length || report?.metadata_matches?.length) ? <button className="btn btn-sm" onClick={() => api.duplicateReport(item.video_id).then(result => toast(`${result.confirmed_duplicate_count || 0} duplikat terkonfirmasi · ${result.possible_duplicate_count || 0} perlu review.`, "info")).catch(error => toast(error.message, "err"))}>Detail</button> : item.status === "retry_wait" ? "Retry otomatis terjadwal" : item.status === "skipped_duplicate" ? `Pakai #${item.canonical_video_id}` : "—"}</td></tr>;
            })}</tbody></table></div> : <Empty>Antrean masih kosong. Setelah ada video lokal di pustaka Trimmer, sistem akan menemukannya dan membuat pekerjaan fingerprint per video secara otomatis.</Empty>}
            <div className="small muted">SHA-256 identik dikonfirmasi. ID sumber yang sama dengan kemiripan visual dan durasi sangat tinggi juga dapat dikonfirmasi sebagai variasi encoding. pHash yang mirip tetapi tidak memenuhi aturan tersebut adalah kemungkinan duplikat. Tidak ada file yang dihapus; unggahan terbaru menjadi sumber kanonis untuk analisis otomatis.</div>
          </div>
        </div>
      </Card>

      <Card title="7. Model dan batas penggunaan">
        <div className="grid-2">
          <div className="form">
            <div className="row"><BadgeCheck size={17}/><b>Pemrosesan lokal</b></div>
            <p className="muted">API lokal FastAPI, OpenCV, RT-DETRv4-S ONNX sebagai detector utama CPU 16 GB, YOLOX-S OpenCV Zoo sebagai fallback, ByteTrack yang dikalibrasi terhadap FPS sampling, serta fallback asosiasi bounding-box berbasis IoU. Semua checkpoint utama dipin SHA-256 dan tidak memerlukan API berbayar.</p>
            <p className="muted">Tidak ada API key atau login eksternal pada modul ini. Bobot model perlu tersedia di folder data/models sebelum analisis dapat berjalan saat offline.</p>
          </div>
          <div className="form">
            <div className="row"><AlertTriangle size={17}/><b>Bukan alat ukur survei tersertifikasi</b></div>
            <p className="muted">Confidence index adalah indeks bukti yang dapat dijelaskan, bukan probabilitas terkalibrasi. Hasil tetap perlu dibandingkan dengan pengukuran lapangan, terutama untuk laporan operasional resmi.</p>
            <p className="muted">Model COCO dapat melewatkan sepeda motor/kendaraan kecil pada sudut drone dan tidak otomatis mengenali marka, hambatan, atau penyebab kemacetan. Road ROI/lajur pada versi ini memerlukan referensi visual per scene yang dikoreksi/ditentukan operator; deteksi jalan otomatis, LightGBM, dan YouTube Live rolling analysis belum diaktifkan.</p>
          </div>
        </div>
      </Card>
    </div>
  );
}
