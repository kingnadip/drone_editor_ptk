import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Activity, AlertTriangle, Boxes, CheckCircle2, Cpu, Database, Download, Gauge, HardDrive, Layers3, Play, RefreshCw, ShieldCheck, Workflow } from "lucide-react";
import "./uaip-control-plane.css";
import DatasetManagerPanel from "./DatasetManagerPanel.jsx";
import TelegramDeliveryPanel from "./TelegramDeliveryPanel.jsx";

const API = "/api/v2";
async function request(path, options = {}, timeoutMs = 8000) {
  const timeoutSignal = typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function"
    ? AbortSignal.timeout(timeoutMs) : undefined;
  const response = await fetch(`${API}${path}`, {
    headers: { "Content-Type": "application/json" },
    cache: "no-store",
    ...options,
    ...(options.signal || !timeoutSignal ? {} : { signal: timeoutSignal }),
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.detail || `HTTP ${response.status}`);
  return body;
}
const formatBytes = (value) => value == null ? "—" : value >= 1024 ** 3 ? `${(value / 1024 ** 3).toFixed(1)} GB` : `${(value / 1024 ** 2).toFixed(0)} MB`;
const formatTime = (value) => value ? new Date(value * 1000).toLocaleString("id-ID") : "—";

function StatePill({ value }) {
  const state = String(value || "unknown").toLowerCase();
  const tone = ["ready", "succeeded", "installed", "validated", "production_ready"].includes(state) ? "ok"
    : ["failed", "quarantined", "blocked", "blocked_license", "blocked_platform", "license_review"].includes(state) ? "bad"
      : ["running", "installing", "downloading", "queued", "catalogued", "managed_by_bootstrap", "deferred_resource", "degraded", "pending", "waiting_retry", "running"].includes(state) ? "busy" : "neutral";
  return <span className={`uaip-state uaip-state-${tone}`}>{state.replaceAll("_", " ")}</span>;
}

export default function UAIPControlPlane() {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [filter, setFilter] = useState("all");
  const [modelCheck,setModelCheck]=useState(null),[modelBusy,setModelBusy]=useState("");
  async function checkModel(id){setModelBusy(id);setModelCheck(null);try{setModelCheck(await request(`/models/${encodeURIComponent(id)}/preflight`, {}, 30000));}catch(e){setModelCheck({model_id:id,error:e.message});}finally{setModelBusy("");}}

  const refreshingRef = useRef(false);
  const hasLoadedRef = useRef(false);
  const lastFullRefreshRef = useRef(0);
  const refresh = useCallback(async (forceFull = false) => {
    if (refreshingRef.current) return;
    refreshingRef.current = true;
    const firstLoad = !hasLoadedRef.current;
    if (firstLoad) setLoading(true);
    const failures = [];
    const dynamicEndpoints = [
      ["status", "/uaip/status", (value) => value],
      ["resources", "/resources", (value) => value],
      ["provisioning", "/provisioning/status", (value) => value],
      ["jobs", "/jobs?limit=40", (value) => value.jobs || []],
      ["bootstrap", "/bootstrap/status", (value) => value],
    ];
    try {
      const results = await Promise.allSettled(dynamicEndpoints.map(([, path]) => request(path)));
      const dynamicValues = {};
      results.forEach((result, index) => {
        const [key, , transform] = dynamicEndpoints[index];
        if (result.status === "fulfilled") dynamicValues[key] = transform(result.value);
        else failures.push(`${key}: ${result.reason?.message || result.reason || "request gagal"}`);
      });
      setData((current) => ({ ...(current || {}), ...dynamicValues }));
      hasLoadedRef.current = true;
      setLoading(false);

      const fullIsStale = Date.now() - lastFullRefreshRef.current > 300000;
      if (firstLoad || forceFull || fullIsStale) {
        const staticEndpoints = [
          ["models", "/models", (value) => value.models || []],
          ["datasets", "/datasets", (value) => value.datasets || []],
          ["workflows", "/workflows", (value) => value.workflows || []],
          ["ontology", "/ontology/transport", (value) => value],
          ["artifacts", "/artifacts?limit=40", (value) => value.artifacts || []],
        ];
        const staticResults = await Promise.allSettled(staticEndpoints.map(([, path]) => request(path)));
        const staticValues = {};
        staticResults.forEach((result, index) => {
          const [key, , transform] = staticEndpoints[index];
          if (result.status === "fulfilled") staticValues[key] = transform(result.value);
          else failures.push(`${key}: ${result.reason?.message || result.reason || "request gagal"}`);
        });
        setData((current) => ({ ...(current || {}), ...staticValues }));
        lastFullRefreshRef.current = Date.now();
      }
      setError(failures.length ? `Sebagian status belum tersedia: ${failures.join(" · ")}` : "");
    } catch (e) {
      setError(e.message || String(e));
    } finally {
      setLoading(false);
      refreshingRef.current = false;
    }
  }, []);

  useEffect(() => { void refresh(true); }, [refresh]);
  useEffect(() => {
    let lastForegroundAt = 0;
    const onRestore = () => {
      if (document.visibilityState === "hidden" || Date.now() - lastForegroundAt < 1500) return;
      lastForegroundAt = Date.now();
      void refresh(false);
    };
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") void refresh(false);
    }, 30000);
    document.addEventListener("visibilitychange", onRestore);
    window.addEventListener("focus", onRestore);
    window.addEventListener("pageshow", onRestore);
    window.addEventListener("online", onRestore);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onRestore);
      window.removeEventListener("focus", onRestore);
      window.removeEventListener("pageshow", onRestore);
      window.removeEventListener("online", onRestore);
    };
  }, [refresh]);

  const runAction = async (key, path, method = "POST", payload = undefined) => {
    setBusy(key); setNotice(""); setError("");
    try {
      const result = await request(path, { method, ...(payload ? { body: JSON.stringify(payload) } : {}) }, 120000);
      const jobId = result.job_id || result.job?.job_id;
      setNotice(jobId ? `Job ${jobId} terdaftar / digunakan kembali. Periksa status komponen; terdaftar bukan berarti instalasi berhasil.` : (result.message || "Perintah berhasil diproses."));
      void refresh(true);
    } catch (e) { setError(e.message || String(e)); }
    finally { setBusy(""); }
  };

  const jobs = useMemo(() => (data?.jobs || []).filter((job) => filter === "all" || job.status === filter), [data?.jobs, filter]);
  const r = data?.resources || {};
  const memory = r.memory || {};
  const gpu = r.gpu || {};
  const storage = r.storage || {};
  const profile = r.hardware_profile || {};
  const recommendations = r.recommendations || {};
  const resourceState = r.resource_state || {};
  const ontology = data?.ontology?.classes || [];

  return (
    <div className="page uaip-page">
      <div className="uaip-heading-row">
        <div><div className="uaip-eyebrow">Unified AI Processing Platform</div>
          <h1>UAIP Control Plane <span>{data?.status?.revision || "UAIP"} · Adaptive 24/7</span></h1>
          <p>Global job orchestration, model/dataset registry, resource status, artifact governance, dan taxonomy transport lintas modul.</p>
        </div>
        <button className="btn" onClick={() => void refresh()} disabled={loading}><RefreshCw size={15} className={loading ? "uaip-spin" : ""} /> Refresh status</button>
      </div>
      {error && <div className="notice notice-err"><AlertTriangle size={16} />{error}</div>}
      {notice && <div className="notice notice-ok"><CheckCircle2 size={16} />{notice}</div>}

      <section className="uaip-panel uaip-hardware-profile">
        <div className="uaip-panel-title">
          <div><h2><Cpu size={17} /> Hardware-aware CPU-first profile</h2>
            <p>Scheduling mengikuti CPU load, RAM bebas, dan perangkat akselerasi yang benar-benar terdeteksi. Instalasi berat ditunda otomatis ketika desktop sedang sibuk.</p></div>
          <StatePill value={resourceState.cpu_pressure === "high" || resourceState.ram_headroom === "critical" ? "deferred resource" : "adaptive"} />
        </div>
        <div className="uaip-hardware-grid">
          <div><span>Detected profile</span><b>{profile.label || r.resource_tier || "Detecting hardware"}</b><small>{profile.id || "profile pending"}</small></div>
          <div><span>Processor</span><b>{r.cpu?.physical ?? r.cpu?.logical ?? "—"} cores · {r.cpu?.logical ?? "—"} threads</b><small>{r.cpu?.identity?.identifier || r.cpu?.identity?.vendor || "CPU identity unavailable"}</small></div>
          <div><span>Available memory</span><b>{Number(r.summary?.available_ram_gb || 0).toFixed(1)} / {Number(r.summary?.total_ram_gb || 0).toFixed(1)} GB</b><small>{memory.percent == null ? "Memory utilization unavailable" : `${memory.percent}% currently used`}</small></div>
          <div><span>GPU acceleration</span><b>{gpu.available ? (gpu.provider || "Available") : "CPU only"}</b><small>{gpu.available ? (gpu.devices || []).join(", ") : "CUDA/NVENC not required for baseline processing"}</small></div>
        </div>
        <div className="uaip-hardware-policy-grid">
          <div><span>Inference threads</span><b>{recommendations.cpu_inference_threads ?? "—"}</b></div>
          <div><span>Concurrent AI jobs</span><b>{recommendations.max_ai_jobs ?? "—"}</b></div>
          <div><span>Background installers</span><b>{recommendations.max_background_installers ?? "—"}</b></div>
          <div><span>Frame cache limit</span><b>{recommendations.max_frame_cache_mb ?? "—"} MB</b></div>
          <div><span>Detector sampling</span><b>{recommendations.detector_sampling_fps ?? "—"} FPS</b></div>
          <div><span>OpenVINO CPU</span><b>{recommendations.openvino_cpu_candidate ? "Eligible · self-test gated" : "Not selected"}</b></div>
        </div>
        <p className="uaip-hardware-note">
          {resourceState.cpu_busy ? `CPU sedang tinggi (${r.summary?.cpu_load_percent ?? r.cpu?.percent ?? "—"}%). Heavy inference/training menunggu waktu idle.` : "CPU load memungkinkan pekerjaan sesuai resource budget saat ini."}
          {resourceState.ram_headroom === "low" || resourceState.ram_headroom === "critical" ? ` RAM headroom ${resourceState.ram_headroom}; model besar hanya akan diprefetch atau ditunda, tidak dimuat bersamaan.` : ""}
        </p>
      </section>

      <section className="uaip-panel uaip-provisioning-panel">
        <div className="uaip-panel-title">
          <div><h2><Download size={17} /> Automatic First-Run Provisioning</h2>
            <p>Standalone control-plane worker mulai sebelum backend/frontend siap. Environment sehat, checkpoint terverifikasi, dan unduhan parsial dipakai kembali setelah restart; retry tetap tunduk pada resource dan lisensi.</p></div>
          <div className="uaip-provisioning-head-actions">
            <StatePill value={data?.provisioning?.worker?.state === "running" ? "running" : data?.provisioning?.worker?.state === "waiting_retry" ? "waiting_retry" : data?.provisioning?.enabled ? (data?.provisioning?.active_item ? "running" : "persistent") : "disabled"} />
            <button className="btn btn-sm btn-primary" disabled={Boolean(busy) || !data?.provisioning?.enabled} onClick={() => void runAction("provisioning", "/provisioning/start?retry_failed=true")}>
              <RefreshCw size={13} /> Prepare / retry incomplete
            </button>
          </div>
        </div>
        <div className="uaip-provisioning-summary">
          <div><b>{data?.provisioning?.ready ?? 0}/{data?.provisioning?.total ?? 0}</b><span>validated components (target instalasi)</span></div>
          <div><b>{data?.provisioning?.progress ?? 0}%</b><span>validated readiness</span></div>
          <div><b>{data?.provisioning?.active_item?.title || (data?.provisioning?.waiting_total ? "Menunggu slot / persyaratan" : "Idle")}</b><span>current component</span></div>
          <div><b>{data?.provisioning?.runtime_root || "—"}</b><span>persistent runtime root</span></div>
        </div>
        <p>Runtime produksi: {data?.provisioning?.baseline_ready ?? 0}/{data?.provisioning?.baseline_total ?? 3} tervalidasi · {data?.provisioning?.optional_count ?? 0} tambahan profil ringan. Aset tersimpan: {data?.provisioning?.assets_prepared ?? 0}/{data?.provisioning?.total ?? 0} · Dikecualikan dari target: {data?.provisioning?.excluded_count ?? 0}.</p><div className="uaip-provisioning-progress"><span style={{ width: `${Math.max(0, Math.min(100, data?.provisioning?.progress || 0))}%` }} /></div>
        {data?.provisioning?.admission && <div className="uaip-provisioning-note">Slot aktif: {data.provisioning.admission.active_slots} · Produksi menunggu: {data.provisioning.admission.production_waiters} · Analisis lanjutan menunggu: {data.provisioning.admission.background_waiters} · Provisioning menunggu: {Math.round(data.provisioning.admission.provisioning_wait_seconds / 60)} menit. Retry slot sekitar {data.provisioning.resource_retry_seconds} detik; giliran pada batas pekerjaan jika resource memenuhi syarat.</div>}
        <div className="uaip-provisioning-list">
          {(data?.provisioning?.items || []).map((item) => {
            const canRetry = item.phase !== "optional_lightweight_policy" && !["ready", "running", "blocked_platform", "blocked_license"].includes(item.state);
            return <article className="uaip-provision-item" key={item.item_id}>
              <div className="uaip-provision-item-main">
                <div className="uaip-provision-item-title"><b>{item.title}</b><StatePill value={item.state} /></div>
                <small>{item.phase?.replaceAll("_", " ") || "Queued"} · attempt {item.attempt || 0}{item.local_path ? ` · ${item.local_path}` : ""}</small>
                {item.assets_prepared && item.state !== "ready" && <small>Aset sudah disiapkan (checkpoint 70%); sisa tahap adalah validasi runtime/inferensi. Sistem akan melanjutkan otomatis ketika RAM, CPU, disk, dan slot installer memenuhi syarat.</small>}
                {item.result?.annotation_index && <small>{item.result.annotation_index.images} gambar beranotasi · {Object.entries(item.result.annotation_index.class_counts || {}).map(([k,v]) => `${k}: ${v}`).join(" · ")} · evaluasi diagnostik; belum training.</small>}
                {item.error && <small className="uaip-provision-error">{item.error}</small>}

                {item.downloaded_bytes > 0 && <small>{formatBytes(item.downloaded_bytes)}{item.total_bytes ? ` / ${formatBytes(item.total_bytes)}` : " downloaded"}</small>}
              </div>
              <div className="uaip-provision-item-progress">
                <div className="uaip-provision-progress"><span style={{ width: `${Math.max(0, Math.min(100, item.progress || 0))}%` }} /></div>
                <b>{item.state === "ready" ? "100% siap" : item.assets_prepared ? "Aset siap · validasi pending" : item.phase === "optional_lightweight_policy" ? "Opsional" : `${Math.round(item.progress || 0)}% instalasi`}</b>
                {canRetry && <button className="btn btn-sm" disabled={Boolean(busy)} onClick={() => void runAction(`provision-${item.item_id}`, `/provisioning/items/${item.item_id}/retry`)}>{item.assets_prepared ? "Lanjutkan validasi" : "Retry"}</button>}
              </div>
            </article>;
          })}
          {!data?.provisioning?.items?.length && <div className="uaip-empty">Provisioning manifest belum tersinkronisasi.</div>}
        </div>
        <div className="uaip-provisioning-note"><HardDrive size={14} /> {data?.provisioning?.note || "Download dan instalasi dilakukan satu kali; restart akan memeriksa manifest health lalu melanjutkan komponen yang belum selesai."}</div>
      </section>

      <section className="uaip-metrics-grid">
        <article className="uaip-metric"><Workflow /><div><b>{data?.status?.jobs?.total ?? "—"}</b><span>Global jobs</span></div><small>{data?.status?.control_plane || "checking"}</small></article>
        <article className="uaip-metric"><Boxes /><div><b>{data?.status?.models?.total ?? "—"}</b><span>Model catalog</span></div><small>{data?.status?.models?.installed ?? 0} validated/installed</small></article>
        <article className="uaip-metric"><Database /><div><b>{data?.status?.datasets?.total ?? "—"}</b><span>Dataset registry</span></div><small>Provenance & license aware</small></article>
        <article className="uaip-metric"><Gauge /><div><b>{r.resource_tier || "—"}</b><span>Resource tier</span></div><small>{gpu.available ? `GPU ${gpu.provider || "available"}` : "CPU fallback"}</small></article>
      </section>

      <section className="uaip-panel-grid">
        <article className="uaip-panel">
          <div className="uaip-panel-title"><div><h2>Global Orchestrator</h2><p>Persistent jobs · DAG dependencies · worker pools · restart recovery</p></div><Workflow size={20} /></div>
          <div className="uaip-actions">
            <button className="btn btn-primary" disabled={Boolean(busy)} onClick={() => void runAction("diag", "/jobs/system-diagnostics")}><Play size={14} /> Run diagnostics</button>
            <button className="btn" disabled={Boolean(busy)} onClick={() => void runAction("audit", "/jobs/artifact-integrity?limit=500")}><ShieldCheck size={14} /> Audit artifacts</button>
          </div>
          <div className="uaip-pool-grid">{["cpu", "gpu", "io", "training", "render"].map((pool) => <div key={pool}><b>{pool.toUpperCase()}</b><span>{pool === "cpu" ? `${recommendations.max_cpu_workers ?? 1} workers` : pool === "gpu" ? (gpu.available ? "1 worker" : "0 · disabled") : pool === "io" ? `${recommendations.max_io_workers ?? 1} workers` : pool === "training" ? `${recommendations.max_training_workers ?? 0} workers` : "1 worker"}</span></div>)}</div>
          <div className="uaip-table-wrap"><table><thead><tr><th>Workflow</th><th>Availability</th></tr></thead><tbody>{(data?.workflows || []).map((workflow) => <tr key={workflow.workflow_id}><td><b>{workflow.title}</b><small>{workflow.description}</small></td><td><StatePill value={workflow.available ? "ready" : "catalogued"} /></td></tr>)}</tbody></table></div>
        </article>

        <article className="uaip-panel">
          <div className="uaip-panel-title"><div><h2>Adaptive Resources</h2><p>Detected runtime; this panel does not assume CUDA exists.</p></div><Activity size={20} /></div>
          <div className="uaip-resource-list">
            <div><span>CPU</span><b>{r.cpu?.logical ?? "—"} threads</b><small>{r.cpu?.percent == null ? "Load unavailable" : `${r.cpu.percent}% utilization`}</small></div>
            <div><span>RAM available</span><b>{formatBytes(memory.available_bytes)}</b><small>{memory.percent == null ? "Usage unavailable" : `${memory.percent}% used`}</small></div>
            <div><span>GPU</span><b>{gpu.available ? (gpu.devices || []).join(", ") || gpu.provider : "Not detected"}</b><small>{gpu.available ? gpu.provider : "CPU execution fallback enabled"}</small></div>
            <div><span>Storage free</span><b>{formatBytes(storage.free_bytes)}</b><small>{storage.used_percent == null ? "Usage unavailable" : `${storage.used_percent}% used`}</small></div>
          </div>
          <div className="uaip-bootstrap-card"><div><b>Ollama / Moondream bootstrap</b><p>{data?.bootstrap?.message || "Bootstrap status belum tersedia."}</p></div><StatePill value={data?.bootstrap?.state || "unknown"} /><button className="btn btn-sm" disabled={Boolean(busy)} onClick={() => void runAction("ollama", "/bootstrap/ollama")}>Retry install / self-test</button></div>
        </article>
      </section>

      <section className="uaip-panel">
        <div className="uaip-panel-title"><div><h2>Model Registry</h2><p>Catalogue entries are not represented as installed until the runtime and checkpoint self-test pass.</p></div><Boxes size={20} /></div>
        <div className="uaip-table-wrap"><table><thead><tr><th>Model</th><th>Role</th><th>Runtime</th><th>Code license</th><th>Checkpoint</th><th>Status</th><th>Validasi</th></tr></thead><tbody>
          {(data?.models || []).map((model) => <tr key={model.model_id}><td><b>{model.name}</b><small>{model.model_id}</small></td><td>{model.role}</td><td>{model.runtime || "—"}</td><td>{model.code_license || "—"}</td><td>{model.checkpoint_license || "—"}</td><td><StatePill value={model.status} />{model.source_url && <small><a href={model.source_url} target="_blank" rel="noreferrer">Model/source notice</a></small>}</td><td><button type="button" className="btn btn-sm" disabled={!!modelBusy} onClick={()=>checkModel(model.model_id)}>{modelBusy===model.model_id?"Memeriksa…":"Cek kelayakan"}</button></td></tr>)}
        </tbody></table></div>
        {modelCheck&&<div className="uaip-model-check" role="status"><b>{modelCheck.model_id} · {modelCheck.error?"Gagal memeriksa":modelCheck.eligible?"Memenuhi syarat katalog":"Belum memenuhi syarat"}</b><p>{modelCheck.error||"Hasil pemeriksaan metadata sumber, hash, lisensi dan persetujuan unduhan. Bukan bukti instalasi atau akurasi."}</p>{modelCheck.reasons?.length>0&&<ul>{modelCheck.reasons.map(reason=><li key={reason}>{reason}</li>)}</ul>}</div>}
      </section>

      <section className="uaip-panel">
        <div className="uaip-panel-title"><div><h2>Dataset Registry — profil terbuka</h2><p>Source URL, version, provenance dan license status; entri katalog bukan berarti dataset sudah diunduh.</p></div><Database size={20} /></div>
        <div className="uaip-table-wrap"><table><thead><tr><th>Dataset</th><th>Version</th><th>License / terms</th><th>Status</th><th>Source</th></tr></thead><tbody>
          {(data?.datasets || []).map((dataset) => <tr key={`${dataset.dataset_id}:${dataset.version}`}><td><b>{dataset.name}</b><small>{dataset.dataset_id}</small></td><td>{dataset.version}</td><td>{dataset.license || "Review required"}<small>{dataset.metadata?.license_status || "Rights review pending"}</small></td><td><StatePill value={dataset.status} />{dataset.production_eligible === false && <small>Belum disetujui untuk produksi</small>}</td><td>{dataset.source_url ? <a href={dataset.source_url} target="_blank" rel="noreferrer">Open source</a> : "Not pinned"}</td></tr>)}
          {!data?.datasets?.length && <tr><td colSpan="5" className="uaip-empty">Belum ada dataset di registry.</td></tr>}
        </tbody></table></div>
      </section>

      <DatasetManagerPanel />
      <TelegramDeliveryPanel />

      <section className="uaip-panel">
        <div className="uaip-panel-title"><div><h2>Global Job Registry</h2><p>Recent global workflow and adopted legacy-job references.</p></div><Layers3 size={20} /></div>
        <div className="uaip-filter-row"><label htmlFor="uaip-job-filter">Status</label><select id="uaip-job-filter" value={filter} onChange={(e) => setFilter(e.target.value)}><option value="all">Semua</option>{["queued","running","succeeded","failed","cancelled","partially_succeeded"].map((x) => <option key={x} value={x}>{x}</option>)}</select></div>
        <div className="uaip-table-wrap"><table><thead><tr><th>Job</th><th>Workflow</th><th>Status</th><th>Tasks</th><th>Dibuat</th><th>Aksi</th></tr></thead><tbody>
          {jobs.map((job) => <tr key={job.job_id}><td><b>{job.title}</b><small>{job.job_id}</small></td><td>{job.workflow_id}</td><td><StatePill value={job.status} /></td><td>{job.tasks?.filter((t) => t.status === "succeeded").length || 0}/{job.tasks?.length || 0}</td><td>{formatTime(job.created_at)}</td><td>{["queued","running","cancelling"].includes(job.status) ? <button className="btn btn-sm" onClick={() => void runAction(job.job_id, `/jobs/${job.job_id}/cancel`)}>Cancel</button> : ["failed", "cancelled", "partially_succeeded"].includes(job.status) ? <button className="btn btn-sm" onClick={() => void runAction(job.job_id, `/jobs/${job.job_id}/retry`)}>Retry</button> : "—"}</td></tr>)}
          {!jobs.length && <tr><td colSpan="6" className="uaip-empty">{loading ? "Memuat jobs…" : "Belum ada global jobs."}</td></tr>}
        </tbody></table></div>
      </section>

      <section className="uaip-panel">
        <div className="uaip-panel-title"><div><h2>Unified Artifact Registry</h2><p>Content-addressed files, SHA-256 provenance, schema version, media/job linkage.</p></div><Database size={20} /></div>
        <div className="uaip-table-wrap"><table><thead><tr><th>Artifact</th><th>Kind</th><th>Media / Job</th><th>Size</th><th>SHA-256</th><th>Created</th></tr></thead><tbody>
          {(data?.artifacts || []).map((artifact) => <tr key={artifact.artifact_id}><td><b>{artifact.artifact_id}</b><small>{artifact.mime_type || "application/octet-stream"} · schema {artifact.schema_version}</small></td><td>{artifact.kind}</td><td><small>{artifact.media_id || "—"}</small><small>{artifact.job_id || "—"}</small></td><td>{formatBytes(artifact.size_bytes)}</td><td><code title={artifact.sha256}>{String(artifact.sha256 || "").slice(0, 16)}…</code></td><td>{formatTime(artifact.created_at)}</td></tr>)}
          {!data?.artifacts?.length && <tr><td colSpan="6" className="uaip-empty">Belum ada artifact terdaftar.</td></tr>}
        </tbody></table></div>
      </section>

      <section className="uaip-panel">
        <div className="uaip-panel-title"><div><h2>Transport Ontology</h2><p>Train, airplane, boat dan ship tetap aktif sebagai kelas non-road; hanya metrik lalu lintas jalan yang mengecualikannya.</p></div><ShieldCheck size={20} /></div>
        <div className="uaip-taxonomy-grid">{ontology.map((item) => <div key={item.id} className={item.group === "non_road_transport" ? "is-context" : ""}><b>{item.name}</b><span>{item.group.replaceAll("_", " ")}</span><small>{item.traffic_countable ? "Road-user metric" : "Context / non-road"}</small></div>)}</div>
      </section>
      <div className="uaip-footnote">UAIP Control Plane menambahkan registri dan orkestrasi secara aditif. Model yang memerlukan lisensi/checkpoint yang belum terverifikasi tetap terlihat sebagai kandidat, tidak diunduh atau dipromosikan secara diam-diam.</div>
    </div>
  );
}
