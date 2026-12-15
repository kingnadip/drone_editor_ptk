const ppro = require("premierepro");
const API = "http://127.0.0.1:8000/api/adobe";
let timer = null;
let busy = false;
let stopped = true;
let activeJobId = null;

const $ = (id) => document.getElementById(id);
function log(message) {
  const stamp = new Date().toLocaleTimeString();
  const box = $("logBox");
  box.textContent = `[${stamp}] ${message}\n` + box.textContent;
  box.textContent = box.textContent.slice(0, 7000);
}
function setText(id, value) { $(id).textContent = value; }
async function api(path, method = "GET", body = null) {
  const opts = { method, headers: { "Accept": "application/json" } };
  if (body !== null) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const response = await fetch(`${API}${path}`, opts);
  const text = await response.text();
  let payload = {};
  try { payload = text ? JSON.parse(text) : {}; } catch (_) {}
  if (!response.ok) throw new Error(payload.detail || `${response.status} ${response.statusText}`);
  return payload;
}
async function jobStatus(jobId, status, extra = {}) {
  return api(`/jobs/${encodeURIComponent(jobId)}/status`, "POST", { status, ...extra });
}

async function waitForImportedClip(project, clipPath) {
  for (let attempt = 0; attempt < 15; attempt++) {
    const matches = await ppro.ClipProjectItem.findItemsMatchingMediaPath(clipPath, false);
    if (matches && matches.length) return matches[0];
    await new Promise(resolve => setTimeout(resolve, 1000));
  }
  throw new Error(`Media tidak ditemukan setelah import: ${clipPath}`);
}


async function applyMappedMogrtText(project, sequence, bindings, textFields) {
  for (const binding of bindings) {
    const value = textFields[binding.field];
    if (value === undefined || value === null) continue;
    const track = await sequence.getVideoTrack(Number(binding.track_index ?? 1));
    const items = track.getTrackItems(ppro.Constants.TrackItemType.Clip, false) || [];
    let target = null;
    for (const item of items) {
      const name = await item.getName();
      if (name === binding.clip_name || name.includes(binding.clip_name)) { target = item; break; }
    }
    if (!target) { log(`MOGRT tidak ditemukan: ${binding.clip_name}`); continue; }
    const chain = await target.getComponentChain();
    let paramFound = false;
    for (let ci = 0; ci < chain.getComponentCount(); ci++) {
      const component = chain.getComponentAtIndex(ci);
      const componentName = await component.getDisplayName();
      if (binding.component_name && componentName !== binding.component_name) continue;
      for (let pi = 0; pi < component.getParamCount(); pi++) {
        const param = component.getParam(pi);
        if (binding.param_name && param.displayName !== binding.param_name) continue;
        const text = new ppro.MogrtText();
        text.setText(String(value));
        const keyframe = param.createKeyframe(text);
        const action = param.createSetValueAction(keyframe, true);
        project.lockedAccess(() => project.executeTransaction(tx => tx.addAction(action), `DroneVision MOGRT ${binding.field}`));
        paramFound = true;
        break;
      }
      if (paramFound) break;
    }
    if (!paramFound) log(`Parameter MOGRT tidak ditemukan untuk field ${binding.field}`);
  }
}

