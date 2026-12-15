import { useEffect, useRef, useState } from "react";
import { Card, ErrorBox, Field, Notice, Tag, useConfirm, useToast } from "../components/ui.jsx";
import { useLoad } from "../hooks/useApi.js";
import { api } from "../services/api.js";
import AnnotationCanvas from "../components/AnnotationCanvas.jsx";

const AI_SECTION_IDS = ["ai-overview", "ai-pipeline-integration", "ai-capabilities", "ai-temporal", "ai-models", "ai-vision", "ai-references", "ai-drone-evaluation-lab", "ai-feedback"];

const DEFAULT_CONNECTOR = {
  mode: "auto", ollama_enabled: false, ollama_base_url: "http://127.0.0.1:11434",
  ollama_model: "moondream:latest", ollama_timeout_seconds: 75, max_semantic_frames: 0, jpeg_quality: 78,
};

function SectionIntro({ number, title, children }) {
  return <div className="ai-section-intro"><span className="ai-step-number">{number}</span><div><h3>{title}</h3><p className="small muted">{children}</p></div></div>;
}

export default function Models() {
  const { data, error, loading, reload } = useLoad(api.models, [], { persist: true });
  const confirm = useConfirm();
  const toast = useToast();
  const [activeAISection, setActiveAISection] = useState("ai-overview");

  const [training, setTraining] = useState(null);
  const [trainingPipelineStatus, setTrainingPipelineStatus] = useState(null);
  const [trainingError, setTrainingError] = useState("");
  const [trainingBusy, setTrainingBusy] = useState(false);
  const [trainingProgress, setTrainingProgress] = useState(0);
  const [trainingForm, setTrainingForm] = useState({ location: "", area: "", notes: "" });
  const [trainingFile, setTrainingFile] = useState(null);
  const [referenceImports, setReferenceImports] = useState([]);
  const [referenceImportForm, setReferenceImportForm] = useState({ source_url: "", location: "", area: "", notes: "", max_videos: 0, rights_confirmed: false });
  const [referenceImportBusy, setReferenceImportBusy] = useState(false);
  const [referenceQualityLabels, setReferenceQualityLabels] = useState({});
  const [referenceQualityBusy, setReferenceQualityBusy] = useState({});
  const [annotationWorkspace, setAnnotationWorkspace] = useState({ frames: [], frame_count: 0, approved_count: 0 });
  const [annotations, setAnnotations] = useState([]);
  const [datasetVersions, setDatasetVersions] = useState({ versions: [], active_version_id: null });
  const [selectedAnnotationKey, setSelectedAnnotationKey] = useState("");
  const [annotationBoxes, setAnnotationBoxes] = useState([]);
  const [annotationClass, setAnnotationClass] = useState("car");
  const [annotationLocation, setAnnotationLocation] = useState("");
  const [annotationArea, setAnnotationArea] = useState("");
  const [annotationNotes, setAnnotationNotes] = useState("");
  const [annotationApproved, setAnnotationApproved] = useState(false);
  const [annotationBusy, setAnnotationBusy] = useState(false);
  const [datasetVersionName, setDatasetVersionName] = useState("Dataset drone v1");
  const [datasetVersionNotes, setDatasetVersionNotes] = useState("");
  const [yoloxTraining, setYoloxTraining] = useState({ running: false, jobs: [] });
  const [yoloxTrainingBusy, setYoloxTrainingBusy] = useState(false);
  const [rtdetrTraining, setRtdetrTraining] = useState({ running: false, jobs: [] });
  const [rtdetrTrainingBusy, setRtdetrTrainingBusy] = useState(false);
  const [yoloxEpochs, setYoloxEpochs] = useState(30);
  const [yoloxBatchSize, setYoloxBatchSize] = useState(4);
  const [droneEvaluation, setDroneEvaluation] = useState({ runs: [], baselines: {} });
  const [droneEvaluationBusy, setDroneEvaluationBusy] = useState(false);

  const [shotQuality, setShotQuality] = useState(null);
  const [shotQualityFile, setShotQualityFile] = useState(null);
  const [shotQualityLabel, setShotQualityLabel] = useState("good");
  const [shotQualityReason, setShotQualityReason] = useState("obstructed");
  const [shotQualityPoint, setShotQualityPoint] = useState("");
  const [shotQualityNotes, setShotQualityNotes] = useState("");
  const [shotQualityBusy, setShotQualityBusy] = useState(false);
  const [shotQualityProgress, setShotQualityProgress] = useState(0);
  const [shotQualityStatus, setShotQualityStatus] = useState(null);
  const [shotQualityTrainBusy, setShotQualityTrainBusy] = useState(false);
  const [shotQualityAllowCpu, setShotQualityAllowCpu] = useState(true);
  const [shotQualityEpochs, setShotQualityEpochs] = useState(20);
  const [shotQualityArchitecture, setShotQualityArchitecture] = useState("cnn_gru");
  const [shotQualityBatchSize, setShotQualityBatchSize] = useState(2);

  const [connectors, setConnectors] = useState(null);
  const [connectorForm, setConnectorForm] = useState(DEFAULT_CONNECTOR);
  const [connectorMessage, setConnectorMessage] = useState(null);
  const [connectorBusy, setConnectorBusy] = useState(false);

  const [modelForm, setModelForm] = useState({
    name: "Model ONNX Kustom", path: "", conf: 0.3, validated: false,
    class_names: "", slice_small_objects: true, input_size:640, runtime:"auto", output_layout:"raw_xywh", preprocessing:"letterbox", selection:"primary", approved:false, slice_size:960, max_tiles:8,
  });
  const [modelFile, setModelFile] = useState(null);
  const [modelBusy, setModelBusy] = useState(false);
  const [modelProgress, setModelProgress] = useState(0);
  const [modelMessage, setModelMessage] = useState(null);

  const d = data || {};
  const detectorStatus = d.active_detector?.bootstrap || {};
  const productionPolicy = detectorStatus.production_detector_policy || {};
  const selectedProductionDetector = productionPolicy.selected || null;
  const yoloxReady = !!detectorStatus.yolox_s?.ready;
  const rtdetrReady = !!detectorStatus.rtdetrv4_s?.ready;
  const yoloxActive = selectedProductionDetector === "opencv_zoo_yolox_s" && yoloxReady;
  const rtdetrActive = selectedProductionDetector === "libre_rtdetrv4_s_coco" && rtdetrReady;
  const temporalVideo = d.model_suite?.video_temporal || {};
  const selectedAnnotationFrame = annotationWorkspace.frames?.find((frame) => `${frame.job_id}|${frame.video_id}|${frame.frame_filename}` === selectedAnnotationKey) || null;
  const loadTraining = async () => {
    try { setTraining(await api.trainingSummary()); setTrainingError(""); }
    catch (e) { setTrainingError(e.message || String(e)); }
  };
  const loadTrainingPipelineStatus = async () => {
    try { setTrainingPipelineStatus(await api.trainingPipelineStatus()); }
    catch (e) { setTrainingError(e.message || String(e)); }
  };
  const loadReferenceImports = async () => {
    try { const result = await api.listReferenceImports(); setReferenceImports(result.jobs || []); }
    catch (e) { setTrainingError(e.message || String(e)); }
  };
  const loadMoreReferenceImportItems = async (job) => {
    try {
      const offset = (job.items || []).length;
      const result = await api.listReferenceImportItems(job.job_id, offset, 200);
      setReferenceImports((current) => current.map((row) => row.job_id === job.job_id
        ? { ...row, items: [...(row.items || []), ...(result.items || [])], item_count: result.total,
            items_truncated: Boolean(result.has_more) }
        : row));
    } catch (e) { setTrainingError(e.message || String(e)); }
  };
  const loadAnnotationWorkspace = async () => {
    try {
      const [workspace, annotationResult, versionResult] = await Promise.all([
        api.annotationWorkspace(), api.listAnnotations(), api.listDatasetVersions(),
      ]);
      setAnnotationWorkspace(workspace || { frames: [] });
      setAnnotations(annotationResult.annotations || []);
      setDatasetVersions(versionResult || { versions: [], active_version_id: null });
      if (!selectedAnnotationKey && workspace?.frames?.length) {
        const first = workspace.frames[0];
        setSelectedAnnotationKey(`${first.job_id}|${first.video_id}|${first.frame_filename}`);
      }
    } catch (e) { setTrainingError(e.message || String(e)); }
  };
  const loadYoloxTraining = async () => {
    try { setYoloxTraining(await api.yoloxTrainingStatus()); }
    catch (e) { setTrainingError(e.message || String(e)); }
  };
  const loadRTDETRv4Training = async () => {
    try { setRtdetrTraining(await api.rtdetrv4TrainingStatus()); }
    catch (e) { setTrainingError(e.message || String(e)); }
  };
  const loadDroneEvaluation = async () => {
    try { setDroneEvaluation(await api.droneEvaluationRuns()); }
    catch (e) { setTrainingError(e.message || String(e)); }
  };
  const loadShotQuality = async () => {
    try { setShotQuality(await api.shotQualitySummary()); }
    catch (e) { setTrainingError(e.message || String(e)); }
  };
  const loadShotQualityStatus = async () => {
    try {
      const status = await api.shotQualityTrainingStatus();
      setShotQualityStatus(status);
      if (status.model) setShotQuality((current) => current ? { ...current, model: status.model } : current);
    } catch (e) { /* Keep the main Models page usable if the optional trainer is unavailable. */ }
  };
  const loadConnectors = async () => {
    try {
      const response = await api.aiConnectors();
      setConnectors(response);
      setConnectorForm((current) => ({ ...DEFAULT_CONNECTOR, ...current, ...(response.config || {}) }));
    } catch (e) {
      setConnectorMessage({ tone: "err", text: `Status konektor tidak dapat dibaca: ${e.message || e}` });
    }
  };
  const loadedSections = useRef(new Set());
  const refreshPage = async () => {
    await reload();
    await loadTrainingPipelineStatus();
    if (loadedSections.current.has("ai-references")) {
      await loadReferenceImports();
      await loadTraining();
      await loadAnnotationWorkspace();
      await loadYoloxTraining();
      await loadRTDETRv4Training();
    }
    if (loadedSections.current.has("ai-drone-evaluation-lab")) await loadDroneEvaluation();
    if (loadedSections.current.has("ai-feedback")) {
      await loadShotQuality();
      await loadShotQualityStatus();
    }
  };

  // Only the lightweight catalogue/pipeline snapshot is loaded on navigation.
  // Annotation frames, dataset history and training job logs are loaded when
  // their sections are first opened, not on every AI Studio entry.
  useEffect(() => { void loadTrainingPipelineStatus(); }, []);
  useEffect(() => {
    if (!data?.ai_connectors) return;
    setConnectors(data.ai_connectors);
    setConnectorForm((current) => ({ ...DEFAULT_CONNECTOR, ...current, ...(data.ai_connectors.config || {}) }));
  }, [data?.ai_connectors]);
  useEffect(() => {
    if (activeAISection === "ai-references" && !loadedSections.current.has("ai-references")) {
      loadedSections.current.add("ai-references");
      void (async () => {
        await loadReferenceImports();
        await loadTraining();
        await loadAnnotationWorkspace();
        await loadYoloxTraining();
        await loadRTDETRv4Training();
      })();
    } else if (activeAISection === "ai-drone-evaluation-lab" && !loadedSections.current.has("ai-drone-evaluation-lab")) {
      loadedSections.current.add("ai-drone-evaluation-lab");
      void loadDroneEvaluation();
    } else if (activeAISection === "ai-feedback" && !loadedSections.current.has("ai-feedback")) {
      loadedSections.current.add("ai-feedback");
      void loadShotQuality();
      void loadShotQualityStatus();
    }
  }, [activeAISection]);
  useEffect(() => {
    if (typeof window === "undefined" || typeof window.IntersectionObserver !== "function") return undefined;
    const targets = AI_SECTION_IDS.map((id) => document.getElementById(id)).filter(Boolean);
    if (!targets.length) return undefined;
    const observer = new IntersectionObserver((entries) => {
      const visible = entries.filter((entry) => entry.isIntersecting)
        .sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top);
      if (visible[0]?.target?.id) setActiveAISection(visible[0].target.id);
    }, { root: null, rootMargin: "-118px 0px -66% 0px", threshold: [0, 0.08, 0.2, 0.4] });
    targets.forEach((target) => observer.observe(target));
    return () => observer.disconnect();
  }, [loading, Boolean(data)]);
  useEffect(() => {
    const active = referenceImports.some((job) => ["queued", "running", "waiting_for_capacity"].includes(job.status));
    if (!active) return undefined;
    const onVisibility = () => { void loadReferenceImports(); };
    const timer = window.setInterval(() => { void loadReferenceImports(); }, 60000);
    document.addEventListener('visibilitychange', onVisibility);window.addEventListener('focus',onVisibility);window.addEventListener('pageshow',onVisibility);window.addEventListener('online',onVisibility);
    return () => { window.clearInterval(timer); document.removeEventListener('visibilitychange', onVisibility);window.removeEventListener('focus',onVisibility);window.removeEventListener('pageshow',onVisibility);window.removeEventListener('online',onVisibility); };
  }, [referenceImports]);
  useEffect(() => {
    const active = (droneEvaluation.runs || []).some((run) => ["queued", "running"].includes(run.status));
    if (!active) return undefined;
    const onVisibility = () => { void loadDroneEvaluation(); };
    const timer = window.setInterval(() => { void loadDroneEvaluation(); }, 60000);
    document.addEventListener('visibilitychange', onVisibility);window.addEventListener('focus',onVisibility);window.addEventListener('pageshow',onVisibility);window.addEventListener('online',onVisibility);
    return () => { window.clearInterval(timer); document.removeEventListener('visibilitychange', onVisibility);window.removeEventListener('focus',onVisibility);window.removeEventListener('pageshow',onVisibility);window.removeEventListener('online',onVisibility); };
  }, [droneEvaluation.runs]);
  useEffect(() => {
    if (!selectedAnnotationFrame) return;
    const current = annotations.find((row) => row.job_id === selectedAnnotationFrame.job_id &&
      row.video_id === selectedAnnotationFrame.video_id && row.frame_filename === selectedAnnotationFrame.frame_filename);
    setAnnotationBoxes(current?.boxes || []);
    setAnnotationLocation(current?.location || selectedAnnotationFrame.location || "");
    setAnnotationArea(current?.area || selectedAnnotationFrame.area || "");
    setAnnotationNotes(current?.notes || "");
    setAnnotationApproved(current?.status === "approved");
  }, [selectedAnnotationKey, annotationWorkspace.frames, annotations]);
  useEffect(() => {
    if (!yoloxTraining?.running) return undefined;
    const onVisibility = () => { void loadYoloxTraining(); };
    const timer = window.setInterval(() => { void loadYoloxTraining(); }, 60000);
    document.addEventListener('visibilitychange', onVisibility);window.addEventListener('focus',onVisibility);window.addEventListener('pageshow',onVisibility);window.addEventListener('online',onVisibility);
    return () => { window.clearInterval(timer); document.removeEventListener('visibilitychange', onVisibility);window.removeEventListener('focus',onVisibility);window.removeEventListener('pageshow',onVisibility);window.removeEventListener('online',onVisibility); };
  }, [yoloxTraining?.running]);
  useEffect(() => {
    if (!rtdetrTraining?.running) return undefined;
    const onVisibility = () => { void loadRTDETRv4Training(); };
    const timer = window.setInterval(() => { void loadRTDETRv4Training(); }, 60000);
    document.addEventListener('visibilitychange', onVisibility);window.addEventListener('focus',onVisibility);window.addEventListener('pageshow',onVisibility);window.addEventListener('online',onVisibility);
    return () => { window.clearInterval(timer); document.removeEventListener('visibilitychange', onVisibility);window.removeEventListener('focus',onVisibility);window.removeEventListener('pageshow',onVisibility);window.removeEventListener('online',onVisibility); };
  }, [rtdetrTraining?.running]);
  useEffect(() => {
    if (!shotQualityStatus?.running) return undefined;
    const onVisibility = () => { void loadShotQualityStatus(); };
    const timer = window.setInterval(() => { void loadShotQualityStatus(); }, 60000);
    document.addEventListener('visibilitychange', onVisibility);window.addEventListener('focus',onVisibility);window.addEventListener('pageshow',onVisibility);window.addEventListener('online',onVisibility);
    return () => { window.clearInterval(timer); document.removeEventListener('visibilitychange', onVisibility);window.removeEventListener('focus',onVisibility);window.removeEventListener('pageshow',onVisibility);window.removeEventListener('online',onVisibility); };
  }, [shotQualityStatus?.running]);


  const scrollToAISection = (sectionId) => {
    const target = document.getElementById(sectionId);
    if (!target) { toast(`Bagian ${sectionId.replace("ai-", "")} belum tersedia pada halaman ini.`, "warn"); return; }
    setActiveAISection(sectionId);
    target.setAttribute("tabindex", "-1");
    target.scrollIntoView({ behavior: window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" });
    window.setTimeout(() => target.focus({ preventScroll: true }), 0);
  };

  const uploadTraining = async () => {
    if (!trainingFile || !trainingForm.location.trim()) {
      setTrainingError("Pilih satu foto/video dan isi lokasi induk terlebih dahulu."); return;
    }
    const body = new FormData();
    body.append("file", trainingFile);
    body.append("location", trainingForm.location.trim());
    body.append("area", trainingForm.area.trim());
    body.append("example_type", "place");
    body.append("notes", trainingForm.notes.trim());
    setTrainingBusy(true); setTrainingProgress(0); setTrainingError("");
    try {
      await api.uploadTrainingExample(body, (progress) => setTrainingProgress(Math.round(progress * 100)));
      setTrainingFile(null);
      const picker = document.getElementById("training-example-file");
      if (picker) picker.value = "";
      setTrainingForm((v) => ({ ...v, notes: "" }));
      await loadTraining();
      toast("Referensi lokasi berhasil disimpan.", "ok");
    } catch (e) { setTrainingError(e.message || String(e)); }
    finally { setTrainingBusy(false); }
  };

  const retryReferenceImport = async (jobId) => {
    setReferenceImportBusy(true);
    try {
      const result = await api.retryReferenceImport(jobId);
      toast(result.message || "Pekerjaan training diantrekan ulang.", "ok");
      await loadReferenceImports();
    } catch (e) { setTrainingError(e.message || String(e)); }
    finally { setReferenceImportBusy(false); }
  };

  const startReferenceImport = async () => {
    if (!referenceImportForm.source_url.trim() || !referenceImportForm.location.trim() || !referenceImportForm.rights_confirmed) {
      setTrainingError("Masukkan URL dan lokasi induk, lalu konfirmasi hak penggunaan video."); return;
    }
    setReferenceImportBusy(true); setTrainingError("");
    try {
      const result = await api.createReferenceImport({ ...referenceImportForm, max_videos: Number(referenceImportForm.max_videos) });
      setReferenceImportForm((v) => ({ ...v, source_url: "", notes: "" }));
      await loadReferenceImports();
      toast(result.message || "Import referensi masuk antrean.", "ok");
    } catch (e) { setTrainingError(e.message || String(e)); }
    finally { setReferenceImportBusy(false); }
  };

  const reviewImportedReference = async (job, item, accept) => {
    try {
      const response = await api.reviewReferenceImportItem(job.job_id, item.video_id, {
        accept, location: job.location, area: job.area || "", notes: job.notes || "",
      });
      await Promise.all([loadReferenceImports(), loadTraining()]);
      toast(response.message || (accept ? "Referensi disetujui." : "Video ditolak."), "ok");
    } catch (e) { setTrainingError(e.message || String(e)); }
  };

  const labelImportedReferenceForQuality = async (job, item) => {
    const key = `${job.job_id}:${item.video_id}`;
    const label = referenceQualityLabels[key] || "good";
    setReferenceQualityBusy((v) => ({ ...v, [key]: true }));
    setTrainingError("");
    try {
      const result = await api.labelReferenceShotQuality(job.job_id, item.video_id, {
        label, reason: label === "bad" ? "other" : "good_reference",
        notes: job.notes || "Label kualitas diberikan operator dari video training reference.",
      });
      await Promise.all([loadReferenceImports(), loadShotQuality(), loadShotQualityStatus()]);
      toast(result.message || "Video ditambahkan ke dataset kualitas.", "ok");
    } catch (e) { setTrainingError(e.message || String(e)); }
    finally { setReferenceQualityBusy((v) => ({ ...v, [key]: false })); }
  };

  const autoLabelSelectedFrame = async () => {
    if (!selectedAnnotationFrame) return;
    setAnnotationBusy(true); setTrainingError("");
    try {
      const result = await api.autoLabelAnnotation({ job_id: selectedAnnotationFrame.job_id,
        video_id: selectedAnnotationFrame.video_id, frame_filename: selectedAnnotationFrame.frame_filename,
        confidence_threshold: 0.20 });
      setAnnotationBoxes(result.annotation?.boxes || []);
      setAnnotationApproved(false);
      setAnnotationNotes(result.annotation?.notes || "Usulan AI; periksa sebelum disetujui.");
      await loadAnnotationWorkspace();
      toast(`${result.detections || 0} bounding box usulan AI dibuat sebagai draft.`, "ok");
    } catch (e) { setTrainingError(e.message || String(e)); }
    finally { setAnnotationBusy(false); }
  };
  const startDroneEvaluation = async (versionId) => {
    setDroneEvaluationBusy(true); setTrainingError("");
    try {
      const result = await api.startDroneEvaluation(versionId);
      toast(result.message || `Evaluasi held-out dimulai (${result.run_id}).`, "ok");
      await loadDroneEvaluation();
    } catch (e) { setTrainingError(e.message || String(e)); }
    finally { setDroneEvaluationBusy(false); }
  };
  const setDroneEvaluationBaseline = async (runId) => {
    const accepted = await confirm({
      title: "Tetapkan baseline kualitas model?",
      message: "Run ini akan menjadi pembanding otomatis untuk evaluasi dan promosi model berikutnya pada versi dataset yang sama.",
      confirmText: "Tetapkan baseline", danger: false,
    });
    if (!accepted) return;
    try {
      const result = await api.setDroneEvaluationBaseline(runId);
      toast(result.message || "Baseline kualitas ditetapkan.", "ok");
      await loadDroneEvaluation();
    } catch (e) { setTrainingError(e.message || String(e)); }
  };

  const startYoloxFineTune = async (versionId) => {
    setYoloxTrainingBusy(true); setTrainingError("");
    try {
      const result = await api.startYoloxTraining(versionId, { epochs: yoloxEpochs, batch_size: yoloxBatchSize, workers: 2 });
      toast(result.message || `Training YOLOX dimulai (${result.job_id || "job baru"}).`, "ok");
      await loadYoloxTraining();
    } catch (e) { setTrainingError(e.message || String(e)); }
    finally { setYoloxTrainingBusy(false); }
  };

  const startRTDETRv4FineTune = async (versionId) => {
    setRtdetrTrainingBusy(true); setTrainingError("");
    try {
      const result = await api.startRTDETRv4Training(versionId, { epochs: 58, batch_size: 2, workers: 2 });
      toast(result.message || `Fine-tuning RT-DETRv4-S dimulai (${result.job_id || "job baru"}).`, "ok");
      await loadRTDETRv4Training();
    } catch (e) { setTrainingError(e.message || String(e)); }
    finally { setRtdetrTrainingBusy(false); }
  };
  const registerYoloxCandidate = async (job, enable = false) => {
    const accepted = await confirm({
      title: enable ? "Aktifkan model YOLOX hasil training?" : "Daftarkan model YOLOX sebagai kandidat?",
      danger: enable,
      confirmText: enable ? "Daftarkan dan aktifkan" : "Daftarkan nonaktif",
      message: enable
        ? "Model akan menggantikan detektor aktif. Pastikan precision, recall, mAP, kelas, dan video uji sudah diperiksa. Kamu dapat menonaktifkannya kembali dari AI Studio."
        : "Model disimpan di registri sebagai kandidat nonaktif dan tidak mengubah detektor produksi."
    });
    if (!accepted) return;
    try {
      const result = await api.promoteYoloxModel(job.job_id, { confirmation: "TINJAU DAN DAFTARKAN MODEL", enable });
      toast(result.message || "Model didaftarkan.", "ok");
      await Promise.all([loadYoloxTraining(), reload()]);
    } catch (e) { setTrainingError(e.message || String(e)); }
  };
  const saveFrameAnnotation = async () => {
    if (!selectedAnnotationFrame) return;
    if (annotationApproved && !annotationBoxes.length) {
      setTrainingError("Anotasi yang disetujui harus memiliki minimal satu bounding box."); return;
    }
    setAnnotationBusy(true); setTrainingError("");
    try {
      await api.saveAnnotation({
        job_id: selectedAnnotationFrame.job_id, video_id: selectedAnnotationFrame.video_id,
        frame_filename: selectedAnnotationFrame.frame_filename,
        timestamp_seconds: selectedAnnotationFrame.timestamp_seconds,
        location: annotationLocation, area: annotationArea, notes: annotationNotes,
        boxes: annotationBoxes, status: annotationApproved ? "approved" : "draft",
      });
      await loadAnnotationWorkspace();
      toast("Anotasi frame tersimpan.", "ok");
    } catch (e) { setTrainingError(e.message || String(e)); }
    finally { setAnnotationBusy(false); }
  };

  const createDatasetSnapshot = async () => {
    setAnnotationBusy(true); setTrainingError("");
    try {
      const result = await api.createDatasetVersion({ name: datasetVersionName, notes: datasetVersionNotes });
      setDatasetVersionNotes("");
      await loadAnnotationWorkspace();
      toast(`Dataset ${result.version_id} berhasil dibuat.`, "ok");
    } catch (e) { setTrainingError(e.message || String(e)); }
    finally { setAnnotationBusy(false); }
  };

  const activateDatasetSnapshot = async (versionId) => {
    setAnnotationBusy(true);
    try {
      const result = await api.activateDatasetVersion(versionId);
      await loadAnnotationWorkspace();
      toast(result.message || "Versi dataset diaktifkan.", "ok");
    } catch (e) { setTrainingError(e.message || String(e)); }
    finally { setAnnotationBusy(false); }
  };

  const uploadShotQuality = async () => {
    if (!shotQualityFile) return;
    const body = new FormData();
    body.append("file", shotQualityFile);
    body.append("label", shotQualityLabel);
    body.append("reason", shotQualityLabel === "bad" ? shotQualityReason : "good_reference");
    body.append("point", shotQualityPoint.trim());
    body.append("notes", shotQualityNotes.trim());
    setShotQualityBusy(true); setShotQualityProgress(0); setTrainingError("");
    try {
      const result = await api.uploadShotQualityExample(body, (progress) => setShotQualityProgress(Math.round(progress * 100)));
      setShotQuality(result.summary || await api.shotQualitySummary());
      setShotQualityFile(null); setShotQualityNotes("");
      const picker = document.getElementById("shot-quality-file");
      if (picker) picker.value = "";
      toast(result.auto_training_scheduled ? "Contoh tersimpan. Training AI otomatis masuk antrean." : (result.message || "Contoh kualitas tersimpan."), "ok");
    } catch (e) { setTrainingError(e.message || String(e)); }
    finally { setShotQualityBusy(false); }
  };

  const startShotQualityTraining = async () => {
    setShotQualityTrainBusy(true); setTrainingError("");
    try {
      const result = await api.startShotQualityTraining({
        epochs: shotQualityEpochs, batch_size: shotQualityBatchSize, sequence_length: 8,
        architecture: shotQualityArchitecture, device: "auto", allow_cpu: shotQualityAllowCpu,
      });
      toast(result.message || "Fine-tuning dimulai.", "ok");
      await loadShotQualityStatus();
    } catch (e) { setTrainingError(e.message || String(e)); }
    finally { setShotQualityTrainBusy(false); }
  };

  const saveConnector = async () => {
    setConnectorBusy(true); setConnectorMessage(null);
    try {
      const response = await api.updateAIConnectors({
        ...connectorForm,
        max_semantic_frames: Number(connectorForm.max_semantic_frames),
        ollama_timeout_seconds: Number(connectorForm.ollama_timeout_seconds),
      });
      setConnectors(response.status);
      setConnectorForm((v) => ({ ...v, ...(response.config || {}) }));
      setConnectorMessage({ tone: "ok", text: "Pengaturan berhasil disimpan. Tekan ‘Uji koneksi’ untuk memastikan Ollama dan model tersedia." });
    } catch (e) { setConnectorMessage({ tone: "err", text: e.message || String(e) }); }
    finally { setConnectorBusy(false); }
  };

  const testConnector = async () => {
    setConnectorBusy(true); setConnectorMessage(null);
    try {
      const response = await api.testAIConnector();
      setConnectorMessage({ tone: response.ok ? "ok" : "warn", text: response.message || "Tes konektor selesai." });
      await loadConnectors();
    } catch (e) { setConnectorMessage({ tone: "err", text: e.message || String(e) }); }
    finally { setConnectorBusy(false); }
  };

  const repairConnector = async () => {
    setConnectorBusy(true); setConnectorMessage(null);
    try {
      const response = await api.repairAIConnector();
      if (response.ok) {
        setConnectorForm((current) => ({ ...current, ...(response.config || {}), ollama_enabled: true }));
        setConnectorMessage({ tone: "ok", text: response.message });
      } else {
        setConnectorMessage({ tone: "warn", text: response.message || "Belum ditemukan model vision lokal." });
      }
      await loadConnectors();
    } catch (e) { setConnectorMessage({ tone: "err", text: e.message || String(e) }); }
    finally { setConnectorBusy(false); }
  };

  const registerModel = async () => {
    if (!modelFile && !modelForm.path.trim()) {
      setModelMessage({ tone: "warn", text: "Pilih file .onnx dari komputer atau masukkan path model yang sudah berada di komputer server." });
      return;
    }
    setModelBusy(true); setModelProgress(0); setModelMessage(null);
    try {
      let path = modelForm.path.trim();
      if (modelFile) {
        const body = new FormData(); body.append("file", modelFile, modelFile.name);
        const uploaded = await api.uploadModel(body, (progress) => setModelProgress(Math.round(progress * 100)));
        path = uploaded.path;
        setModelMessage({ tone: "info", text: `Parser ${uploaded.parser||"ONNX"} berhasil (${uploaded.size_mb} MB). Forward-test sebelum registrasi…` });
        setModelForm(v=>({...v,path:uploaded.path})); setModelFile(null); const input=document.getElementById("onnx-model-file"); if(input)input.value="";
      }
      await api.addModel({
        kind: "detector", name: modelForm.name.trim() || "Model YOLO Drone", path,
        enabled: modelForm.approved, validated: modelForm.validated,
        params: {
          license_acknowledged: modelForm.approved, license_basis: modelForm.approved ? "operator_declared" : "not_declared",
          conf: Number(modelForm.conf),
          class_names: modelForm.class_names.split(",").map((name) => name.trim()).filter(Boolean),
          slice_small_objects: modelForm.slice_small_objects,
          slice_size: Number(modelForm.slice_size), max_tiles: Number(modelForm.max_tiles), input_size: Number(modelForm.input_size), runtime: modelForm.runtime, output_layout:modelForm.output_layout, preprocessing:modelForm.preprocessing, selection:modelForm.selection,
        },
      });
      setModelFile(null);
      const picker = document.getElementById("onnx-model-file");
      if (picker) picker.value = "";
      setModelForm((v) => ({ ...v, path: "" }));
      setModelMessage({ tone: "ok", text: "Forward-test lulus dan model terdaftar. Aktivasi mengikuti pilihan izin operasional. Akurasi domain belum dibuktikan oleh forward-test." });
      await reload();
    } catch (e) { setModelMessage({ tone: "err", text: e.message || String(e) }); }
    finally { setModelBusy(false); }
  };

  const deleteReference = async (example) => {
    const accepted = await confirm({
      title: "Hapus referensi lokasi?", danger: true, confirmText: "Hapus permanen",
      message: `File “${example.filename}” dari lokasi “${example.location}” akan dihapus dari penyimpanan lokal. Tindakan ini tidak dapat dibatalkan.`,
    });
    if (!accepted) return;
    try { await api.deleteTrainingExample(example.id, "HAPUS CONTOH PERMANEN"); await loadTraining(); toast("Referensi dihapus.", "ok"); }
    catch (e) { setTrainingError(e.message || String(e)); }
  };

  const reindex = async () => {
    setTrainingBusy(true); setTrainingError("");
    try {
      const result = await api.reindexTraining(); await loadTraining();
      setTrainingError(`Indeks diperiksa: ${result.reindexed || 0} baru, ${result.skipped_cached || 0} sudah terindeks.`);
    } catch (e) { setTrainingError(e.message || String(e)); }
    finally { setTrainingBusy(false); }
  };

  const exportReference = async () => {
    try {
      const result = await api.exportReferenceDataset();
      setTrainingError(`Dataset referensi diekspor: ${result.records} baris → ${result.file}. ${result.note || ""}`);
    } catch (e) { setTrainingError(e.message || String(e)); }
  };

  const exportFeedback = async () => {
    try {
      const result = await api.exportDataset();
      toast(`Dataset diekspor: ${result.records} rekaman → ${result.file}`, "ok");
    } catch (e) { toast(e.message || String(e), "err"); }
  };

  const toggleModel = async (model) => {
    if (!model.enabled && !await confirm({title:"Aktifkan detektor?",message:"Pastikan izin model dan dataset telah ditinjau dan akurasi pada video drone telah diperiksa. Forward-test bukan validasi akurasi.",confirmText:"Aktifkan"})) return;
    try {
      await api.updateModel(model.id, { enabled: !model.enabled, ...(!model.enabled ? {params:{...(model.params||{}),license_acknowledged:true,license_basis:"operator_declared"}} : {}) });
      await reload();
      toast(model.enabled ? "Detektor dinonaktifkan." : "Detektor diaktifkan.", "ok");
    } catch (e) { toast(e.message || String(e), "err"); }
  };

  return (
    <div className="page ai-model-page">
      <header className="page-head">
        <div>
          <h1>AI Studio</h1>
          <p className="muted">Pusat pengelolaan RT-DETRv4-S ONNX sebagai detector utama dan YOLOX-S sebagai fallback, deteksi lintas pencahayaan, konektor Vision lokal opsional, referensi lokasi, evaluasi operator, dan model ONNX khusus.</p>
        </div>
        <div className="row wrap">
          <a className="btn" href="/sources-static/manual-rev16.html#onnx" target="_blank" rel="noreferrer">Buka panduan AI / ONNX</a>
          <button className="btn" onClick={refreshPage}>Perbarui status</button>
        </div>
      </header>

      <ErrorBox error={error} onRetry={reload} />
      {loading && !data && <p className="small muted" role="status">Memuat snapshot AI Studio; halaman tetap dapat digunakan sementara status dilengkapi.</p>}
      <nav className="ai-anchor-nav" aria-label="Bagian AI Studio">
        {[ ["ai-overview", "Ringkasan"], ["ai-pipeline-integration", "Integrasi Pipeline"], ["ai-capabilities", "Kapabilitas"], ["ai-temporal", "Video temporal"],
          ["ai-models", "Model ONNX"], ["ai-vision", "Vision lokal"], ["ai-references", "Referensi"],
          ["ai-feedback", "Feedback"] ].map(([id, label]) =>
            <button type="button" key={id} aria-controls={id} aria-current={activeAISection === id ? "location" : undefined} className={activeAISection === id ? "is-current" : ""} onClick={() => scrollToAISection(id)}>{label}</button>)}
      </nav>

      <Card id="ai-overview" title="Ringkasan: apa yang aktif sekarang?">
        <div className="ai-status-grid">
          <div className="ai-status-item"><Tag tone="ok">Aktif tanpa model</Tag><b>OpenCV Visual Engine</b><span>Blur, ketajaman, exposure, gerak, kestabilan, dan kemiripan frame.</span></div>
          <div className="ai-status-item"><Tag tone={yoloxActive || rtdetrActive ? "ok" : "info"}>{rtdetrActive ? "RT-DETRv4-S utama aktif" : yoloxActive ? "YOLOX-S fallback aktif" : ({ready:"Model siap; pilihan produksi belum terkonfirmasi",downloading:"Menyiapkan detector",validating:"Memvalidasi model",waiting_runtime:"Menunggu ONNX Runtime CPU",downloading_or_validating:"Mengunduh & memvalidasi",loading_model:"Self-test model",queued:"Antrean pemasangan",failed:"Fallback / retry otomatis"}[detectorStatus.state] || "Menunggu detector")}</Tag><b>Deteksi objek</b><span>{d.active_detector?.available ? `${d.active_detector.name} · ${rtdetrActive ? "detector utama profil CPU 16 GB" : yoloxActive ? "fallback tervalidasi" : "runtime tersedia; peran produksi menunggu"}` : "RT-DETRv4-S ONNX adalah detector utama profil CPU 16 GB; YOLOX-S OpenCV Zoo tetap tersedia sebagai fallback tanpa login/API key."}</span><span className="small muted">YOLOX-S: {detectorStatus.yolox_s?.state || "menunggu"} · RT-DETRv4-S: {detectorStatus.rtdetrv4_s?.state || "menunggu startup"} · detector terpilih: {selectedProductionDetector || "belum siap"}</span></div>
          <div className="ai-status-item"><Tag tone={connectors?.ollama?.selected_model_available && connectors?.ollama?.selected_model_vision ? "ok" : connectors?.ollama?.available ? "warn" : "muted"}>{connectors?.ollama?.selected_model_available && connectors?.ollama?.selected_model_vision ? "Siap · lokal" : connectors?.ollama?.available ? "Server aktif · model vision belum siap" : "Belum terdeteksi"}</Tag><b>Ollama Vision lokal</b><span>{connectors?.ollama?.selected_model_vision ? `Model ${connectors.ollama.selected_model} terdeteksi dan otomatis dipilih untuk review semantik saat Trimmer berjalan.` : "Fitur opsional lokal tanpa login/API key. Provisioner mencoba memasang Ollama dan Moondream di background ketika RAM, CPU, disk, dan jaringan mencukupi; hasil wajib lulus self-test."}</span></div>
        </div>
        {d.model_files?.length > 0 && <p className="small muted">File ONNX di folder model: {d.model_files.map((f) => `${f.name} (${f.size_mb} MB)`).join(" · ")}</p>}
        <Notice tone="info" title="Analisis lintas kondisi pencahayaan">Sebelum inferensi, sistem mengukur luminance, persentil gelap/terang, dan kontras. Frame malam/senja yang masih terbaca mendapat gamma + CLAHE pada salinan inferensi; frame sangat gelap atau hampir tanpa detail ditandai tidak layak untuk deteksi agar tidak menghasilkan hitungan palsu. File asli tidak diubah. Cuaca hujan/kabut belum dapat dipastikan hanya dari luminance; perlu model cuaca khusus dan dataset berlabel.</Notice>
        {d.heuristic_mode && <Notice tone="info" title="Model deteksi sedang disiapkan di latar belakang">Bootstrap RT-DETRv4-S ONNX dimulai sebagai detector utama pada profil CPU 16 GB; YOLOX-S OpenCV Zoo tetap disiapkan sebagai fallback otomatis. NanoDet hanya opsional. Jika komputer offline atau koneksi ditolak, status pemasangan ditampilkan dan dicoba kembali secara terbatas saat startup berikutnya.</Notice>}
        
      </Card>

      <Card id="ai-pipeline-integration" title="Integrasi pipeline — status runtime nyata">
        <p className="small muted">Status ini berasal dari registri model, runtime, antrean, dan hasil self-test backend; bukan hanya daftar fitur yang tersedia di source code.</p>
        <div className="ai-status-grid">
          <div className="ai-status-item"><Tag tone={trainingPipelineStatus?.detector?.ready ? "ok" : "warn"}>{trainingPipelineStatus?.detector?.ready ? "Detektor siap" : "Menunggu / fallback"}</Tag><b>Shared object detector</b><span>{trainingPipelineStatus?.detector?.name || "Status belum tersedia"}</span><span className="small muted">Dipakai bersama oleh Trimmer, AI Analysis, dan Transport Intelligence.</span></div>
          <div className="ai-status-item"><Tag tone={trainingPipelineStatus?.trained_shot_quality?.auto_cut_ready ? "ok" : trainingPipelineStatus?.trained_shot_quality?.available ? "warn" : "muted"}>{trainingPipelineStatus?.trained_shot_quality?.auto_cut_ready ? "Lolos validasi" : trainingPipelineStatus?.trained_shot_quality?.available ? "Review only" : "Belum terlatih"}</Tag><b>Temporal shot-quality model</b><span>{trainingPipelineStatus?.trained_shot_quality?.architecture || "CNN-GRU menunggu data berlabel"}</span><span className="small muted">Trimmer: scoring kandidat · AI Analysis/Transport: quality pass advisory.</span></div>
          <div className="ai-status-item"><Tag tone="ok">Terpisah</Tag><b>YouTube Training intake</b><span>{trainingPipelineStatus?.training_reference?.jobs ?? 0} pekerjaan · {trainingPipelineStatus?.training_reference?.items ?? 0} item</span><span className="small muted">Tidak mengubah daftar sumber produksi dan tidak otomatis mengubah bobot neural network; video harus direview dan dianotasi.</span></div>
          <div className="ai-status-item"><Tag tone={trainingPipelineStatus?.baseline_ml?.status === "classical_cv_active_not_trained_ml" ? "ok" : "warn"}>{trainingPipelineStatus?.baseline_ml?.status || "Status belum tersedia"}</Tag><b>Baseline Classical CV — bukan ML terlatih</b><span>{(trainingPipelineStatus?.baseline_ml?.components || []).join(" · ") || "OpenCV + tracker lokal"}</span><span className="small muted">{trainingPipelineStatus?.baseline_ml?.limitations || "ID objek bersifat lokal per video."}</span></div>
          <div className="ai-status-item"><Tag tone={trainingPipelineStatus?.baseline_deep_learning?.status === "active" ? "ok" : "warn"}>{trainingPipelineStatus?.baseline_deep_learning?.status || "Menunggu bootstrap"}</Tag><b>Baseline Deep Learning</b><span>{trainingPipelineStatus?.baseline_deep_learning?.model || "YOLOX-S COCO / RT-DETRv4-S COCO ONNX"}</span><span className="small muted">{trainingPipelineStatus?.baseline_deep_learning?.automatic_install || "Checkpoint publik; perlu validasi runtime."}</span></div>
        </div>
        {trainingPipelineStatus?.detector?.registered_custom_detectors?.length > 0 && <p className="small muted">Model detektor custom aktif: {trainingPipelineStatus.detector.registered_custom_detectors.map((m) => `${m.name || m.id} (${m.file_available ? "file tersedia" : "file hilang"})`).join(" · ")}</p>}
        {trainingPipelineStatus?.model_inventory?.length > 0 && <div className="table-scroll"><table className="table table-compact"><thead><tr><th>Model</th><th>Status aktual</th><th>Peran</th></tr></thead><tbody>{trainingPipelineStatus.model_inventory.map((model) => <tr key={model.id}><td><b>{model.id}</b></td><td><Tag tone={model.status === "active" ? "ok" : model.status === "not_integrated" || model.status === "disabled_by_policy" || model.status === "not_installed_or_routed" ? "muted" : "warn"}>{model.status}</Tag></td><td>{model.role}</td></tr>)}</tbody></table></div>}
        {trainingPipelineStatus?.module_integrations && <details className="ai-advanced"><summary>Status integrasi seluruh modul</summary><div className="table-scroll"><table className="table table-compact"><thead><tr><th>Modul</th><th>Status</th><th>Peran</th></tr></thead><tbody>{Object.entries(trainingPipelineStatus.module_integrations).map(([key, item]) => <tr key={key}><td><b>{key}</b></td><td>{item.status}</td><td>{item.role || `Queue ${item.queue ?? 0} · processing ${item.processing ?? 0}`}</td></tr>)}</tbody></table></div></details>}
        {trainingPipelineStatus?.technology_stack?.length > 0 && <details className="ai-advanced"><summary>Framework, library, dan runtime</summary><div className="table-scroll"><table className="table table-compact"><thead><tr><th>Teknologi</th><th>Status</th><th>Penggunaan</th></tr></thead><tbody>{trainingPipelineStatus.technology_stack.map((item) => <tr key={item.name}><td><b>{item.name}</b></td><td>{item.status}</td><td>{item.role}</td></tr>)}</tbody></table></div></details>}
        {trainingPipelineStatus?.yolox_finetuning?.latest_job && <Notice tone={trainingPipelineStatus.yolox_finetuning.latest_job.auto_promotion_status === "auto_promoted" ? "ok" : trainingPipelineStatus.yolox_finetuning.running ? "info" : "warn"} title={`YOLOX training: ${trainingPipelineStatus.yolox_finetuning.latest_job.stage || trainingPipelineStatus.yolox_finetuning.latest_job.status}`}>
          {trainingPipelineStatus.yolox_finetuning.latest_job.auto_promotion_message || trainingPipelineStatus.yolox_finetuning.latest_job.error || trainingPipelineStatus.yolox_finetuning.latest_job.auto_promotion_status || "Training job tersimpan."}
        </Notice>}
        <p className="small muted">Fine-tuning YOLOX: {trainingPipelineStatus?.yolox_finetuning?.reason || "Menunggu dataset anotasi terverifikasi."} Training dari video YouTube tanpa anotasi bounding box tidak dijalankan sebagai ground truth.</p>
        {trainingPipelineStatus?.automatic_training_policy && <Notice tone="info" title="Kebijakan training otomatis yang aman">{trainingPipelineStatus.automatic_training_policy.shot_quality} {trainingPipelineStatus.automatic_training_policy.object_detector} {trainingPipelineStatus.automatic_training_policy.unlabelled_youtube}</Notice>}
      </Card>

      <Card id="ai-temporal" title="Model pretrained visual & video temporal">
        <Notice tone={temporalVideo.available ? "ok" : temporalVideo.state === "failed_fallback_active" ? "warn" : "info"} title={`S3D temporal: ${temporalVideo.state || "menunggu status"}`}>
          S3D Kinetics-400 memberi konteks gerak umum secara advisory, tidak menolak footage dan tidak mengaktifkan auto-cut. Runtime Torch/TorchVision CPU dipasang di folder pendek LocalAppData untuk menghindari batas panjang path Windows. {temporalVideo.error || temporalVideo.message || "OpenCV tetap aktif selama RT-DETRv4-S/YOLOX-S diunduh."}
        </Notice>
        <p className="small muted">MobileNetV3: {d.model_suite?.pretrained_visual?.state || "menunggu status"} · Torch {d.model_suite?.pretrained_visual?.torch_version || "belum tersedia"} · Perangkat CPU. PyTorch dan TorchVision adalah paket open-source gratis (BSD-3-Clause), wheel CPU publik tanpa login/API key. Runtime ini opsional dan hanya diprovisikan setelah operator meminta Retry/provisioning atau training; tidak dipasang otomatis saat startup maupun analisis normal. Syarat provisioning: sedikitnya 3,5 GB RAM bebas dan 8 GB disk. Model memberi embedding/label scene ImageNet umum, bukan pengenal khusus drone.</p>
        <div className="row wrap"><button className="btn" onClick={async () => { try { await api.retryDetectorModels(); await refreshPage(); toast("Retry RT-DETRv4-S / YOLOX-S dimulai.", "ok"); } catch (e) { toast(e.message || String(e), "err"); } }}>Retry model deteksi (RT-DETRv4-S / YOLOX-S)</button><button className="btn" onClick={async () => { try { await api.retryPretrainedInstall(); await refreshPage(); toast("Retry MobileNet/Torch dimulai.", "ok"); } catch (e) { toast(e.message || String(e), "err"); } }}>Retry MobileNet / Torch</button><button className="btn" onClick={async () => { try { await api.retryTemporalVideoModels(); await refreshPage(); toast("Retry model temporal dimulai.", "ok"); } catch (e) { toast(e.message || String(e), "err"); } }}>Retry model temporal</button></div>
      </Card>

      <Card id="ai-capabilities" title="Kapabilitas AI — seluruh mesin analisis">
        <div className="ai-step-list">
          <SectionIntro number="1" title="OpenCV: pemeriksaan visual dasar">Langsung aktif setelah aplikasi berjalan. Tidak membutuhkan model neural network dan tetap berfungsi offline.</SectionIntro>
          <SectionIntro number="2" title="RT-DETRv4-S utama & YOLOX-S fallback: deteksi objek">RT-DETRv4-S COCO ONNX dipilih sebagai detector utama profil CPU 16 GB sesuai konfigurasi produksi. YOLOX-S OpenCV Zoo tetap dipertahankan sebagai fallback otomatis ketika RT-DETRv4-S tidak tersedia atau gagal self-test. Kedua checkpoint tetap dipin SHA-256 dan wajib lulus forward-test. COCO general-view bukan pengukuran akurasi drone; evaluasi footage berlabel tetap diperlukan. Model ONNX kustom tetap dapat diunggah secara manual.</SectionIntro>
          <SectionIntro number="3" title="MobileNetV3 + S3D: pretrained visual dan temporal">Opsional, bukan dependency detector produksi. Runtime Torch/TorchVision CPU memakai wheel resmi gratis tanpa akun/API key, tetapi hanya diprovisikan melalui permintaan operator (Retry/provisioning atau training), bukan saat backend mulai atau analisis normal. Provisioning membutuhkan sedikitnya 3,5 GB RAM bebas dan 8 GB disk; pemuatan S3D temporal membutuhkan sekurangnya 6,5 GB RAM bebas dan CPU di bawah 70%. MobileNet memberi embedding/label scene ImageNet; S3D memberi konteks gerak Kinetics-400. Keduanya advisory dan tidak otomatis menolak cuplikan.</SectionIntro>
          <SectionIntro number="4" title="Ollama Vision: semantik scene dan hambatan">Opsional dan lokal. Moondream 1.8B dapat menilai konteks frame berurutan tanpa akun/API key; tidak menggantikan detector objek atau membuat bounding box presisi.</SectionIntro>
        </div>
        <details className="ai-explainer">
          <summary>ONNX itu apa? Lihat contoh sederhana</summary>
          <p><b>Kolom unggah ONNX menerima satu file model <code>.onnx</code>, bukan folder dataset/training.</b> File ini berisi graph + bobot hasil ekspor dari proses training. OpenCV DNN membaca file itu dan menjalankan inferensi. Folder training (gambar, label, dan <code>data.yaml</code>) disiapkan serta dilatih terpisah; setelah selesai, ekspor satu file <code>.onnx</code> untuk diunggah di sini.</p>
          <div className="ai-flow" aria-label="Alur deteksi objek">
            <span>Frame drone</span><i>→</i><span>RT-DETRv4-S / ONNX</span><i>→</i><span>Bounding box</span><i>→</i><span>Analisis video</span>
          </div>
          <p>Jika NanoDet-Plus diaktifkan secara opsional, model COCO tersebut dapat memberi bounding box untuk kelas umum seperti <code>person, car, motorcycle, bicycle, bus, truck</code>. Pohon, gedung, dan kabel bukan kelas COCO yang disediakan model ini. Bila Ollama Vision tersedia, ia dapat menilai konteks scene tanpa training pengguna, tetapi hasilnya penilaian semantik frame, bukan bounding box objek. Untuk bounding box pohon/gedung/kabel yang konsisten tetap diperlukan model khusus dengan anotasi. Mengganti nama kelas pada formulir saja <b>tidak</b> mengajari model objek baru.</p>
          <p>Runtime default profil CPU 16 GB menggunakan RT-DETRv4-S COCO; YOLOX-S tetap tersedia sebagai fallback otomatis. Model ONNX kustom perlu mengikuti kontrak decoder yang didukung. Format output lain, model end-to-end/NMS bawaan, atau varian segmentation belum tentu kompatibel.</p>
        </details>
      </Card>

      <Card id="ai-models" title="Model deteksi ONNX — pemasangan dan registri">
        <p className="small muted">Detektor utama profil CPU 16 GB: RT-DETRv4-S COCO ONNX (42,2 MB, Apache-2.0) melalui ONNX Runtime CPU. YOLOX-S OpenCV Zoo (Apache-2.0) tetap tersedia sebagai fallback otomatis. NanoDet-Plus tetap opsional dan dinonaktifkan otomatis karena kompatibilitas output ONNX. Checkpoint diunduh dari tautan publik tanpa login/API key, diverifikasi SHA-256 dan forward-test. Setelah tersimpan, inferensi berjalan lokal/offline.</p>
        <div className="notice notice-info"><b>RT-DETRv4-S COCO primary detector</b><p className="small">Kelas umum: person, bicycle, car, motorcycle, bus, train, truck, boat. RT-DETRv4-S dari LibreYOLO memiliki checkpoint bundle Apache-2.0 dan bobot ONNX publik tanpa login. YOLOX-S tetap tersedia sebagai fallback produksi pada profil CPU 16 GB. Model COCO umum ini belum menjadi model drone khusus; deteksi kendaraan kecil dari sudut tinggi masih harus dievaluasi menggunakan data drone berlabel. Untuk klaim akurasi drone, gunakan frame berlabel dari video operasional atau dataset yang lisensinya disetujui.</p><Tag tone={d.active_detector?.available ? "ok" : "info"}>{d.active_detector?.available ? `Runtime siap · ${d.active_detector?.name || "detektor"} · ${d.active_detector?.runtime || "CPU"}` : (detectorStatus.state || "Unduhan/retry otomatis")}</Tag></div>
        <details className="ai-advanced">
          <summary>Unggah model ONNX khusus sendiri (opsional)</summary>
          <p className="small muted">Untuk model kustom yang Anda latih sendiri atau diperoleh dari repositori lain. Masukkan satu file <code>.onnx</code>, bukan folder dataset.</p>
        <div className="notice notice-warn"><b>Model drone — izin penggunaan dan kontrak teknis.</b><p>Jika izin checkpoint dan dataset sudah diperiksa/disetujui oleh instansi, centang izin operasional. Forward-test tetap wajib; izin lisensi bukan bukti akurasi. Tidak ada model pihak ketiga yang diunduh otomatis.</p><div className="row wrap"><a href="https://huggingface.co/ander-alvarez/visdrone-yolo9-preview" target="_blank" rel="noreferrer">YOLOv9-t preview · MIT model, cek dataset</a><a href="https://huggingface.co/betty0/uav-traffic-vision" target="_blank" rel="noreferrer">YOLO26s · riset/akademik</a></div><div className="row wrap"><button className="btn" onClick={()=>setModelForm(v=>({...v,name:"VisDrone YOLO raw (verifikasi kontrak)",class_names:"pedestrian, people, bicycle, car, van, truck, tricycle, awning-tricycle, bus, motor",input_size:640,output_layout:"raw_xywh",preprocessing:"letterbox",conf:.25,approved:false,validated:false}))}>Isi preset VisDrone raw</button><button className="btn" onClick={()=>setModelForm(v=>({...v,name:"VisDrone YOLO end-to-end",class_names:"pedestrian, people, bicycle, car, van, truck, tricycle, awning-tricycle, bus, motor",input_size:640,output_layout:"end2end_xyxy",preprocessing:"letterbox",conf:.25,approved:false,validated:false}))}>Isi preset end-to-end</button></div></div>
        <div className="ai-form-grid">
          <Field label="Nama model"><input value={modelForm.name} onChange={(e) => setModelForm((v) => ({ ...v, name: e.target.value }))} placeholder="Contoh: detektor kendaraan custom" /></Field>
          <Field label="File model ONNX" hint="Maksimum 512 MB. File disimpan di folder data/models aplikasi.">
            <input id="onnx-model-file" type="file" accept=".onnx,application/onnx,application/octet-stream" onChange={(e) => setModelFile(e.target.files?.[0] || null)} />
          </Field>
        </div>
        <details className="ai-advanced">
          <summary>Kontrak model: input, decoder, kelas dan runtime</summary>
          <div className="ai-form-grid">
            <Field label="Path lokal alternatif" hint="Dipakai jika file sudah ada di komputer yang menjalankan backend. Path tidak boleh menunjuk ke komputer lain."><input className="mono" value={modelForm.path} onChange={(e) => setModelForm((v) => ({ ...v, path: e.target.value }))} placeholder="D:\\ModelAI\\yolo11n.onnx" /></Field>
            <Field label="Nama kelas model (sesuai urutan ID)" hint="Kosongkan hanya untuk model COCO 80 kelas. Model custom: tulis semua kelas dalam urutan ID checkpoint."><input value={modelForm.class_names} onChange={(e) => setModelForm((v) => ({ ...v, class_names: e.target.value }))} placeholder="pedestrian, people, bicycle, car, van, truck, tricycle, awning-tricycle, bus, motor" /></Field>
            <Field label="Resolusi input model"><select value={modelForm.input_size} onChange={e=>setModelForm(v=>({...v,input_size:Number(e.target.value)}))}>{[320,384,416,512,640,800,960,1024,1280].map(n=><option key={n} value={n}>{n} × {n}</option>)}</select></Field>
            <Field label="Runtime"><select value={modelForm.runtime} onChange={e=>setModelForm(v=>({...v,runtime:e.target.value}))}><option value="auto">Auto (ORT → OpenCV)</option><option value="onnxruntime">ONNX Runtime</option><option value="opencv">OpenCV DNN</option></select></Field>
            <Field label="Format output"><select value={modelForm.output_layout} onChange={e=>setModelForm(v=>({...v,output_layout:e.target.value}))}><option value="raw_xywh">Raw YOLO · 4 + jumlah kelas</option><option value="end2end_xyxy">End-to-end · N × 6</option></select></Field>
            <Field label="Preprocessing"><select value={modelForm.preprocessing} onChange={e=>setModelForm(v=>({...v,preprocessing:e.target.value}))}><option value="letterbox">Letterbox RGB /255</option><option value="stretch">Resize langsung RGB /255</option></select></Field>
            <Field label="Ukuran tile"><select value={modelForm.slice_size} onChange={e=>setModelForm(v=>({...v,slice_size:Number(e.target.value)}))}>{[640,800,960,1280,1600].map(n=><option key={n}>{n}</option>)}</select></Field>
            <Field label="Batas tile per frame"><select value={modelForm.max_tiles} onChange={e=>setModelForm(v=>({...v,max_tiles:Number(e.target.value)}))}>{[4,8,12,16].map(n=><option key={n}>{n}</option>)}</select></Field>
            <Field label="Kebijakan model"><select value={modelForm.selection} onChange={e=>setModelForm(v=>({...v,selection:e.target.value}))}><option value="primary">Model custom utama (baseline fallback)</option><option value="ensemble">Gabungkan dengan baseline (lebih berat)</option></select></Field>
            <Field label={`Ambang confidence: ${Number(modelForm.conf).toFixed(2)}`}><input type="range" min="0.05" max="0.95" step="0.05" value={modelForm.conf} onChange={(e) => setModelForm((v) => ({ ...v, conf: Number(e.target.value) }))} /></Field>
            <Field label="Pencarian objek kecil"><select value={modelForm.slice_small_objects ? "on" : "off"} onChange={(e) => setModelForm((v) => ({ ...v, slice_small_objects: e.target.value === "on" }))}><option value="on">Aktif — frame resolusi tinggi di-slice</option><option value="off">Nonaktif — deteksi frame penuh</option></select></Field>
          </div>
          <label className="check"><input type="checkbox" checked={modelForm.approved} onChange={e=>setModelForm(v=>({...v,approved:e.target.checked}))}/> Izin penggunaan model dan dataset telah ditinjau; aktifkan model setelah forward-test.</label>
          <label className="check"><input type="checkbox" checked={modelForm.validated} onChange={(e) => setModelForm((v) => ({ ...v, validated: e.target.checked }))} /> Saya sudah menguji model dengan data drone berlabel dan memeriksa hasil deteksinya</label>
        </details>
        <div className="row wrap" style={{ marginTop: 12 }}>
          <button className="btn btn-primary" disabled={modelBusy || (!modelFile && !modelForm.path.trim())} onClick={registerModel}>{modelBusy ? (modelFile ? `Unggah ${modelProgress}%…` : "Mendaftarkan…") : "Unggah dan uji kontrak ONNX"}</button>
          {modelFile && <span className="small muted">Dipilih: {modelFile.name} ({(modelFile.size / 1048576).toFixed(1)} MB)</span>}
        </div>
        </details>
        {modelMessage && <Notice tone={modelMessage.tone}>{modelMessage.text}</Notice>}
        <p className="small muted">Model dasar diunduh otomatis oleh worker; model khusus dapat dipilih melalui opsi unggah di atas. Validasi otomatis memeriksa parser dan forward-test sesuai kontrak pilihan; akurasi tetap harus diuji pada video drone Anda.</p>
        {d.configurations?.length > 0 && <div className="table-scroll"><table className="table table-compact"><thead><tr><th>Detektor</th><th>Aktif</th><th>Uji data</th><th>Aksi</th></tr></thead><tbody>
          {d.configurations.map((model) => <tr key={model.id}><td><b>{model.name}</b><div className="small muted mono wrap-any">{model.path}</div></td><td>{model.enabled ? <Tag tone="ok">Aktif</Tag> : <Tag>Nonaktif</Tag>}</td><td>{model.validated ? <Tag tone="ok">Dinyatakan diuji operator</Tag> : <Tag tone="warn">Belum diuji</Tag>}</td><td><button className="btn btn-sm" onClick={() => toggleModel(model)}>{model.enabled ? "Nonaktifkan" : "Aktifkan"}</button></td></tr>)}
        </tbody></table></div>}
        <details className="ai-explainer">
          <summary>Contoh penggunaan nyata: mulai dari model COCO, lanjut model khusus</summary>
          <ol>
            <li>Untuk tes awal, gunakan model deteksi YOLO ONNX ber-output raw detection dan kelas COCO. Model umum dapat mengenali person, bicycle, car, motorcycle, bus, dan truck.</li>
            <li>Masukkan video drone uji yang sudah Anda ketahui isi objeknya. Jalankan satu batch kecil, buka hasil review, dan cek apakah kotak objek masuk akal.</li>
            <li>Jika butuh pohon, gedung, kabel atau rintangan, ekstrak frame dari video drone, anotasi bounding box pada aplikasi anotasi dataset, kemudian fine-tune model dan ekspor ke ONNX dengan format output yang kompatibel.</li>
            <li>Daftarkan file hasil training baru, atur nama kelas dalam urutan class ID, lalu uji ulang. Jangan menandai model tervalidasi sebelum membandingkan hasil dengan data berlabel.</li>
          </ol>
        </details>
      </Card>


      <Card id="ai-vision" title="Ollama Vision — penilaian semantik lokal">
        <Notice tone={connectors?.ollama?.selected_model_vision ? "ok" : "info"} title={connectors?.ollama?.selected_model_vision ? "Ollama Vision terhubung" : "Ollama Vision dapat dipulihkan"}>OpenCV tetap bekerja tanpa Ollama. Provisioner kini mencoba menyiapkan runtime Ollama dan Moondream otomatis di background setelah resource mencukupi; unduhan sekitar 1,7 GB dan validasi self-test tetap wajib. Bila jaringan atau resource belum cukup, status tertahan dan dicoba ulang tanpa memblokir analisis inti. Pemeriksaan memakai lima frame berurutan per kandidat dan hasilnya advisory, bukan keputusan otomatis.</Notice>
        <div className="ai-form-grid">
          <Field label="Alamat Ollama lokal"><input className="mono" value={connectorForm.ollama_base_url} onChange={(e) => setConnectorForm((v) => ({ ...v, ollama_base_url: e.target.value }))} /></Field>
          <Field label="Model vision terpasang">
            <select value={connectorForm.ollama_model} onChange={(e) => setConnectorForm((v) => ({ ...v, ollama_model: e.target.value }))}>
              {!(connectors?.ollama?.vision_models || []).some((m) => m.name === connectorForm.ollama_model) && connectorForm.ollama_model && <option value={connectorForm.ollama_model}>{connectorForm.ollama_model} (konfigurasi lama / belum diverifikasi)</option>}
              {(connectors?.ollama?.vision_models || []).map((m) => <option key={m.name} value={m.name}>{m.name}{m.parameter_size ? ` · ${m.parameter_size}` : ""}</option>)}
              {!connectors?.ollama?.vision_models?.length && <option value="moondream:latest">moondream:latest (target rekomendasi, 1,7 GB)</option>}
            </select>
          </Field>
          <Field label="Anggaran review Vision" hint="Otomatis menyesuaikan jumlah kandidat, simpul, dan kapasitas mesin. Angka manual adalah jumlah frame, 5 frame per kandidat."><select value={connectorForm.max_semantic_frames} onChange={(e) => setConnectorForm((v) => ({ ...v, max_semantic_frames: Number(e.target.value) }))}><option value={0}>Otomatis — adaptif terhadap jumlah kandidat</option><option value={50}>50 frame — hingga 10 kandidat</option><option value={100}>100 frame — hingga 20 kandidat</option><option value={150}>150 frame — hingga 30 kandidat</option><option value={250}>250 frame — hingga 50 kandidat</option><option value={500}>500 frame — hingga 100 kandidat</option><option value={1000}>1.000 frame — hingga 200 kandidat</option></select></Field>
          <Field label="Mode routing"><select value={connectorForm.mode} onChange={(e) => setConnectorForm((v) => ({ ...v, mode: e.target.value }))}><option value="auto">Otomatis (OpenCV + Ollama bila aktif)</option><option value="local_only">Lokal saja</option></select></Field>
        </div>
        <label className="check"><input type="checkbox" checked={!!connectorForm.ollama_enabled} onChange={(e) => setConnectorForm((v) => ({ ...v, ollama_enabled: e.target.checked }))} /> Aktifkan Ollama Vision (model lokal ditemukan otomatis juga akan diaktifkan)</label>
        <div className="row wrap" style={{ marginTop: 12 }}>
          <button className="btn btn-primary" disabled={connectorBusy} onClick={saveConnector}>{connectorBusy ? "Menyimpan…" : "Simpan pengaturan lokal"}</button>
          <button className="btn" disabled={connectorBusy} onClick={repairConnector}>{connectorBusy ? "Memeriksa…" : "Deteksi & pilih model otomatis"}</button><span className="small muted">Installer lokal: SETUP_AI_STACK.bat → menu 5.</span>
          <button className="btn" disabled={connectorBusy} onClick={testConnector}>{connectorBusy ? "Memeriksa…" : "Uji koneksi dan model"}</button>
          <button className="btn btn-ghost" disabled={connectorBusy} onClick={loadConnectors}>Refresh status</button>
        </div>
        {connectorMessage && <Notice tone={connectorMessage.tone}>{connectorMessage.text}</Notice>}
        <div className="ai-connector-list">
          {(connectors?.connectors || []).map((c) => {
            const onnxInstalled = !!c.details?.installed;
            const dnnFallback = !!c.details?.opencv_dnn_supported;
            const statusText = c.id === "onnx"
              ? (rtdetrActive ? "RT-DETRv4-S detector utama aktif melalui ONNX Runtime CPU" : yoloxActive ? "YOLOX-S fallback aktif melalui OpenCV DNN" : onnxInstalled ? "Runtime ONNX siap; detector terpilih menunggu self-test" : "Runtime ONNX CPU sedang disiapkan; RT-DETRv4-S utama dan YOLOX-S fallback tersedia")
              : c.id === "ollama"
                ? (c.active ? "Aktif" : c.available ? "Server tersedia" : "Opsional / belum siap")
                : (c.active ? "Aktif" : c.available ? "Tersedia" : "Belum siap");
            const statusTone = c.id === "onnx"
              ? (yoloxActive || rtdetrActive ? "ok" : c.available ? "info" : "muted")
              : (c.active ? "ok" : c.available ? "warn" : "muted");
            return <div className="ai-connector" key={c.id}>
              <div><b>{c.name}</b><p className="small muted">{c.role}</p></div>
              <Tag tone={statusTone}>{statusText}</Tag>
              {c.id === "onnx" && <div className="small muted ai-runtime-details">
                <p>{rtdetrActive ? `Detektor utama aktif: ${d.active_detector.name} melalui ONNX Runtime CPU.` : yoloxActive ? `Detektor fallback aktif: ${d.active_detector.name} melalui OpenCV DNN karena RT-DETRv4-S tidak siap.` : "RT-DETRv4-S adalah detector utama profil CPU 16 GB; YOLOX-S tersedia sebagai fallback otomatis."}</p>
                <p>RT-DETRv4-S berjalan melalui ONNX Runtime CPU; YOLOX-S dapat mengambil alih melalui OpenCV DNN bila detector utama gagal self-test.</p>
              </div>}
              {c.id === "ollama" && <p className="small muted">{c.details?.selected_model_available && c.details?.selected_model_vision ? `Model vision ${c.details.selected_model} siap.` : c.details?.available ? `Server tersedia. ${c.details?.vision_models?.length ? "Model vision terpasang: " + c.details.vision_models.map((m) => m.name).join(", ") : "Belum ada model vision terpasang."}` : "Server Ollama belum merespons; periksa aplikasi Ollama dan alamat loopback."}</p>}
            </div>;
          })}
        </div>
        <p className="small muted">Ollama adalah konektor opsional lokal. Saat startup aplikasi, status loopback diperiksa di background; bila ada model vision terpasang, tag model dipilih dan konektor diaktifkan otomatis. Jika masih tertunda, periksa diagnostik resource/network lalu gunakan tombol retry provisioning setelah ruang tersedia. Moondream 1.8B berukuran sekitar 1,7 GB dan menerima gambar; server lokal Ollama menyediakan API di <code>127.0.0.1:11434</code>. Hasil VLM tetap advisory dan dapat keliru pada instruksi visual yang rumit.</p>
      </Card>

      <Card id="ai-shot-quality-training" title="Pelatihan AI kualitas footage drone — contoh baik / buruk">
        <p className="small muted">Video Baik/Buruk dapat melatih CNN-GRU temporal secara lokal. Setelah minimal 25 video independen per label, sistem menjadwalkan fine-tuning otomatis; sebelum itu contoh hanya dikumpulkan. Model hanya boleh mengendalikan auto-cut setelah lolos validasi independen.</p>
        <div className="ai-form-grid">
          <Field label="Label contoh"><select value={shotQualityLabel} onChange={(e) => setShotQualityLabel(e.target.value)}><option value="good">Baik — footage layak</option><option value="bad">Buruk — jangan dipilih</option></select></Field>
          {shotQualityLabel === "bad" && <Field label="Alasan footage buruk"><select value={shotQualityReason} onChange={(e) => setShotQualityReason(e.target.value)}><option value="obstructed">Terhalang pohon/gedung/kabel/burung</option><option value="too_far">Terlalu jauh / target tidak terbaca</option><option value="retreating">Drone menjauh / target mengecil</option><option value="wrong_area">Area salah / hanya pemandangan</option><option value="blurry">Buram / kualitas rendah</option><option value="unstable">Gerakan tidak stabil / patah</option><option value="takeoff_landing">Take-off / landing</option><option value="other">Lainnya</option></select></Field>}
          <Field label="Simpul / area (opsional)"><input value={shotQualityPoint} onChange={(e) => setShotQualityPoint(e.target.value)} placeholder="Mis. Area parkir pelabuhan" /></Field>
          <Field label="Catatan (opsional)"><input value={shotQualityNotes} onChange={(e) => setShotQualityNotes(e.target.value)} placeholder="Mis. pohon menutup 40% area target" /></Field>
          <Field label="Foto atau video drone asli" hint="JPG/PNG/WEBP atau MP4/MOV/MKV/AVI · maks. 512 MB"><input id="shot-quality-file" type="file" accept="image/jpeg,image/png,image/webp,video/mp4,video/quicktime,video/x-matroska,video/x-msvideo" onChange={(e) => setShotQualityFile(e.target.files?.[0] || null)} /></Field>
        </div>
        <div className="row wrap" style={{ marginTop: 12 }}>
          <button className="btn btn-primary" disabled={!shotQualityFile || shotQualityBusy} onClick={uploadShotQuality}>{shotQualityBusy ? `Menyimpan ${shotQualityProgress}%…` : "Simpan contoh evaluasi"}</button>
          <button className="btn" disabled={shotQualityBusy || shotQualityTrainBusy || shotQualityStatus?.running || (shotQuality?.good ?? 0) < 10 || (shotQuality?.bad ?? 0) < 10} onClick={startShotQualityTraining}>{shotQualityTrainBusy || shotQualityStatus?.running ? "Training berjalan…" : "Latih model kualitas sekarang"}</button>
          <button className="btn" disabled={shotQualityBusy} onClick={() => { void loadShotQuality(); void loadShotQualityStatus(); }}>Refresh dataset</button>
        </div>
        <Notice tone="info" title="Training lokal terhubung ke pipeline">Runtime PyTorch/TorchVision dan dependensi ONNX dipasang di cache terisolasi saat training diperlukan. Training otomatis mulai setelah minimal 25 video sumber Baik dan 25 video sumber Buruk hanya bila resource admission (RAM/disk/CPU) memenuhi ambang; jika tidak, training ditunda. Training manual dapat dimulai setelah minimal 10 per label dan tetap melewati resource admission. Hasil temporal yang lolos gerbang validasi dipakai Trimmer dan menjadi bukti kualitas tambahan pada AI Analysis serta Transport Intelligence. Jika belum lolos validasi, hasil hanya ditampilkan untuk review.</Notice>
        <div className="stats" style={{ marginTop: 12 }}>
          <div className="stat"><div className="stat-value">{shotQuality?.good ?? 0}</div><div className="stat-label">Video Baik · temporal</div></div>
          <div className="stat"><div className="stat-value">{shotQuality?.bad ?? 0}</div><div className="stat-label">Video Buruk · temporal</div></div>
          <div className="stat"><div className="stat-value">{shotQuality?.model?.auto_cut_ready ? "Siap auto-cut" : shotQuality?.model?.available ? "Review" : "Baseline aktif"}</div><div className="stat-label">Status model kualitas</div></div>
        </div>
        <p className="small muted">Foto referensi tersimpan terpisah: {shotQuality?.image_examples ?? 0} file ({shotQuality?.image_good ?? 0} Baik · {shotQuality?.image_bad ?? 0} Buruk). Foto tidak dihitung untuk pelatihan model temporal.</p>
        {shotQualityStatus?.training && <Notice tone={shotQualityStatus.training.status === "failed" || shotQualityStatus.training.status === "deferred_resource" ? "warn" : shotQualityStatus.running ? "info" : "ok"} title={`Status training: ${shotQualityStatus.training.stage || shotQualityStatus.training.status}`}>
          {shotQualityStatus.training.progress_percent ?? 0}% · {shotQualityStatus.training.error || shotQualityStatus.training.message || (shotQualityStatus.model?.auto_cut_ready ? "Model tervalidasi untuk auto-cut." : "Model belum memenuhi gerbang auto-cut; hasil tetap advisory.")}
        </Notice>}
        <Notice tone="info" title="Pretrained berbeda dari fine-tuning pengguna">MobileNetV3-Small dan S3D Kinetics-400 adalah model pretrained generik untuk evidence advisory. CNN-GRU temporal adalah model khusus yang dilatih dari video Baik/Buruk yang kamu kumpulkan.</Notice>
        {shotQuality?.model?.metrics && <p className="small muted">Metrik validasi model: {JSON.stringify(shotQuality.model.metrics)}. {shotQuality.model.message || "Evaluasi model sebelum auto-cut."} Uji lagi pada penerbangan/hari terpisah.</p>}
        <p className="small muted">Dataset lokal: <span className="mono wrap-any">{shotQuality?.dataset_dir || "data/models/shot_quality_dataset"}</span>. Output temporal: <span className="mono">data/models/shot_quality_temporal.onnx</span>. Delapan frame per klip diproses berurutan. Foto disimpan sebagai referensi, tetapi tidak dihitung sebagai data training temporal. Video sumber independen digunakan untuk split train/validasi agar frame dari video yang sama tidak bocor ke kedua set.</p>
      </Card>

      <Card id="ai-references" title="Bank referensi lokasi dan contoh visual">
        <p className="small muted">Sumber ini khusus untuk data training/referensi, terpisah dari URL YouTube pada Source Management yang dipakai untuk pemantauan dan video produksi. URL video/playlist diproses dalam antrean SQLite training tersendiri, diunduh satu per satu, lalu diekstrak menjadi frame. Setiap video otomatis memakai judul YouTube sebagai nama/label sumber yang dinormalisasi; tidak perlu menamai video satu per satu. Setelah disetujui sebagai referensi lokasi, label kualitas Baik/Buruk tetap dipilih terpisah agar judul tidak dianggap ground truth. Anotasi bounding box yang disetujui menjadi jalur dataset detector YOLOX. Data training tidak masuk antrean Downloader atau pemantauan produksi.</p>
        <Notice tone="info" title="Sumber YouTube Training — jalur terpisah">Endpoint: /api/training/reference-imports · penyimpanan: training_reference_jobs/items dan reference_bank/url_imports. Hanya parser YouTube dan downloader tingkat rendah yang dipakai bersama; jadwal sumber produksi tidak dibaca atau diubah.</Notice>
        <div className="ai-form-grid">
          <Field label="URL video / playlist / channel / Streams"><input value={referenceImportForm.source_url} onChange={(e) => setReferenceImportForm((v) => ({ ...v, source_url: e.target.value }))} placeholder="https://www.youtube.com/watch?v=… atau playlist/channel/streams" /></Field>
          <Field label="Lokasi induk"><input value={referenceImportForm.location} onChange={(e) => setReferenceImportForm((v) => ({ ...v, location: e.target.value }))} placeholder="Mis. Pelabuhan Merak" /></Field>
          <Field label="Jumlah video training" hint="0 = semua video publik yang ditemukan (hingga 50.000 per satu siklus discovery). Video diunduh satu per satu; tidak ada batas tetap 24."><input type="number" min="0" max="50000" step="1" value={referenceImportForm.max_videos} onChange={(e) => setReferenceImportForm((v) => ({ ...v, max_videos: Math.max(0, Math.min(50000, Number(e.target.value || 0))) }))} /></Field>
          <Field label="Catatan video (opsional)"><input value={referenceImportForm.notes} onChange={(e) => setReferenceImportForm((v) => ({ ...v, notes: e.target.value }))} placeholder="Objek, sudut kamera, karakteristik rekaman" /></Field>
        </div>
        <label className="small" style={{ display: "flex", gap: 8, alignItems: "flex-start", marginTop: 10 }}><input type="checkbox" checked={referenceImportForm.rights_confirmed} onChange={(e) => setReferenceImportForm((v) => ({ ...v, rights_confirmed: e.target.checked }))} /><span>Saya memiliki video ini atau memiliki izin untuk mengunduh, menyimpan frame, dan menggunakannya sebagai data referensi.</span></label>
        <div className="row wrap" style={{ marginTop: 10 }}><button className="btn btn-primary" disabled={referenceImportBusy || !referenceImportForm.source_url.trim() || !referenceImportForm.location.trim() || !referenceImportForm.rights_confirmed} onClick={startReferenceImport}>{referenceImportBusy ? "Menambahkan…" : "Tambahkan URL & ekstrak frame"}</button><button className="btn" onClick={loadReferenceImports}>Refresh riwayat URL</button></div>
        {referenceImports.length > 0 && <div className="stack" style={{ marginTop: 14 }}>
          {referenceImports.slice().reverse().map((job) => <div className="panel" key={job.job_id} style={{ padding: 12 }}>
            <div className="row wrap" style={{ justifyContent: "space-between", alignItems: "center" }}><b>{job.location}{job.area ? ` · ${job.area}` : ""}</b><Tag tone={job.status === "awaiting_operator_review" ? "warn" : job.status === "failed" ? "danger" : job.status === "partial" ? "warn" : "muted"}>{job.status}</Tag></div>
            <div className="small muted wrap-any">{job.source_url}</div>
            <div className="small muted">{job.stage || "Menunggu"} · {job.progress_percent ?? 0}% · {job.success_count ?? 0} berhasil / {job.failure_count ?? 0} gagal</div>
            {job.status === "failed" && <button className="btn btn-sm" disabled={referenceImportBusy} onClick={() => retryReferenceImport(job.job_id)}>Coba ulang pekerjaan yang sama</button>}
            {job.items?.length > 0 && <div className="stack" style={{ marginTop: 10 }}>
              {job.items.map((item) => <div className="panel" key={item.video_id} style={{ padding: 10 }}>
                <div className="row wrap" style={{ justifyContent: "space-between" }}><b>{item.title || item.video_id}</b><Tag tone={item.status === "needs_operator_review" ? "warn" : item.status === "approved_reference" ? "ok" : item.status === "failed" || item.status === "rejected_by_operator" ? "danger" : "muted"}>{item.status}</Tag></div>
                <div className="small muted">Label nama otomatis: <b>{item.normalized_label || item.label || item.title || item.video_id}</b> · diambil dari judul YouTube dan dinormalisasi.</div>
                <div className="small muted">{item.channel || "Kanal tidak diketahui"} · {item.duration_seconds ? `${Math.round(item.duration_seconds)} dtk` : "durasi belum diketahui"} · {item.size_bytes ? `${(item.size_bytes / 1048576).toFixed(1)} MB` : ""}</div>
                {item.standardized_filename && <div className="small mono wrap-any">Nama standar: {item.standardized_filename}</div>}
                {item.lighting?.condition && <div className="small muted">Kondisi cahaya: {item.lighting.condition} · rata-rata luminance {item.lighting.mean_luma ?? "-"}</div>}
                {item.media_metadata && <div className="small muted">Metadata: {item.media_metadata.width || "?"}×{item.media_metadata.height || "?"} · {item.media_metadata.fps || "?"} FPS · {item.media_metadata.codec || item.media_metadata.video_codec || "codec ?"} · {item.media_metadata.camera_model || "kamera tidak tercatat"}</div>}
                {item.media_metadata?.gps && <div className="small muted">GPS metadata: {item.media_metadata.gps.latitude}, {item.media_metadata.gps.longitude}</div>}
                {item.possible_duplicates?.length > 0 && <div className="notice notice-warning small">Kemungkinan duplikat: {item.possible_duplicates.length} kandidat; periksa sebelum menyetujui.</div>}
                {item.error && <p className="small" role="alert">{item.error}</p>}
                {item.frames?.length > 0 && <div className="row wrap" style={{ gap: 8, marginTop: 8 }}>{item.frames.map((frame) => <figure key={frame.filename} style={{ margin: 0, width: 112 }}><img loading="lazy" src={`/api/training/reference-imports/${encodeURIComponent(job.job_id)}/frames/${encodeURIComponent(item.video_id)}/${encodeURIComponent(frame.filename)}`} alt={`Frame ${frame.timestamp_seconds} detik`} style={{ width: "100%", aspectRatio: "16 / 9", objectFit: "cover", borderRadius: 6 }} /><figcaption className="small muted">{frame.timestamp_seconds}s</figcaption></figure>)}</div>}
                {item.status === "needs_operator_review" && <div className="row wrap" style={{ marginTop: 8 }}><button className="btn btn-sm btn-primary" onClick={() => reviewImportedReference(job, item, true)}>Setujui sebagai referensi</button><button className="btn btn-sm btn-danger" onClick={() => reviewImportedReference(job, item, false)}>Tolak</button></div>}
                {item.status === "approved_reference" && <div className="row wrap" style={{ marginTop: 8, alignItems: "center" }}>
                  <span className="small muted">Label kualitas CNN-GRU (terpisah dari nama video):</span>
                  <select aria-label={`Label kualitas ${item.title || item.video_id}`} value={referenceQualityLabels[`${job.job_id}:${item.video_id}`] || item.shot_quality_label || "good"}
                    onChange={(e) => setReferenceQualityLabels((v) => ({ ...v, [`${job.job_id}:${item.video_id}`]: e.target.value }))}>
                    <option value="good">Baik — layak dipilih</option><option value="bad">Buruk — jangan dipilih</option>
                  </select>
                  <button className="btn btn-sm btn-primary" disabled={!!referenceQualityBusy[`${job.job_id}:${item.video_id}`]}
                    onClick={() => labelImportedReferenceForQuality(job, item)}>
                    {referenceQualityBusy[`${job.job_id}:${item.video_id}`] ? "Memasukkan dataset…" : item.shot_quality_label ? `Perbarui label (${item.shot_quality_label})` : "Kirim ke dataset CNN-GRU"}
                  </button>
                  <span className="small muted">Nama video diambil otomatis dari judul YouTube. Label Baik/Buruk tetap merupakan label kualitas terpisah dan tidak ditebak dari judul video.</span>
                </div>}
              </div>)}
            </div>}
            {Number(job.item_count || 0) > 0 && <div className="small muted" style={{ marginTop: 8 }}>Ditampilkan {Math.min((job.items || []).length, Number(job.item_count))} dari {job.item_count} video.</div>}
            {job.items_truncated && <div className="row" style={{ marginTop: 8 }}><button className="btn btn-sm" onClick={() => loadMoreReferenceImportItems(job)}>Muat 200 video berikutnya</button></div>}
          </div>)}
        </div>}
        <Notice tone="info" title="Training dataset dinamis dan persisten">Jumlah 0 berarti semua hasil publik yang dapat ditemukan dalam satu pass (batas pengaman 50.000 item per pass), bukan dibatasi 24. Worker mengunduh satu per satu, menyimpan job dan setiap video di SQLite, menamai file dengan format TRAIN_LOC_AREA_YYYYMMDD_HHMMSS_LIGHT_VID, mengekstrak metadata/fingerprint, dan melanjutkan setelah restart. Frame yang belum dilabeli tidak otomatis mengubah bobot model; persetujuan anotasi dan evaluasi tetap diperlukan.</Notice>
        <hr />
        <p className="small muted">Unggah contoh foto/video manual yang baik untuk membandingkan area, warna, pencahayaan, ketajaman, dan karakter gerak. Hasil final aplikasi juga ditambahkan otomatis ke subfolder bank terpisah sebagai referensi berbobot rendah (0.4); referensi manual tetap prioritas (1.0). File identik dicegah dengan SHA-256. Ini tidak melatih ulang bobot YOLO.</p>
        <div className="ai-form-grid">
          <Field label="Lokasi induk"><input value={trainingForm.location} onChange={(e) => setTrainingForm((v) => ({ ...v, location: e.target.value }))} placeholder="Mis. Pelabuhan Merak" /></Field>
          <Field label="Area spesifik (opsional)"><input value={trainingForm.area} onChange={(e) => setTrainingForm((v) => ({ ...v, area: e.target.value }))} placeholder="Mis. Area parkir / Dermaga 1" /></Field>
          <Field label="Catatan (opsional)"><input value={trainingForm.notes} onChange={(e) => setTrainingForm((v) => ({ ...v, notes: e.target.value }))} placeholder="Mis. angle dari utara, pan perlahan" /></Field>
          <Field label="Foto atau video contoh" hint="JPG, PNG, WEBP, MP4, MOV, MKV, AVI · maks. 512 MB"><input id="training-example-file" type="file" accept="image/jpeg,image/png,image/webp,video/mp4,video/quicktime,video/x-matroska,video/x-msvideo" onChange={(e) => setTrainingFile(e.target.files?.[0] || null)} /></Field>
        </div>
        <div className="row wrap" style={{ marginTop: 12 }}>
          <button className="btn btn-primary" disabled={!trainingFile || !trainingForm.location.trim() || trainingBusy} onClick={uploadTraining}>{trainingBusy ? `Mengunggah ${trainingProgress}%…` : "Unggah contoh lokasi"}</button>
          <button className="btn" disabled={trainingBusy} onClick={reindex}>Periksa / bangun ulang indeks</button>
          <button className="btn" onClick={exportReference}>Ekspor referensi JSONL</button>
        </div>
        {trainingError && <Notice tone="info">{trainingError}</Notice>}
        <div className="stats" style={{ marginTop: 12 }}>
          <div className="stat"><div className="stat-value">{training?.count ?? 0}</div><div className="stat-label">Contoh tersimpan</div></div>
          <div className="stat"><div className="stat-value">{training?.manual_count ?? 0}</div><div className="stat-label">Referensi manual · bobot 1.0</div></div>
          <div className="stat"><div className="stat-value">{training?.platform_count ?? 0}</div><div className="stat-label">Output platform · bobot 0.4</div></div>
        </div>
        {training?.examples?.length > 0 ? <div className="table-scroll"><table className="table table-compact"><thead><tr><th>Lokasi / area</th><th>Sumber</th><th>File</th><th>Ukuran</th><th>Catatan</th><th>Aksi</th></tr></thead><tbody>
          {training.examples.map((example) => <tr key={example.id}><td><b>{example.location}</b>{example.area && <div className="small muted">{example.area}</div>}</td><td>{example.reference_source === "platform_output" ? <Tag tone="muted">Output aplikasi · 0.4</Tag> : <Tag tone="ok">Manual · 1.0</Tag>}</td><td className="mono small">{example.filename}</td><td>{(example.size_bytes / 1048576).toFixed(1)} MB</td><td>{example.notes || "–"}</td><td><button className="btn btn-sm btn-danger" onClick={() => deleteReference(example)}>Hapus</button></td></tr>)}
        </tbody></table></div> : <p className="small muted">Belum ada contoh lokasi tersimpan. Unggah foto/video yang paling mewakili area dan gaya visual yang diinginkan.</p>}
        <p className="small muted">Folder data: <span className="mono wrap-any">{training?.dataset_dir || d.dataset?.dataset_dir || "data/models/dataset"}</span></p>
      </Card>

      <Card id="ai-annotation-workspace" title="Annotation Workspace · Dataset Versioning">
        <p className="small muted">Anotasi bounding box pada frame hasil ekstraksi referensi. Koordinat disimpan ternormalisasi 0–1, setiap anotasi dapat disunting, dan hanya anotasi yang disetujui operator yang masuk snapshot dataset. Mengaktifkan versi dataset tidak otomatis mengubah bobot model produksi.</p>
        <div className="stats">
          <div className="stat"><div className="stat-value">{annotationWorkspace.frame_count ?? 0}</div><div className="stat-label">Frame tersedia</div></div>
          <div className="stat"><div className="stat-value">{annotations.length}</div><div className="stat-label">Frame beranotasi</div></div>
          <div className="stat"><div className="stat-value">{annotations.filter((row) => row.status === "approved").length}</div><div className="stat-label">Disetujui untuk dataset</div></div>
          <div className="stat"><div className="stat-value">{datasetVersions.versions?.length ?? 0}</div><div className="stat-label">Versi dataset</div></div>
        </div>
        {annotationWorkspace.frames?.length ? <>
          <div className="ai-form-grid" style={{ marginTop: 12 }}>
            <Field label="Pilih frame referensi"><select value={selectedAnnotationKey} onChange={(e) => setSelectedAnnotationKey(e.target.value)}>
              {annotationWorkspace.frames.map((frame) => {
                const key = `${frame.job_id}|${frame.video_id}|${frame.frame_filename}`;
                return <option key={key} value={key}>{frame.location || "Lokasi"} · {frame.title} · {Number(frame.timestamp_seconds).toFixed(1)}s · {frame.annotation_status}</option>;
              })}
            </select></Field>
            <Field label="Kelas objek"><select value={annotationClass} onChange={(e) => setAnnotationClass(e.target.value)}>
              {[["car","Mobil"],["motorcycle","Sepeda motor"],["bus","Bus"],["truck","Truk"],["person","Orang"],["ship","Kapal"],["boat","Perahu"],["road","Jalan"],["lane","Lajur"],["queue","Antrean"],["gate","Gerbang"],["barrier","Penghalang"],["obstruction","Hambatan"],["other","Lainnya"]].map(([value,label]) => <option key={value} value={value}>{label}</option>)}
            </select></Field>
            <Field label="Lokasi induk"><input value={annotationLocation} onChange={(e) => setAnnotationLocation(e.target.value)} placeholder="Nama simpul" /></Field>
            <Field label="Area spesifik"><input value={annotationArea} onChange={(e) => setAnnotationArea(e.target.value)} placeholder="Dermaga / lajur / parkir" /></Field>
          </div>
          <div className="small muted" style={{ margin: "10px 0 6px" }}>AI dapat membuat usulan bounding box lokal. Semua hasil auto-label berstatus draft dan wajib diperiksa operator sebelum disetujui. Kamu juga dapat menggambar atau mengoreksi kotak secara manual.</div>
          <div className="row wrap" style={{ marginBottom: 8 }}>
            <button className="btn" disabled={annotationBusy || !selectedAnnotationFrame} onClick={autoLabelSelectedFrame}>✦ Buat usulan bounding box AI</button>
            <Tag tone="muted">Auto-label bukan ground truth</Tag>
          </div>
          <AnnotationCanvas src={selectedAnnotationFrame?.frame_url} boxes={annotationBoxes} onChange={setAnnotationBoxes} className={annotationClass} />
          <div className="row wrap" style={{ marginTop: 8 }}>
            <b>{annotationBoxes.length} bounding box</b>
            <button className="btn btn-sm" disabled={!annotationBoxes.length || annotationBusy} onClick={() => setAnnotationBoxes((rows) => rows.slice(0, -1))}>Hapus kotak terakhir</button>
            <button className="btn btn-sm" disabled={!annotationBoxes.length || annotationBusy} onClick={() => setAnnotationBoxes([])}>Kosongkan semua</button>
          </div>
          {annotationBoxes.length > 0 && <div className="row wrap" style={{ gap: 6, marginTop: 6 }}>{annotationBoxes.map((box, index) => <Tag key={`${index}-${box.class_name}`}>{index + 1}. {box.class_name} · {Math.round(box.width * 100)}×{Math.round(box.height * 100)}%</Tag>)}</div>}
          <Field label="Catatan anotasi"><input value={annotationNotes} onChange={(e) => setAnnotationNotes(e.target.value)} placeholder="Mis. kendaraan tertutup sebagian oleh bayangan" /></Field>
          <label className="small" style={{ display: "flex", gap: 8, alignItems: "center", margin: "10px 0" }}><input type="checkbox" checked={annotationApproved} onChange={(e) => setAnnotationApproved(e.target.checked)} /> Setujui anotasi untuk dimasukkan ke snapshot dataset</label>
          <button className="btn btn-primary" disabled={annotationBusy || !selectedAnnotationFrame} onClick={saveFrameAnnotation}>{annotationBusy ? "Menyimpan…" : "Simpan anotasi frame"}</button>
        </> : <Notice tone="info" title="Belum ada frame untuk dianotasi">Impor video melalui Bank Referensi Lokasi terlebih dahulu. Setelah ekstraksi frame selesai, frame akan muncul di workspace ini.</Notice>}
        <hr />
        <div className="ai-form-grid">
          <Field label="Nama versi dataset"><input value={datasetVersionName} onChange={(e) => setDatasetVersionName(e.target.value)} placeholder="Dataset drone v1" /></Field>
          <Field label="Catatan versi"><input value={datasetVersionNotes} onChange={(e) => setDatasetVersionNotes(e.target.value)} placeholder="Perubahan label / sumber data" /></Field>
        </div>
        <div className="row wrap" style={{ marginTop: 10 }}>
          <button className="btn btn-primary" disabled={annotationBusy || !annotations.some((row) => row.status === "approved" && row.boxes?.length)} onClick={createDatasetSnapshot}>Buat snapshot versi dataset</button>
          <button className="btn" disabled={annotationBusy} onClick={loadAnnotationWorkspace}>Refresh anotasi & versi</button>
        </div>
        {datasetVersions.versions?.length > 0 ? <div className="table-scroll" style={{ marginTop: 12 }}><table className="table table-compact"><thead><tr><th>Versi</th><th>Frame</th><th>Box</th><th>Sumber & cahaya</th><th>Status</th><th>Aksi</th></tr></thead><tbody>
          {datasetVersions.versions.slice().reverse().map((version) => <tr key={version.version_id}><td><b>{version.name}</b><div className="small muted">{version.version_id} · {new Date(version.created_at).toLocaleString("id-ID")}</div></td><td>{version.annotation_count}</td><td>{version.box_count}</td><td><div className="small">{version.source_video_count ?? "–"} video/sesi</div><div className="small muted">{Object.entries(version.lighting_distribution || {}).map(([light, count]) => `${light}: ${count}`).join(" · ") || "Kondisi cahaya belum tercatat"}</div><div className="small muted">Training otomatis: {version.auto_training_status || (Number(version.source_video_count || 0) >= 3 ? "menunggu CUDA / jadwal" : "menunggu 3 sumber")}</div></td><td><Tag tone={version.status === "active" ? "ok" : "muted"}>{version.status}</Tag></td><td><div className="row wrap"><button className="btn btn-sm" disabled={annotationBusy || version.status === "active"} onClick={() => activateDatasetSnapshot(version.version_id)}>Aktifkan</button><a className="btn btn-sm" href={`/api/training/datasets/versions/${encodeURIComponent(version.version_id)}/export`} target="_blank" rel="noreferrer">Ekspor YOLOX/COCO ZIP</a><button className="btn btn-sm" disabled={droneEvaluationBusy || (version.source_video_count != null && version.source_video_count < 3)} onClick={() => startDroneEvaluation(version.version_id)}>Evaluasi held-out</button><button className="btn btn-sm btn-primary" disabled={yoloxTrainingBusy || yoloxTraining.running || rtdetrTrainingBusy || rtdetrTraining.running || (version.source_video_count != null && version.source_video_count < 3)} onClick={() => startYoloxFineTune(version.version_id)}>Fine-tune YOLOX-S</button><button className="btn btn-sm" disabled={rtdetrTrainingBusy || rtdetrTraining.running || yoloxTraining.running || (version.source_video_count != null && version.source_video_count < 3)} onClick={() => startRTDETRv4FineTune(version.version_id)}>Fine-tune RT-DETRv4-S</button></div></td></tr>)}
        </tbody></table></div> : <p className="small muted">Belum ada versi dataset. Simpan dan setujui anotasi terlebih dahulu.</p>}
        <div className="ai-form-grid" style={{ marginTop: 12 }}>
          <Field label="Epoch fine-tuning YOLOX-S"><input type="number" min="5" max="300" value={yoloxEpochs} onChange={(e) => setYoloxEpochs(Math.max(5, Math.min(300, Number(e.target.value) || 30)))} /></Field>
          <Field label="Batch size"><select value={yoloxBatchSize} onChange={(e) => setYoloxBatchSize(Number(e.target.value))}><option value={1}>1 · RAM rendah</option><option value={2}>2</option><option value={4}>4</option><option value={8}>8</option><option value={16}>16 · butuh memori besar</option></select></Field>
        </div>
        {rtdetrTraining.active_job && <Notice tone={rtdetrTraining.active_job.status === "failed" ? "err" : "info"} title={`RT-DETRv4-S ${rtdetrTraining.active_job.stage || rtdetrTraining.active_job.status}`}>
          <div className="small">{rtdetrTraining.active_job.status} · {rtdetrTraining.active_job.progress || 0}% · {rtdetrTraining.active_job.job_id}</div>
          {rtdetrTraining.active_job.error && <div className="small">{rtdetrTraining.active_job.error}</div>}
          {rtdetrTraining.active_job.log_tail && <pre className="small" style={{ maxHeight: 180, overflow: "auto", whiteSpace: "pre-wrap" }}>{rtdetrTraining.active_job.log_tail}</pre>}
        </Notice>}
        {rtdetrTraining.jobs?.filter((job) => job.status === "completed").slice(0, 3).map((job) => <Notice key={job.job_id} tone="ok" title={`RT-DETRv4-S candidate: ${job.job_id}`}>
          <div className="small">Checkpoint: {job.checkpoint || "—"}</div>
          <div className="small">ONNX: {job.onnx_export?.status || "belum diekspor"} · decoder kompatibel: {job.onnx_export?.production_decoder_compatible ? "ya" : "belum"}</div>
          <div className="small muted">{job.production_promotion || "held_for_independent_drone_evaluation"}. Kandidat tidak menggantikan model produksi secara otomatis.</div>
        </Notice>)}
        {yoloxTraining.active_job && <Notice tone={yoloxTraining.active_job.status === "failed" ? "err" : "info"} title={`YOLOX ${yoloxTraining.active_job.stage || yoloxTraining.active_job.status}`}>
          <div className="small">{yoloxTraining.active_job.status} · {yoloxTraining.active_job.progress || 0}% · {yoloxTraining.active_job.job_id}</div>
          {yoloxTraining.active_job.error && <div className="small">{yoloxTraining.active_job.error}</div>}
          {yoloxTraining.active_job.log_tail && <pre className="small" style={{ maxHeight: 180, overflow: "auto", whiteSpace: "pre-wrap" }}>{yoloxTraining.active_job.log_tail}</pre>}
        </Notice>}
        {yoloxTraining.jobs?.filter((job) => job.status === "completed").slice(0, 3).map((job) => <Notice key={job.job_id} tone="ok" title={`Model kandidat: ${job.job_id}`}>
          <div className="small">Precision@IoU50: {job.metrics?.precision_iou50_mean == null ? "–" : `${(job.metrics.precision_iou50_mean * 100).toFixed(1)}%`} · Recall@IoU50: {job.metrics?.recall_iou50_mean == null ? "–" : `${(job.metrics.recall_iou50_mean * 100).toFixed(1)}%`} · mAP50-95: {job.metrics?.mAP_50_95 == null ? "–" : `${(job.metrics.mAP_50_95 * 100).toFixed(1)}%`} · mAP50: {job.metrics?.mAP_50 == null ? "–" : `${(job.metrics.mAP_50 * 100).toFixed(1)}%`}</div>
          <div className="small muted">{job.onnx_path} · {job.promotion_status || "pending review"}. Model belum menggantikan detector produksi.</div>
          {job.promotion_status !== "promoted" && <div className="row wrap" style={{ marginTop: 8 }}>
            <button className="btn btn-sm" onClick={() => registerYoloxCandidate(job, false)}>Daftarkan nonaktif</button>
            <button className="btn btn-sm btn-primary" onClick={() => registerYoloxCandidate(job, true)}>Daftarkan & aktifkan</button>
          </div>}
        </Notice>)}
        <Notice tone="info" title="Training detector lokal memerlukan NVIDIA CUDA">RT-DETRv4-S memakai LibreYOLO trainer publik dan checkpoint pretrained RT-DETRv4-S; YOLOX-S trainer lama tetap dipertahankan sebagai jalur fallback. Runtime terisolasi dipasang otomatis tanpa login. RT-DETRv4-S training memakai CUDA 12.1, split train/validation/test per video sumber, dan test split tidak disentuh saat training. Kandidat RT-DETRv4-S ditahan sampai evaluasi drone independen serta kontrak ONNX lulus. Runtime YOLOX/PyTorch CUDA 11.8 dipasang otomatis dalam virtual environment terisolasi ketika kamu menekan Fine-tune. Model hasil training hanya menjadi kandidat YOLOX fallback dan tidak menggantikan RT-DETRv4-S utama sebelum validasi independen dan persetujuan operator. Tidak perlu akun atau API key, tetapi perlu GPU NVIDIA, driver kompatibel, Python 3.11/3.12, ruang disk dan VRAM yang cukup. Model baru hanya menjadi kandidat; operator harus meninjau precision, recall, mAP dan menguji video representatif sebelum mengaktifkannya. Inferensi tetap dapat berjalan di CPU.</Notice>
        <Notice tone="info" title="Versioning aman untuk model produksi">Snapshot dataset bersifat immutable. Pembagian train/validation/test dilakukan per video sumber untuk mencegah frame berdekatan bocor ke split lain. Augmentasi pencahayaan ringan hanya pada train. Bobot produksi tidak berubah otomatis.</Notice>
      </Card>

      <Card id="ai-drone-evaluation-lab" title="Drone Dataset Evaluation Lab · Held-out Quality Regression">
        <p className="small muted">Evaluasi detector lokal pada test split yang dipisahkan berdasarkan video/sesi sumber, bukan frame acak. Run memakai anotasi berstatus approved, mengecualikan augmentasi sintetis, dan tidak mengubah model produksi. Setelah baseline ditetapkan, setiap run berikutnya otomatis diperiksa terhadap toleransi penurunan precision, recall, mAP50, dan mAP50:95.</p>
        <div className="row wrap" style={{ marginBottom: 10 }}>
          <button className="btn" disabled={droneEvaluationBusy} onClick={loadDroneEvaluation}>Refresh hasil evaluasi</button>
          <Tag tone="muted">Split per video · test-only</Tag>
          <Tag tone="muted">mAP50 · mAP50:95 · AP-small · p95/latency</Tag>
        </div>
        {(droneEvaluation.runs || []).length ? <div className="table-scroll"><table className="table table-compact"><thead><tr><th>Run / Dataset</th><th>Status</th><th>Model & runtime</th><th>Metrik held-out</th><th>Regression</th><th>Aksi</th></tr></thead><tbody>
          {droneEvaluation.runs.slice(0, 12).map((run) => {
            const metrics = run.result?.metrics || {};
            const regression = run.result?.regression || {};
            const baseline = droneEvaluation.baselines?.[run.dataset_version_id];
            const canBaseline = run.status === "completed" && metrics.evaluation_complete === true && Number(metrics.test_images || 0) >= 20 && Number(metrics.dataset_source_video_groups || 0) >= 5;
            return <tr key={run.run_id}>
              <td><b>{run.run_id}</b><div className="small muted">{run.dataset_version_id}</div><div className="small muted">{new Date(Number(run.created_at || 0) * 1000).toLocaleString("id-ID")}</div></td>
              <td><Tag tone={run.status === "completed" ? "ok" : run.status === "failed" ? "danger" : "muted"}>{run.status}</Tag><div className="small muted">{run.stage || "–"} · {Math.round(Number(run.progress || 0) * 100)}%</div>{run.error && <div className="small" style={{ color: "var(--danger, #d44)" }}>{run.error}</div>}</td>
              <td>{run.result?.model?.name || metrics.model_name || "–"}<div className="small muted">{run.result?.model?.runtime || metrics.model_runtime || "–"}</div></td>
              <td><div className="small">mAP50: {metrics.mAP_50 == null ? "–" : `${(metrics.mAP_50 * 100).toFixed(1)}%`} · mAP50:95: {metrics.mAP_50_95 == null ? "–" : `${(metrics.mAP_50_95 * 100).toFixed(1)}%`}</div><div className="small">Precision: {metrics.precision_iou50_mean == null ? "–" : `${(metrics.precision_iou50_mean * 100).toFixed(1)}%`} · Recall: {metrics.recall_iou50_mean == null ? "–" : `${(metrics.recall_iou50_mean * 100).toFixed(1)}%`}</div><div className="small muted">{metrics.test_images || 0} frame test · {metrics.test_annotations || 0} GT · AP-small {metrics.AP_small_50 == null ? "–" : `${(metrics.AP_small_50 * 100).toFixed(1)}%`}</div></td>
              <td><Tag tone={regression.status === "regressed" ? "err" : regression.status === "passed" ? "ok" : "muted"}>{regression.status || "–"}</Tag><div className="small muted">{regression.message || (baseline ? "Baseline tersedia" : "Baseline belum ditetapkan")}</div></td>
              <td><button className="btn btn-sm" disabled={!canBaseline} onClick={() => setDroneEvaluationBaseline(run.run_id)}>{baseline?.run_id === run.run_id ? "Baseline aktif" : "Tetapkan baseline"}</button></td>
            </tr>;
          })}
        </tbody></table></div> : <Notice tone="info" title="Belum ada hasil evaluasi held-out">Pilih tombol Evaluasi held-out pada versi dataset dengan minimal tiga video/sesi independen. Untuk baseline yang layak, gunakan setidaknya 20 frame test dan lima sumber video independen.</Notice>}
        <Notice tone="info" title="Gerbang mutu bersifat konservatif">Baseline hanya dapat ditetapkan dari evaluasi lengkap dengan ukuran test minimum. Jika baseline belum ada, sistem tidak mengklaim lulus regression. Model yang turun di luar toleransi ditahan dari auto-promotion; hasil tetap tersedia untuk analisis dan review.</Notice>
      </Card>

      <Card id="ai-feedback" title="Feedback operator dan dataset evaluasi">
        <p className="small muted">Catatan verifikasi, koreksi titik/waktu/arah, penolakan kandidat, dan label kondisi lalu lintas adalah data feedback untuk evaluasi/training lanjutan. Data ini bukan otomatis menjadi bobot model.</p>
        <div className="row wrap"><b>{d.dataset?.feedback_records ?? 0} rekaman koreksi</b><button className="btn" onClick={exportFeedback}>Ekspor dataset operator (JSONL)</button></div>
      </Card>
    </div>
  );
}
