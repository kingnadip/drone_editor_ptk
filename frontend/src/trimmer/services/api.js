// Klien API modul Drone Video Trimmer (Drone Video Platform). Semua permintaan ke backend lokal (127.0.0.1).
const BASE = "/api";

async function request(method, path, body, opts = {}) {
  const init = { method, headers: {} };
  const controller = new AbortController();
  const timeoutMs = Math.max(1000, Number(opts.timeoutMs || 20000));
  let timedOut = false;
  const timeoutId = window.setTimeout(() => { timedOut = true; controller.abort(); }, timeoutMs);
  const externalSignal = opts.signal;
  const abortFromExternal = () => controller.abort(externalSignal?.reason);
  if (externalSignal) {
    if (externalSignal.aborted) abortFromExternal();
    else externalSignal.addEventListener("abort", abortFromExternal, { once: true });
  }
  init.signal = controller.signal;
  if (body instanceof FormData) {
    init.body = body;
  } else if (body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  let res;
  let text;
  try {
    // Keep the deadline active until the response body has been consumed.
    // Clearing it immediately after fetch() only guarded response headers and
    // allowed stalled/large JSON bodies to hang the Transport Intelligence UI.
    res = await fetch(BASE + path, init);
    text = await res.text();
  } catch (error) {
    if (externalSignal?.aborted) {
      const aborted = new Error("Permintaan dibatalkan karena modul/rute ditinggalkan.");
      aborted.name = "AbortError";
      throw aborted;
    }
    if (timedOut || error?.name === "AbortError") throw new Error(`Permintaan ${path} melewati batas waktu ${Math.round(timeoutMs / 1000)} detik.`);
    throw error;
  } finally {
    window.clearTimeout(timeoutId);
    if (externalSignal) externalSignal.removeEventListener("abort", abortFromExternal);
  }
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = text;
  }
  if (!res.ok) {
    let msg = data && data.detail ? data.detail : `HTTP ${res.status}`;
    if (Array.isArray(msg)) msg = msg.map((d) => `${(d.loc || []).join(".")}: ${d.msg}`).join("; ");
    const err = new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
    err.status = res.status;
    throw err;
  }
  return data;
}

export function uploadWithProgress(path, formData, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", BASE + path);
    xhr.upload.onprogress = (e) => e.lengthComputable && onProgress && onProgress(e.loaded / e.total);
    xhr.onload = () => {
      let data = null;
      try { data = JSON.parse(xhr.responseText); } catch { data = xhr.responseText; }
      if (xhr.status >= 200 && xhr.status < 300) resolve(data);
      else reject(new Error((data && data.detail) || `HTTP ${xhr.status}`));
    };
    xhr.onerror = () => reject(new Error("Layanan lokal belum memberikan respons"));
    xhr.send(formData);
  });
}

const get = (p, opts) => request("GET", p, undefined, opts);
const post = (p, b) => request("POST", p, b ?? {});
const patch = (p, b) => request("PATCH", p, b);
const del = (p) => request("DELETE", p);