async function processJob(job) {
  activeJobId = job.id;
  setText("jobState", job.id);
  try {
    if (!job.clip_path || !job.template_path || !job.project_copy_path || !job.output_path) {
      throw new Error("Manifest job tidak lengkap (clip/template/project/output path).");
    }
    await jobStatus(job.id, "opened", { message: "Membuka salinan template Premiere." });
    const project = await ppro.Project.open(job.project_copy_path, {});
    const sequences = await project.getSequences();
    const sequence = (sequences || []).find(item => item.name === job.sequence_name);
    if (!sequence) throw new Error(`Sequence '${job.sequence_name}' tidak ditemukan pada template.`);

    const root = await project.getRootItem();
    const extraPaths = (job.raw_paths || []).filter(Boolean).filter(p => p !== job.clip_path);
    // Import raw sources for project-bin/archive context; only the Trimmer-selected clip is placed on V1.
    if (extraPaths.length) {
      try { await project.importFiles(extraPaths, true, root, false); }
      catch (rawError) { log(`Peringatan: RAW tidak seluruhnya dapat diimpor: ${rawError}`); }
    }
    const importPaths = [job.clip_path];
    if (job.metadata_overlay_path) importPaths.push(job.metadata_overlay_path);
    const imported = await project.importFiles(importPaths, true, root, false);
    if (!imported) throw new Error("Premiere menolak import file video/grafis.");
    const clipItem = await waitForImportedClip(project, job.clip_path);
    const overlayItem = job.metadata_overlay_path ? await waitForImportedClip(project, job.metadata_overlay_path) : null;
    await jobStatus(job.id, "imported", { message: `Media masuk ke project: ${clipItem.name || job.clip_path}` });

    const opened = await project.openSequence(sequence);
    if (!opened) throw new Error(`Tidak dapat membuka sequence ${job.sequence_name}.`);
    const editor = ppro.SequenceEditor.getEditor(sequence);
    const duration = Math.max(1, Number(job.duration_seconds || 30));
    const start = ppro.TickTime.createWithSeconds(0);
    const end = ppro.TickTime.createWithSeconds(duration);

    // V1/A1 are reserved for the generated footage and its source audio.
    // V2+ and A2+ remain available for the Illustrator/MOGRT template graphics and music.
    project.lockedAccess(() => {
      project.executeTransaction((compoundAction) => {
        compoundAction.addAction(editor.createOverwriteItemAction(
          clipItem, start, Number(job.video_track_index ?? 0), Number(job.audio_track_index ?? 0)
        ));
        if (overlayItem) {
          compoundAction.addAction(editor.createOverwriteItemAction(
            overlayItem, start, Number(job.metadata_track_index ?? 2), Number(job.audio_track_index ?? 0)
          ));
        }
        compoundAction.addAction(sequence.createSetInPointAction(start));
        compoundAction.addAction(sequence.createSetOutPointAction(end));
      }, "DroneVision - isi template, metadata, dan footage otomatis");
    });
    // A still PNG may be inserted with Premiere's default still duration. Extend its
    // timeline end to the exact output duration so the metadata remains visible throughout.
    if (overlayItem) {
      const metadataTrack = await sequence.getVideoTrack(Number(job.metadata_track_index ?? 2));
      const metadataItems = metadataTrack.getTrackItems(ppro.Constants.TrackItemType.Clip, false) || [];
      let insertedOverlay = null;
      for (const item of metadataItems) {
        const itemName = await item.getName();
        if (itemName === overlayItem.name || itemName.includes(overlayItem.name || "AutoMetadata_")) {
          insertedOverlay = item;
          break;
        }
      }
      if (insertedOverlay && typeof insertedOverlay.createSetEndAction === "function") {
        project.lockedAccess(() => project.executeTransaction((tx) => {
          tx.addAction(insertedOverlay.createSetEndAction(end));
        }, "DroneVision - perpanjang metadata overlay"));
      } else {
        log("Peringatan: track item metadata tidak ditemukan untuk penyesuaian durasi; periksa V3/metadata track.");
      }
    }
    // Optional direct MOGRT text replacement. Requires Premiere 27.0+ and explicit bindings
    // in sequence_map.json. The text manifest remains alongside the project as the audit source.
    if (ppro.MogrtText && Array.isArray(job.mogrt_bindings) && job.mogrt_bindings.length) {
      await applyMappedMogrtText(project, sequence, job.mogrt_bindings, job.text_fields || {});
    }
    await project.save();
    await jobStatus(job.id, "rendering", { message: `Sequence ${job.sequence_name} siap; durasi ${duration} detik.` });

    const encoder = ppro.EncoderManager.getManager();
    const presetPath = job.preset_path || "";
    const exportOk = await encoder.exportSequence(
      sequence,
      ppro.Constants.ExportType.IMMEDIATELY,
      job.output_path,
      presetPath,
      true
    );
    if (!exportOk) throw new Error("Premiere mengembalikan status ekspor gagal.");
    await jobStatus(job.id, "export_submitted", { message: "Ekspor diserahkan ke Premiere; worker akan memvalidasi file hasil." });
    log(`Job ${job.id}: project dan timeline tersusun; ekspor dimulai.`);
  } catch (error) {
    const message = String(error && error.stack ? error.stack : error).slice(0, 2500);
    log(`GAGAL ${job.id}: ${message}`);
    try { await jobStatus(job.id, "failed", { error: message, message: "Plugin Premiere gagal; worker akan menyalin hasil Trimmer sebagai fallback." }); } catch (statusError) { log(`Gagal mengirim status error: ${statusError}`); }
  } finally {
    activeJobId = null;
    setText("jobState", "Tidak ada");
  }
}

async function pollQueue() {
  if (stopped || busy) return;
  busy = true;
  try {
    await api("/heartbeat", "POST", { source: "premiere-uxp" });
    const result = await api("/next");
    setText("backendState", "Terhubung");
    if (result.job) {
      log(`Job diterima: ${result.job.id}`);
      await processJob(result.job);
    }
  } catch (error) {
    setText("backendState", "Tidak terhubung");
    log(`Koneksi/worker error: ${error}`);
  } finally {
    busy = false;
  }
}

function start() {
  if (!stopped) return;
  stopped = false;
  setText("panelState", "Aktif");
  log("Polling antrean Premiere aktif (10 detik).");
  pollQueue();
  timer = setInterval(pollQueue, 10000);
}
function stop() {
  stopped = true;
  if (timer) clearInterval(timer);
  timer = null;
  setText("panelState", "Berhenti");
  log("Polling dihentikan. Job yang sedang berjalan tidak dibatalkan.");
}
async function testConnection() {
  try {
    const result = await api("/health");
    setText("backendState", "Terhubung");
    log(`Backend OK. Antrean ${result.queue}; sedang diproses ${result.processing}.`);
  } catch (error) {
    setText("backendState", "Tidak terhubung");
    log(`Tes koneksi gagal: ${error}`);
  }
}

$("startButton").addEventListener("click", start);
$("stopButton").addEventListener("click", stop);
$("testButton").addEventListener("click", testConnection);
log("DroneVision Premiere Bridge dimuat. Memulai antrean otomatis...");
// Saat panel UXP dibuka oleh Premiere, mulai polling otomatis. Task Scheduler
// tidak menjalankan Premiere secara headless; Premiere dan panel harus aktif.
setTimeout(() => start(), 1200);