export const api = {
  health: (opts) => get("/health", opts),
  systemDiagnostics: (opts) => get("/system/diagnostics", opts),
  storageIntegrity: (opts) => get("/system/storage-integrity", { timeoutMs: 20000, ...opts }),
  systemOperationsHealth: (opts) => get("/system/operations-health", opts),
  systemProcessControl: (opts) => get("/system/process-control", opts),
  systemProcessAction: (action) => post(`/system/process-control/${encodeURIComponent(action)}`),
  systemRuntimeCapabilities: (opts) => get("/system/runtime-capabilities", opts),
  systemJobs: (limit = 60, opts) => get(`/system/jobs?limit=${limit}`, opts),
  storageCleanupPreview: () => get("/storage/cleanup-preview"),
  storageCleanup: (body) => post("/storage/cleanup", body),
  retryFailedBatch: (id) => post(`/system/batches/${id}/retry-failed`),
  retryExport: (id) => post(`/system/exports/${id}/retry`),
  retryDownload: (batchId, jobId) => post(`/downloader/batches/${encodeURIComponent(batchId)}/jobs/${encodeURIComponent(jobId)}/retry`),
  meta: () => get("/meta"),
  dashboard: (opts) => get("/dashboard", opts),
  hardware: (refresh = false, opts) => get(`/hardware?refresh=${refresh}`, opts),
  settings: (opts) => get("/settings", opts),
  updateSettings: (values) => patch("/settings", { values }),
  templates: (opts) => get("/templates", opts),
  template: (code, opts) => get(`/templates/${code}`, opts),

  projects: (opts) => get("/projects", opts),
  project: (id, opts) => get(`/projects/${id}`, opts),
  createProject: (b) => post("/projects", b),
  updateProject: (id, b) => patch(`/projects/${id}`, b),
  deleteProject: (id, deleteExports = false, deleteSourceMedia = false) => del(`/projects/${id}?delete_exports=${!!deleteExports}&delete_source_media=${!!deleteSourceMedia}`),

  trimmerQueueStatus: (opts) => get("/trimmer/queue-status", opts),
  trimmerQueueLive: (signal) => get("/trimmer/queue-live", { signal }),
  batches: (projectId, opts) => get(`/batches${projectId ? `?project_id=${projectId}` : ""}`, opts),
  batch: (id, opts) => get(`/batches/${id}`, opts),
  createBatch: (b) => post("/batches", b),
  updateBatch: (id, b) => patch(`/batches/${id}`, b),
  deleteBatch: (id, deleteExports = false, deleteSourceMedia = false) => del(`/batches/${id}?delete_exports=${!!deleteExports}&delete_source_media=${!!deleteSourceMedia}`),
  batchZipSummary: (id) => get(`/batches/${id}/zip/summary`),
  batchZipUrl: (id) => `${BASE}/batches/${id}/zip`,
  projectZipSummary: (id) => get(`/projects/${id}/zip/summary`),
  projectZipUrl: (id) => `${BASE}/projects/${id}/zip`,
  startBatch: (id) => post(`/batches/${id}/start`),
  pauseBatch: (id) => post(`/batches/${id}/pause`),
  resumeBatch: (id) => post(`/batches/${id}/resume`),
  cancelBatch: (id) => post(`/batches/${id}/cancel`),
  markReviewed: (id) => post(`/batches/${id}/mark-reviewed`),
  items: (id, opts) => get(`/batches/${id}/items`, opts),
  report: (id) => get(`/batches/${id}/report`),
  uploadVideos: (id, files, onProgress) => {
    const fd = new FormData();
    files.forEach((f) => fd.append("files", f, f.name));
    return uploadWithProgress(`/batches/${id}/videos`, fd, onProgress);
  },
  addPaths: (id, paths) => post(`/batches/${id}/videos/paths`, { paths }),
  removeVideo: (bid, vid) => del(`/batches/${bid}/videos/${vid}`),
  reorderVideos: (bid, ids) => post(`/batches/${bid}/videos/reorder`, { ids }),
  buildFinals: (bid) => post(`/batches/${bid}/final-videos`),
  batchFinals: (bid, opts) => get(`/batches/${bid}/final-videos`, opts),
  exportAll: (bid, includeIndividual) => post(`/batches/${bid}/export-all?include_individual=${!!includeIndividual}`),

  video: (id, opts) => get(`/videos/${id}`, opts),
  updateVideo: (id, b) => patch(`/videos/${id}`, b),
  analyze: (id) => post(`/videos/${id}/analyze`),
  setReviewed: (id, reviewed = true) => post(`/videos/${id}/reviewed?reviewed=${!!reviewed}`),
  verifyAll: (id) => post(`/videos/${id}/verify-all`),
  verifyAllBatch: (bid) => post(`/batches/${bid}/verify-all`),
  candidates: (id, opts = {}) => {
    const { includeDeleted = false, ...requestOpts } = opts || {};
    return get(`/videos/${id}/candidates${includeDeleted ? "?include_deleted=true" : ""}`, requestOpts);
  },
  addCandidate: (id, b) => post(`/videos/${id}/candidates`, b),
  updateCandidate: (id, b) => patch(`/candidates/${id}`, b),
  approveCandidate: (id) => post(`/candidates/${id}/approve`),
  rejectCandidate: (id) => post(`/candidates/${id}/reject`),
  restoreCandidate: (id) => post(`/candidates/${id}/restore`),
  resetCandidate: (id) => post(`/candidates/${id}/reset`),
  deleteCandidate: (id) => del(`/candidates/${id}`),
  streamUrl: (id, proxy = true) => `${BASE}/videos/${id}/stream?proxy=${proxy}`,
  createEnhancementPreview: (id) => post(`/enhancement/videos/${id}/preview`),
  enhancementPreviewUrl: (previewId, kind) => `${BASE}/enhancement/previews/${previewId}/${kind}`,
  selectEnhancement: (id, body) => post(`/enhancement/videos/${id}/selection`, body),
  thumbUrl: (id, t) => `${BASE}/videos/${id}/thumbnail?t=${t}`,

  createGroup: (b) => post("/location-groups", b),
  group: (id) => get(`/location-groups/${id}`),
  updateGroup: (id, b) => patch(`/location-groups/${id}`, b),
  deleteGroup: (id) => del(`/location-groups/${id}`),

  finals: (q = "") => get(`/final-videos${q}`),
  createFinal: (b) => post("/final-videos", b),
  final: (id, opts) => get(`/final-videos/${id}`, opts),
  updateFinal: (id, b) => patch(`/final-videos/${id}`, b),
  selectSegments: (id) => post(`/final-videos/${id}/select-segments`),
  addSegment: (id, b) => post(`/final-videos/${id}/segments`, b),
  updateSegment: (fid, sid, b) => patch(`/final-videos/${fid}/segments/${sid}`, b),
  deleteSegment: (fid, sid) => del(`/final-videos/${fid}/segments/${sid}`),
  resetSegment: (fid, sid) => post(`/final-videos/${fid}/segments/${sid}/reset`),
  replaceSegment: (fid, sid, candidate_id) => post(`/final-videos/${fid}/segments/${sid}/replace`, { candidate_id }),
  reorderSegments: (fid, ids) => post(`/final-videos/${fid}/reorder`, { ids }),
  setAllocations: (fid, allocations) => post(`/final-videos/${fid}/allocations`, { allocations }),
  exportFinal: (fid, kind = "final") => post(`/final-videos/${fid}/export`, { kind }),
  previewFinal: (fid) => post(`/final-videos/${fid}/preview`),
  exportInfo: (fid, opts) => get(`/final-videos/${fid}/export-info`, opts),

  exports: (opts) => get("/exports", opts),
  exportJob: (id) => get(`/exports/${id}`),
  downloadUrl: (id, index) => `${BASE}/exports/${id}/download${index != null ? `?index=${index}` : ""}`,
  exportStreamUrl: (id) => `${BASE}/exports/${id}/stream`,
  openFolder: (path) => post("/open-folder", { path }),

  // integrasi Drone Video Downloader -> Trimmer
  downloads: () => get("/integration/downloads"),
  mediaLibrary: () => get("/integration/library"),
  scanFolder: (path) => get(`/integration/folder?path=${encodeURIComponent(path)}`),
  importDownloads: (bid, body) => post(`/integration/batches/${bid}/import`, body),
  batchFromDownload: (body) => post("/integration/batch-from-download", body),
  pickFolder: (initial) => post("/downloader/local/pick", { initial: initial || null }),

  models: () => get("/models"),
  retryPretrainedInstall: () => post("/models/pretrained/retry-install"),
  retryDetectorModels: () => post("/models/detector/retry"),
  temporalVideoModels: () => get("/models/temporal-video"),
  retryTemporalVideoModels: () => post("/models/temporal-video/retry"),
  uploadModel: (fd, onProgress) => uploadWithProgress("/models/upload", fd, onProgress),
  installDefaultOnnx: (license_acknowledged) => post("/models/install-default", { license_acknowledged }),
  addModel: (b) => post("/models", b),
  updateModel: (id, b) => patch(`/models/${id}`, b),
  exportDataset: () => post("/dataset/export"),
  trainingSummary: () => get("/training"),
  trainingPipelineStatus: () => get("/training/pipeline/status"),
  uploadTrainingExample: (fd, onProgress) => uploadWithProgress("/training/examples", fd, onProgress),
  listReferenceImports: () => get("/training/reference-imports"),
  listReferenceImportItems: (jobId, offset = 0, limit = 200) => get(`/training/reference-imports/${encodeURIComponent(jobId)}/items?offset=${offset}&limit=${limit}`),
  createReferenceImport: (body) => post("/training/reference-imports", body),
  retryReferenceImport: (id) => post(`/training/reference-imports/${encodeURIComponent(id)}/retry`, {}),
  reviewReferenceImportItem: (jobId, videoId, body) => post(`/training/reference-imports/${encodeURIComponent(jobId)}/items/${encodeURIComponent(videoId)}/review`, body),
  labelReferenceShotQuality: (jobId, videoId, body) => post(`/training/reference-imports/${encodeURIComponent(jobId)}/items/${encodeURIComponent(videoId)}/shot-quality-label`, body),
  shotQualitySummary: () => get("/training/shot-quality"),
  uploadShotQualityExample: (fd, onProgress) => uploadWithProgress("/training/shot-quality/examples", fd, onProgress),
  startShotQualityTraining: (body) => post("/training/shot-quality/train", body),
  shotQualityTrainingStatus: () => get("/training/shot-quality/training/status"),
  deleteTrainingExample: (id, confirmation) => request("DELETE", `/training/examples/${id}`, { confirmation }),
  reindexTraining: () => post("/training/reindex"),
  exportReferenceDataset: () => get("/training/export"),
  annotationWorkspace: () => get("/training/annotation-workspace"),
  listAnnotations: () => get("/training/annotations"),
  saveAnnotation: (body) => post("/training/annotations", body),
  autoLabelAnnotation: (body) => post("/training/annotations/auto-label", body),
  listDatasetVersions: () => get("/training/datasets/versions"),
  droneEvaluationRuns: () => get("/training/evaluation/runs"),
  startDroneEvaluation: (datasetVersionId, modelConfigId = null) => post("/training/evaluation/runs", {
    dataset_version_id: datasetVersionId, ...(modelConfigId ? { model_config_id: Number(modelConfigId) } : {}),
  }),
  setDroneEvaluationBaseline: (runId) => post(`/training/evaluation/runs/${encodeURIComponent(runId)}/set-baseline`, {}),
  yoloxTrainingStatus: () => get("/training/yolox/training/status"),
  startYoloxTraining: (versionId, body) => post(`/training/datasets/versions/${encodeURIComponent(versionId)}/train-yolox`, body),
  rtdetrv4TrainingStatus: () => get("/training/rtdetrv4/training/status"),
  startRTDETRv4Training: (versionId, body) => post(`/training/datasets/versions/${encodeURIComponent(versionId)}/train-rtdetrv4`, body),
  promoteYoloxModel: (jobId, body) => post(`/training/yolox/jobs/${encodeURIComponent(jobId)}/promote`, body),
  createDatasetVersion: (body) => post("/training/datasets/versions", body),
  activateDatasetVersion: (versionId) => post(`/training/datasets/versions/${encodeURIComponent(versionId)}/activate`),
  aiConnectors: () => get("/ai/connectors"),
  updateAIConnectors: (b) => request("PUT", "/ai/connectors/settings", b),
  testAIConnector: () => post("/ai/connectors/test"),
  repairAIConnector: () => post("/ai/connectors/repair"),
  ollamaModels: () => get("/ai/connectors/models"),
  normalizeMonitoringMetadata: (body) => post("/intelligence/metadata/normalize", body),
  monitoringMetadataQueue: (limit = 200) => get(`/intelligence/metadata/queue?limit=${limit}`),
  enqueueMonitoringMetadataLibrary: (body = {}) => post("/intelligence/metadata/queue", { library_limit: 500, ...body }),
  retryMonitoringMetadataVideo: (videoId) => post(`/intelligence/metadata/retry/${encodeURIComponent(videoId)}`),
  retryFailedMonitoringMetadata: () => post("/intelligence/metadata/retry-failed"),
  compareMonitoringEvents: (body) => post("/intelligence/metadata/compare", body),
  intelligenceVideos: (limit = 80) => get(`/intelligence/videos?limit=${limit}&include_queue_status=false`),
  aiAnalysisQueue: (limit = 60) => get(`/analysis/queue?limit=${Math.max(1, Math.min(100, Number(limit) || 60))}`),
  scanAIAnalysisLibrary: () => post("/analysis/scan"),
  aiAnalysisReport: (key) => get(`/analysis/reports/${encodeURIComponent(key)}`, { timeoutMs: 45000 }),
  trafficVideoFrameUrl: (videoId, timeS = 0, catalog = "source_videos") => `${BASE}/intelligence/videos/${encodeURIComponent(videoId)}/frame?time_s=${encodeURIComponent(timeS)}&video_catalog=${encodeURIComponent(catalog)}`,
  trafficCalibrations: () => get("/intelligence/calibrations"),
  transportAIRuntime: () => get("/intelligence/ai-runtime", { timeoutMs: 20000 }),
  prepareTransportAIRuntime: () => post("/intelligence/ai-runtime/prepare"),
  roadReferences: (nodeKey = "") => get(`/intelligence/road-references${nodeKey ? `?node_key=${encodeURIComponent(nodeKey)}` : ""}`),
  saveRoadReference: (body) => post("/intelligence/road-references", body),
  getRoadReference: (nodeKey, sceneKey = "scene_001") => get(`/intelligence/road-references/${encodeURIComponent(nodeKey)}/${encodeURIComponent(sceneKey)}`),
  deleteRoadReference: (nodeKey, sceneKey = "scene_001") => del(`/intelligence/road-references/${encodeURIComponent(nodeKey)}/${encodeURIComponent(sceneKey)}`),
  saveTrafficCalibration: (body) => post("/intelligence/calibrations", body),
  getTrafficCalibration: (nodeKey) => get(`/intelligence/calibrations/${encodeURIComponent(nodeKey)}`),
  deleteTrafficCalibration: (nodeKey) => del(`/intelligence/calibrations/${encodeURIComponent(nodeKey)}`),
  startTrafficAnalysis: (body) => post("/intelligence/traffic/analyze", body),
  trafficAnalysisJob: (jobId) => get(`/intelligence/traffic/jobs/${encodeURIComponent(jobId)}`),
  trafficAnalysisJobStatus: (jobId) => get(`/intelligence/traffic/jobs/${encodeURIComponent(jobId)}/status`),
  trafficAnalysisReport: (jobId) => get(`/intelligence/traffic/jobs/${encodeURIComponent(jobId)}/report`, { timeoutMs: 60000 }),
  autonomousTransport: () => get("/intelligence/traffic/autonomous"),
  autonomousTransportExportUrl: (id, kind) => `${BASE}/intelligence/traffic/autonomous/${encodeURIComponent(id)}/${encodeURIComponent(kind)}`,
  trafficReports: (nodeKey = "") => get(`/intelligence/traffic/reports${nodeKey ? `?node_key=${encodeURIComponent(nodeKey)}` : ""}`),
  saveTrafficFeedback: (jobId, body) => post(`/intelligence/traffic/jobs/${encodeURIComponent(jobId)}/feedback`, body),
  exportTrafficReportUrl: (jobId) => `${BASE}/intelligence/traffic/jobs/${encodeURIComponent(jobId)}/export.xlsx`,
  preanalysisDuplicateReviews: (limit = 200) => get(`/intelligence/duplicates/preanalysis-review?limit=${limit}`),
  decidePreanalysisDuplicate: (reviewId, decision, note = "") => post(`/intelligence/duplicates/preanalysis-review/${encodeURIComponent(reviewId)}`, { decision, note }),
  strategyDuplicateReviews: (limit = 200) => get(`/intelligence/duplicates/strategy-review?limit=${limit}`),
  decideStrategyDuplicate: (reviewId, decision, note = "") => post(`/intelligence/duplicates/strategy-review/${encodeURIComponent(reviewId)}`, { decision, note }),
  duplicateQueue: (limit = 200) => get(`/intelligence/duplicates/queue?limit=${limit}`),
  enqueueDuplicateLibrary: (body = {}) => post("/intelligence/duplicates/queue", { library_limit: 500, ...body }),
  duplicateReports: (limit = 200) => get(`/intelligence/duplicates/reports?limit=${limit}`),
  duplicateReport: (videoId) => get(`/intelligence/duplicates/reports/${encodeURIComponent(videoId)}`),
  retryDuplicateVideo: (videoId) => post(`/intelligence/duplicates/retry/${encodeURIComponent(videoId)}`),
  retryFailedDuplicates: () => post("/intelligence/duplicates/retry-failed"),
  scanVisualDuplicates: (body) => post("/intelligence/duplicates/fingerprint-scan", body),
};

// ---------------------------------------------------------------- format
export const fmtSec = (s) => {
  if (s == null || isNaN(s)) return "–";
  const sign = s < 0 ? "-" : "";
  s = Math.abs(s);
  const m = Math.floor(s / 60);
  const sec = s - m * 60;
  return `${sign}${m}:${sec.toFixed(1).padStart(4, "0")}`;
};
export const fmtDur = (s) => {
  if (s == null) return "–";
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = Math.round(s % 60);
  return h ? `${h}j ${m}m ${sec}d` : m ? `${m}m ${sec}d` : `${sec}d`;
};
export const fmtBytes = (b) => {
  if (!b) return "–";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (b >= 1024 && i < u.length - 1) { b /= 1024; i++; }
  return `${b.toFixed(i > 1 ? 1 : 0)} ${u[i]}`;
};
export const fmtDate = (iso) => (iso ? new Date(iso).toLocaleString("id-ID") : "–");
export const dirLabel = (d) => (d === "return" ? "Kembali" : d === "outbound" ? "Pergi" : "–");
export const pointLabel = (s) => (s.point_code ? `T${s.point_code}${s.direction === "return" ? "↩" : ""}` : "Isi");
export const infoSourceLabel = (src) => ({ downloader: "Drone Video Downloader", upload: "manual", path: "manual" }[src] || "manual");
export const tripLabel = (m) => (m === "round_trip" ? "Pergi dan kembali" : "Pergi saja");
export const parseTime = (v) => {
  // terima "75.5", "1:15.5", atau "0:01:15"
  if (typeof v === "number") return v;
  const parts = String(v).trim().split(":").map(Number);
  if (parts.some(isNaN)) return NaN;
  return parts.reduce((acc, x) => acc * 60 + x, 0);
};
