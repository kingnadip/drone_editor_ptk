import { animated } from "./lib/sceneGraph.js";
// Drone Video Compiler — halaman proyek & workspace editor (Media Bin · Preview · Inspector · Timeline).
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import ProductionStudio from "./components/ProductionStudio.jsx";
import ExportDialog from "./components/ExportDialog.jsx";
import PlatformDialog from "../shared/PlatformDialog";
import Icon from "./components/Icon.jsx";
import Inspector from "./components/Inspector.jsx";
import MediaBin from "./components/MediaBin.jsx";
import MissingMedia from "./components/MissingMedia.jsx";
import Preview from "./components/Preview.jsx";
import Timeline from "./components/Timeline.jsx";
import { api } from "./lib/api.js";
import { ASPECT_OPTIONS, clamp, clipEnd, defaultTrackFor, fmtTime, mediaMap, newClip, projectDuration,
  round3, splitClip, trackEnd, uid, rippleDelete, isTrackLocked, institutionalDayLabel } from "./lib/model.js";
import {marker, rolling, rippleAll, createLinkedAudio, styleOf, pasteStyle} from "./lib/editorOperations.js";
import { downloadTemplate, applyTemplate } from "./lib/templateIO.js";
import { useEditor } from "./lib/useEditor.js";
import ProjectGovernancePanel from "./components/ProjectGovernancePanel.jsx";
import PlatformShell from "../shared/PlatformShell.jsx";

// Storage preferences are optional browser cache, never a prerequisite for the editor.
// Some locked-down Chrome profiles throw SecurityError when localStorage is unavailable.
function readCompilerPreference(key, fallback = null) {
  try { return window.localStorage.getItem(key) ?? fallback; }
  catch { return fallback; }
}
function writeCompilerPreference(key, value) {
  try { window.localStorage.setItem(key, String(value)); return true; }
  catch { return false; }
}
function removeCompilerPreference(key) {
  try { window.localStorage.removeItem(key); return true; }
  catch { return false; }
}


function projectEventMetadata(project){
  const settings=project?.settings||{};
  const snapshot=settings.daily_snapshot||{};
  const snapshotSettings=snapshot.settings||{};
  const slots=(snapshot.slots||[]).filter(x=>x&&x.time).sort((a,b)=>String(a.time).localeCompare(String(b.time)));
  const primaryClip=(project?.clips||[]).filter(c=>c.media_id&&String(c.track||"").startsWith("V")).sort((a,b)=>(a.start||0)-(b.start||0))[0];
  const primaryMedia=(project?.media||[]).find(m=>m.id===primaryClip?.media_id)||
    (project?.media||[]).filter(m=>m.kind==="video").sort((a,b)=>String(a.name).localeCompare(String(b.name)))[0];
  const mediaMeta=primaryMedia?.metadata||{};
  const slot=slots[0]||null;
  const slotDate=slot?.time?String(slot.time).slice(0,10):"";
  const slotTime=slot?.time?String(slot.time).match(/T(\d{2}:\d{2})/)?.[1]:"";
  const date=settings.event_date||snapshot.event_date||snapshot.date||mediaMeta.event_date||slotDate||"";
  const time=settings.event_time||snapshot.event_time||mediaMeta.event_time||slotTime||(slot?.hour!=null?`${String(slot.hour).padStart(2,"0")}:00–${String(slot.hour).padStart(2,"0")}:59`:"");
  const timezone=settings.timezone||snapshot.timezone||mediaMeta.timezone||"WIB";
  const location=settings.location||snapshot.node||mediaMeta.location||"";
  const reference=settings.reference_date||snapshotSettings.institutional?.reference_date||"";
  const rawTraffic=settings.traffic_condition||snapshotSettings.traffic||mediaMeta.traffic_condition||mediaMeta.traffic||"";
  const trafficText=String(rawTraffic).toLowerCase();
  const traffic=/padat\s+merayap/.test(trafficText)?"Padat Merayap":/ramai\s+lancar/.test(trafficText)?"Ramai Lancar":/normal\s+lancar|lancar\s+normal|\blancar\b/.test(trafficText)?"Normal Lancar":/\bnormal\b/.test(trafficText)?"Normal":/\bmacet\b/.test(trafficText)?"Macet":/\bpadat\b/.test(trafficText)?"Padat":/\bramai\b/.test(trafficText)?"Ramai":"Tidak Teridentifikasi";
  return {location,date,time,timezone,reference,source:settings.source_label||primaryMedia?.name||"Sumber video",traffic};
}

function useHashRoute() {
  const [h, setH] = useState(window.location.hash || "#/");
  useEffect(() => { const f = () => setH(window.location.hash || "#/"); window.addEventListener("hashchange", f); return () => window.removeEventListener("hashchange", f); }, []);
  return h;
}

function useToasts() {
  const [items, setItems] = useState([]);
  const notify = useCallback((text, tone = "info") => {
    const id = Math.random();
    setItems((x) => [...x.slice(-3), { id, text, tone }]);
    setTimeout(() => setItems((x) => x.filter((y) => y.id !== id)), 4500);
  }, []);
  const view = <div className="toasts">{items.map((t) => <div key={t.id} className={`toast ${t.tone}`}>{t.text}</div>)}</div>;
  return [notify, view];
}

export default function App() {
  const route = useHashRoute();
  const [notify, toasts] = useToasts();
  const m = route.match(/^#\/p\/([\w-]+)/);
  return (
    <PlatformShell activePlatform="compiler" title={m ? "Video Compiler · Editor" : "Video Compiler"} contentMode="full">
      {m ? <Editor key={m[1]} projectId={m[1]} notify={notify} /> : <ProjectsHome notify={notify} />}
      {toasts}
    </PlatformShell>
  );
}

// ====================================================================== daftar proyek

export function Logo({ size = 30 }) {
  return (
    <svg viewBox="0 0 32 32" width={size} height={size} aria-label="Drone Video Compiler">
      <defs><linearGradient id="cmpLogo" x1="0.1" y1="0" x2="0.9" y2="1"><stop offset="0" stopColor="#bf5af2" /><stop offset="0.5" stopColor="#7d5cf5" /><stop offset="1" stopColor="#3a3ad6" /></linearGradient></defs>
      <rect width="32" height="32" rx="9" fill="url(#cmpLogo)" />
      <g fill="none" stroke="#fff" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round">
        <rect x="6" y="8" width="20" height="5" rx="1.5" /><rect x="6" y="15.5" width="13" height="4" rx="1.5" /><rect x="11" y="22" width="15" height="3" rx="1.5" />
      </g>
    </svg>
  );
}

function HourlyProductionStatus() {
  const [status,setStatus]=useState(null);
  const [windowHours,setWindowHours]=useState(1);
  const [savingWindow,setSavingWindow]=useState(false);
  useEffect(()=>{
    let alive=true, lastLoadAt=0, inFlight=false;
    const load=(force=false)=>{if(!alive||inFlight||(!force&&Date.now()-lastLoadAt<30000))return;inFlight=true;lastLoadAt=Date.now();fetch('/api/v2/operations/hourly-production',{cache:'no-store',signal:AbortSignal.timeout(20000)}).then(r=>r.ok?r.json():null).then(v=>{if(alive&&v)setStatus(v)}).catch(()=>{}).finally(()=>{inFlight=false;});};
    load(true);let lastForegroundAt=0;const onRestore=()=>{if(!document.hidden&&Date.now()-lastForegroundAt>=1500){lastForegroundAt=Date.now();load(true)}};const timer=setInterval(()=>load(false),30000);document.addEventListener('visibilitychange',onRestore);window.addEventListener('focus',onRestore);window.addEventListener('pageshow',onRestore);window.addEventListener('online',onRestore);
    return()=>{alive=false;clearInterval(timer);document.removeEventListener('visibilitychange',onRestore);window.removeEventListener('focus',onRestore);window.removeEventListener('pageshow',onRestore);window.removeEventListener('online',onRestore)};
  },[]);
  useEffect(()=>{const value=Number(status?.policy?.duration_comparison_window_hours||1);setWindowHours([1,2,3].includes(value)?value:1);},[status?.policy?.duration_comparison_window_hours]);
  const saveWindowHours=async()=>{if(!status?.policy)return;setSavingWindow(true);try{const response=await fetch('/api/v2/operations/hourly-production',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({...status.policy,duration_comparison_window_hours:Number(windowHours)})});if(!response.ok)throw new Error((await response.text())||'Gagal menyimpan kebijakan');const policy=await response.json();setStatus(current=>({...current,policy:{...current.policy,...policy}}));}catch(error){window.alert(error.message||'Gagal menyimpan interval perbandingan skor.');}finally{setSavingWindow(false);}};
  if(!status)return null;
  const last=status.last||{};const masters=status.masters||[];
  const state=last.state||'waiting';
  const stateLabel={published:'Hasil jam dipublikasikan',queued:'Antrean render',master_recovered:'Master dipulihkan',unchanged:'Master mutakhir',retry:'Menunggu retry',waiting_resource:'Menunggu headroom RAM/CPU',scheduler_error:'Perlu pemeriksaan'}[state]||'Menunggu kandidat QA';
  const activeCount=Number(status.active_count||0);const workerLimit=Number(status.worker_limit||0);
  return <section className="hourly-production-status" aria-live="polite">
    <div className="hourly-production-main"><span className={`hourly-dot ${status.enabled?'on':'off'}`}/><div><b>Produksi otomatis per simpul</b><small>{status.enabled?'Aktif · durasi adaptif 15–60 detik dari hasil QA tersimpan; Compiler otomatis':'Dijeda'}</small></div></div>
    <div className="hourly-production-meta"><span><b>{masters.length}</b><small>master aktif</small></span><span><b>{last.node||'—'}</b><small>{last.date?`${last.date} · ${String(last.hour??'').padStart(2,'0')}:00 WIB${last.selected_duration_seconds?` · ${last.selected_duration_seconds} dtk`:''}`:stateLabel}</small></span><span><b>{activeCount}/{workerLimit}</b><small>slot render aktif / kapasitas</small></span><span><b>{stateLabel}</b><small>{last.error_type?`Error: ${last.error_type}`:(workerLimit===0?'Menunggu resource headroom':'Render → QA → gabung master')}</small></span></div>
    <div className="hourly-production-window-policy"><label>Jendela pembandingan skor tersimpan <select value={windowHours} onChange={event=>setWindowHours(Number(event.target.value))}><option value={1}>Per 1 jam</option><option value={2}>Per 2 jam</option><option value={3}>Per 3 jam</option></select></label><button className="btn btn-sm" disabled={savingWindow||Number(status.policy?.duration_comparison_window_hours||1)===Number(windowHours)} onClick={saveWindowHours}>{savingWindow?'Menyimpan…':'Terapkan'}</button><small>Hanya mengubah pengelompokan skor 15–60 detik; analisis visual lama tidak diulang. Laporan yang hilang tidak diberi skor nol.</small></div>
  </section>;
}


function RollingCompilationStatus() {
  const [status,setStatus]=useState(null);
  const [days,setDays]=useState(20);
  const [maxMinutes,setMaxMinutes]=useState(30);
  const [minimumDays,setMinimumDays]=useState(10);
  const [enabled,setEnabled]=useState(true);
  const [saving,setSaving]=useState(false);
  const [running,setRunning]=useState(false);
  const load=()=>fetch('/api/v2/operations/rolling-compilation',{cache:'no-store',signal:AbortSignal.timeout(20000)}).then(r=>r.ok?r.json():null).then(v=>{if(v){setStatus(v);setDays(Number(v.policy?.days||20));setMaxMinutes(Math.max(1,Math.round(Number(v.policy?.max_duration_seconds||1800)/60)));setMinimumDays(Number(v.policy?.minimum_observed_days||10));setEnabled(v.policy?.enabled!==false);}}).catch(()=>{});
  useEffect(()=>{load();const timer=setInterval(load,60000);return()=>clearInterval(timer);},[]);
  const save=async()=>{if(!status?.policy)return;setSaving(true);try{const response=await fetch('/api/v2/operations/rolling-compilation',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({...status.policy,enabled,days:Number(days),max_duration_seconds:Number(maxMinutes)*60,minimum_observed_days:Number(minimumDays)})});if(!response.ok)throw new Error((await response.text())||'Gagal menyimpan kebijakan kompilasi');await load();}catch(error){window.alert(error.message||'Gagal menyimpan kebijakan kompilasi.');}finally{setSaving(false);}};
  const run=async()=>{setRunning(true);try{const response=await fetch('/api/v2/operations/rolling-compilation/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({})});if(!response.ok)throw new Error((await response.text())||'Gagal menjalankan kompilasi');await load();}catch(error){window.alert(error.message||'Gagal menjalankan kompilasi.');}finally{setRunning(false);}};
  if(!status)return null;
  const jobs=(status.jobs||[]).slice(0,6);
  return <section className="rolling-compilation-status" aria-live="polite">
    <div className="rolling-compilation-heading"><span className={`hourly-dot ${status.enabled?'on':'off'}`}/><div><b>Kompilasi rolling multi-hari otomatis</b><small>{status.enabled?'Aktif · memilih segmen QA dari skor tersimpan':'Dijeda'} · batas output 30 menit · resolusi maksimum 1080p</small></div></div>
    <div className="rolling-compilation-controls">
      <label><input type="checkbox" checked={enabled} onChange={event=>setEnabled(event.target.checked)}/> Aktif otomatis</label>
      <label>Rentang hari <input type="number" min="1" max="60" value={days} onChange={event=>setDays(Math.max(1,Math.min(60,Number(event.target.value||20))))}/></label>
      <label>Batas durasi (menit) <input type="number" min="1" max="30" value={maxMinutes} onChange={event=>setMaxMinutes(Math.max(1,Math.min(30,Number(event.target.value||30))))}/></label>
      <label>Minimum hari teramati <input type="number" min="1" max={days} value={minimumDays} onChange={event=>setMinimumDays(Math.max(1,Math.min(Number(days)||20,Number(event.target.value||10))))}/></label>
      <button className="btn btn-sm btn-primary" disabled={saving} onClick={save}>{saving?'Menyimpan…':'Simpan kebijakan'}</button>
      <button className="btn btn-sm" disabled={running||!enabled} onClick={run}>{running?'Memeriksa…':'Jalankan pemeriksaan'}</button>
    </div>
    <small className="rolling-compilation-note">Jendela 1/2/3 jam mengikuti kebijakan pembandingan skor di atas. Slot kosong dan hari tanpa laporan dilewati, bukan diberi skor nol. Tidak ada analisis visual ulang; hanya skor kandidat tersimpan dan segmen yang telah lolos QA.</small>
    {jobs.length>0&&<div className="rolling-compilation-jobs">{jobs.map(job=><div key={`${job.node}-${job.signature||job.updated_at}`}><b>{job.node}</b><span>{job.status||job.render_status||'—'} · {job.plan?.selected_count||0} segmen · {Math.round(Number(job.plan?.total_duration_seconds||0)/60*10)/10} menit</span><small>{job.plan?.start_date||'—'} – {job.plan?.end_date||'—'} · {job.error||job.render?.render_job?.error||''}</small></div>)}</div>}
  </section>;
}

const PROJECT_LIST_CACHE_KEY = "dvc-project-list-cache-v1";
function readCachedProjectSummaries() {
  const payload = readCompilerPreference(PROJECT_LIST_CACHE_KEY);
  if (!payload) return null;
  try {
    const parsed = JSON.parse(payload);
    if (parsed?.schema !== 1 || !Array.isArray(parsed.projects)) return null;
    return parsed.projects.filter((project) => project && typeof project.id === "string");
  } catch { return null; }
}
function writeCachedProjectSummaries(projects) {
  // Only compact project cards are cached. Source media, edit payloads and files
  // remain in the backend data root; this cache is a read-only offline index.
  const compact = (Array.isArray(projects) ? projects : []).slice(0, 300).map((p) => ({
    id: String(p.id || ""), name: String(p.name || "Proyek tanpa nama"),
    duration: Number(p.duration || 0), clips: Number(p.clips || 0), media: Number(p.media || 0),
    aspect: String(p.aspect || "16:9"), updated_at: p.updated_at || null,
    thumb_media: p.thumb_media || null, successful_exports: Number(p.successful_exports || 0),
    render_status: p.render_status || null,
    render_percent: Number.isFinite(Number(p.render_percent)) ? Number(p.render_percent) : null,
  })).filter((p) => p.id);
  const raw = JSON.stringify({ schema: 1, cached_at: new Date().toISOString(), projects: compact });
  // Stay well below browser localStorage quota. Never remove the existing cache
  // on a quota/security failure; backend files remain the authoritative store.
  if (raw.length <= 1500000) writeCompilerPreference(PROJECT_LIST_CACHE_KEY, raw);
}

function ProjectsHome({ notify }) {
  const [list, setList] = useState(() => readCachedProjectSummaries());
  const [listIsFresh, setListIsFresh] = useState(false);
  const [listError, setListError] = useState("");
  const [query,setQuery]=useState(""); const [page,setPage]=useState(0); const [pageSize,setPageSize]=useState(12);
  const filtered=(list||[]).filter(p=>String(p.name||"").toLowerCase().includes(query.toLowerCase()));
  const lastPage=Math.max(0,Math.ceil(filtered.length/pageSize)-1);const currentPage=Math.min(page,lastPage);
  const visible=filtered.slice(currentPage*pageSize,(currentPage+1)*pageSize);
  const [name, setName] = useState("");
  const [aspect, setAspect] = useState("16:9");
  const [actionDialog, setActionDialog] = useState(null);
  const [dialogValue, setDialogValue] = useState("");
  const [dialogBusy, setDialogBusy] = useState(false);
  const fileRef = useRef(null);
  const listLoadInFlight = useRef(false);
  const listLoadedOnce = useRef(Array.isArray(list));
  const load = async () => {
    if (listLoadInFlight.current) return;
    listLoadInFlight.current = true;
    try {
      const next = await api.projects();
      if (!Array.isArray(next)) throw new Error("Respons daftar proyek tidak berbentuk array.");
      setList(next); listLoadedOnce.current = true; setListIsFresh(true); setListError("");
      writeCachedProjectSummaries(next);
    } catch (e) {
      // Keep the last successful library visible. A transient timeout must never
      // make existing projects appear deleted or replace them with an empty list.
      setListError(e.message || String(e));
      setListIsFresh(false);
      if (!listLoadedOnce.current) setList(null);
    } finally { listLoadInFlight.current = false; }
  };
  useEffect(() => { let lastLoadAt=0; const loadIfDue=(force=false)=>{if((!force&&Date.now()-lastLoadAt<30000))return;lastLoadAt=Date.now();load();}; loadIfDue(true); let lastForegroundAt=0; const onRestore=()=>{if(!document.hidden&&Date.now()-lastForegroundAt>=1500){lastForegroundAt=Date.now();loadIfDue(true);}}; const t=setInterval(()=>loadIfDue(false),30000); document.addEventListener('visibilitychange',onRestore); window.addEventListener('focus',onRestore); window.addEventListener('pageshow',onRestore); window.addEventListener('online',onRestore); return()=>{clearInterval(t);document.removeEventListener('visibilitychange',onRestore);window.removeEventListener('focus',onRestore);window.removeEventListener('pageshow',onRestore);window.removeEventListener('online',onRestore)}; }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const create = async () => {
    const p = await api.createProject(name.trim() || `Kompilasi ${new Date().toLocaleDateString("id-ID")}`, { aspect }).catch((e) => notify(e.message, "err"));
    if (p) window.location.hash = `#/p/${p.id}`;
  };
  const openFile = async () => {
    try {
      let text;
      if (window.showOpenFilePicker) {
        const [h] = await window.showOpenFilePicker({ types: [{ description: "Proyek Drone Video Compiler", accept: { "application/json": [".json", ".dvcproj"] } }] });
        text = await (await h.getFile()).text();
      } else { fileRef.current.click(); return; }
      await importText(text);
    } catch (e) { if (e.name !== "AbortError") notify(e.message, "err"); }
  };
  const importText = async (text) => {
    try {
      const p = await api.importProject(JSON.parse(text));
      if (p.missing_media?.length) notify(`${p.missing_media.length} media tidak ditemukan di pustaka komputer ini: ${p.missing_media.slice(0, 3).join(", ")}`, "warn");
      window.location.hash = `#/p/${p.id}`;
    } catch (e) { notify(`File proyek tidak valid: ${e.message}`, "err"); }
  };
  const rename = (p) => {
    setDialogValue(p.name);
    setActionDialog({ kind: "prompt", title: "Ganti nama proyek", message: "Masukkan nama baru untuk proyek ini.", confirmText: "Simpan nama", onConfirm: async (value) => {
      if (!value.trim()) { notify("Nama proyek tidak boleh kosong.", "warn"); return; }
      await api.renameProject(p.id, value.trim()); await load(); notify("Nama proyek diperbarui.");
    }});
  };
  const dup = async (p) => {
    try { await api.duplicateProject(p.id); await load(); notify("Proyek diduplikat."); }
    catch (e) { notify(e.message || String(e), "err"); }
  };
  const del = (p) => setActionDialog({ kind: "confirm", title: "Hapus proyek?", message: `Proyek "${p.name}" akan dihapus. File video/audio/gambar asli di komputer Anda TIDAK ikut dihapus.`, confirmText: "Hapus proyek", tone: "danger", onConfirm: async () => {
    await api.deleteProject(p.id); await load(); notify("Proyek dihapus.");
  }});
  const submitActionDialog = async () => {
    if (!actionDialog?.onConfirm || dialogBusy) return;
    if (actionDialog.kind === "prompt" && !dialogValue.trim()) { notify("Nama proyek tidak boleh kosong.", "warn"); return; }
    setDialogBusy(true);
    try { await actionDialog.onConfirm(dialogValue); setActionDialog(null); }
    catch (e) { notify(e.message || String(e), "err"); }
    finally { setDialogBusy(false); }
  };

  return (
    <div className="home">
      <header className="home-top">
        <div className="brand"><Logo size={34} /><div><h1>Proyek video</h1><p>Kelola proyek dan gabungkan video, gambar, teks, serta audio menjadi satu hasil akhir.</p></div></div>
      </header>
      <HourlyProductionStatus />
      <RollingCompilationStatus />
      <section className="home-new">
        <div className="field grow"><label>Nama proyek baru</label><input value={name} placeholder="mis. Rangkuman Arus Mudik Merak" onChange={(e) => setName(e.target.value)} onKeyDown={(e) => e.key === "Enter" && create()} /></div>
        <div className="field"><label>Rasio aspek</label><select value={aspect} onChange={(e) => setAspect(e.target.value)}>{ASPECT_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}</select></div>
        <button className="btn primary" onClick={create}><Icon n="plus" size={14} /> New Project</button>
        <button className="btn" onClick={openFile}><Icon n="file" size={14} /> Load dari file…</button>
        <input ref={fileRef} type="file" accept=".json,.dvcproj" hidden onChange={async (e) => { const f = e.target.files[0]; e.target.value = ""; if (f) importText(await f.text()); }} />
      </section>
      <ProductionStudio/>
      <div className="dvc-list-tools"><label>Cari proyek<input type="search" value={query} onChange={e=>{setQuery(e.target.value);setPage(0);}} placeholder="Nama simpul / proyek"/></label><label>Proyek per halaman<select value={pageSize} onChange={e=>{setPageSize(Number(e.target.value));setPage(0);}}>{[12,24,48].map(n=><option key={n}>{n}</option>)}</select></label><span>{filtered.length} proyek</span></div>
      <section className="home-list dvc-project-scroll">
        {list === null ? <div className={`note ${listError ? "err" : ""}`}><b>{listError ? "Daftar proyek belum dapat dimuat." : "Memuat daftar proyek…"}</b><p>{listError || "Data proyek dibaca dari penyimpanan lokal. Jika backend sedang pulih, daftar akan dicoba kembali tanpa mengubah data yang tersimpan."}</p><button type="button" className="btn" onClick={() => void load()}>Coba lagi</button></div> : <>{listError ? <div className="note warn" role="status"><b>{listLoadedOnce.current ? "Daftar proyek terakhir tetap tersedia." : "Daftar proyek belum berhasil diperbarui."}</b><p>{listError} {" "}Daftar offline ini hanya indeks baca; file proyek dan media tetap berada di penyimpanan backend.</p><button type="button" className="btn" onClick={() => void load()}>Coba lagi</button></div> : !listIsFresh ? <div className="note" role="status"><b>Indeks proyek lokal sedang ditampilkan.</b><p>Menunggu konfirmasi backend; daftar offline ini hanya indeks baca dan tidak menggantikan file proyek asli.</p><button type="button" className="btn" onClick={() => void load()}>Periksa ulang</button></div> : null}{!list.length ? <p className="muted">Belum ada proyek. Buat proyek baru untuk mulai mengedit.</p> : !filtered.length ? <p className="muted">Tidak ada proyek yang cocok.</p> : visible.map((p) => (
          <div key={p.id} className="pcard" onDoubleClick={() => { window.location.hash = `#/p/${p.id}`; }}>
            <a className="pcard-thumb" href={`#/p/${p.id}`}>{p.thumb_media ? <img src={api.thumbUrl(p.thumb_media)} alt="" onError={(e) => { e.currentTarget.style.display = "none"; }} /> : <Icon n="film" size={30} />}</a>
            <div className="pcard-body">
              <a href={`#/p/${p.id}`}><b>{p.name}</b></a>
              <span className="muted xs">{fmtTime(p.duration, false)} · {p.clips} klip · {p.media} media · {p.aspect}</span>
              <span className="muted xs">Ekspor tersedia: {p.successful_exports??0} · {p.render_status||"Belum render"} {p.render_percent==null?"":`· ${p.render_percent}%`}</span>{p.render_percent!=null&&<progress aria-label="Progres render" max="100" value={p.render_percent}/>}<span className="muted xs">Diubah {p.updated_at ? new Date(p.updated_at).toLocaleString("id-ID") : "–"}</span>
            </div>
            <div className="pcard-actions">
              <a className="btn sm primary" href={`#/p/${p.id}`}>Buka</a>
              <button className="ib sm" title="Ganti nama" onClick={() => rename(p)}><Icon n="edit" size={14} /></button>
              <button className="ib sm" title="Duplikat" onClick={() => dup(p)}><Icon n="copy" size={14} /></button>
              <button className="ib sm danger" title="Hapus proyek" onClick={() => del(p)}><Icon n="trash" size={14} /></button>
            </div>
          </div>))}</>}
      </section>
      <nav className="dvc-pagination" aria-label="Halaman proyek"><button type="button" className="btn" disabled={currentPage===0} onClick={()=>setPage(currentPage-1)}>Sebelumnya</button><span>Halaman {currentPage+1} / {lastPage+1}</span><button type="button" className="btn" disabled={currentPage>=lastPage} onClick={()=>setPage(currentPage+1)}>Berikutnya</button></nav>
      <p className="home-foot muted xs">Proyek disimpan sebagai file JSON di komputer ini (folder data/compiler/projects). Semua pemrosesan berjalan lokal dengan FFmpeg — video tidak diunggah ke server luar.</p>
      <PlatformDialog open={!!actionDialog} title={actionDialog?.title} onClose={() => setActionDialog(null)} onConfirm={submitActionDialog}
        confirmText={actionDialog?.confirmText} tone={actionDialog?.tone} busy={dialogBusy}>
        <p>{actionDialog?.message}</p>
        {actionDialog?.kind === "prompt" && <label className="dvp-dialog-field">Nama proyek<input autoFocus value={dialogValue} maxLength={120} onChange={(e) => setDialogValue(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter" && dialogValue.trim()) void submitActionDialog(); }} /></label>}
      </PlatformDialog>
    </div>
  );
}

// ====================================================================== editor
function Editor({ projectId, notify }) {
  const ed = useEditor(projectId);
  const { project, commit, live, undo, redo } = ed;
  const dirtyRef = useRef(ed.dirty); dirtyRef.current = ed.dirty;
  const savingRef = useRef(ed.saving); savingRef.current = ed.saving;
  const autoSaveInFlightRef = useRef(false);
  const [autoSaveError, setAutoSaveError] = useState("");
  const [time, setTime] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [selectedId, setSelectedId] = useState(null);
  const [copiedAttributes, setCopiedAttributes] = useState(null);
  const [zoom, setZoom] = useState(40);
  const [snapOn, setSnapOn] = useState(true);
  const [showExport, setShowExport] = useState(false);
  const [autoExportOnSave, setAutoExportOnSave] = useState(() => {
    return readCompilerPreference("dvc-auto-export-on-save") !== "0";
  });
  const [autoExportBusy, setAutoExportBusy] = useState(false);
  const [showLayouts, setShowLayouts] = useState(false);
  const [layoutOptions, setLayoutOptions] = useState([]);
  const [sceneName,setSceneName]=useState("");
  const sceneFileRef=useRef(null);
  const fullTemplateRef=useRef(null);
  const exportFullTemplate=()=>{try{const current=ed.getProject();downloadTemplate(current);notify("Template lengkap diekspor: track, durasi, animasi, efek, teks, shape, dan transisi tersimpan tanpa media sumber.","ok");}catch(e){notify(e.message,"err");}};
  const importFullTemplate=async(file)=>{if(!file)return;try{if(file.size>5*1024*1024)throw new Error("Ukuran template maksimal 5 MB.");const template=JSON.parse(await file.text());if(!window.confirm("Terapkan template ini? Klip timeline saat ini akan diganti. Media sumber di Media Bin tidak dihapus."))return;const next=applyTemplate(ed.getProject(),template);commit(next);const saved=await ed.save(next);setSelectedId(null);setTime(0);notify("Template lengkap diterapkan dan proyek disimpan.","ok");if(autoExportOnSave){const job=await queueAutomaticExport(saved||next);notify(job?"Template diterapkan; ekspor otomatis masuk antrean.":"Template diterapkan; ekspor perlu diperiksa.","ok");}}catch(e){notify(e.message||String(e),"err");}};
  async function downloadScene(id){try{const data=await api.exportScene(id);const url=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:"application/json"}));const a=document.createElement("a");a.href=url;a.download=id+".dvcscene.json";a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}catch(e){notify(e.message,"err");}}
  async function importScene(file){if(!file)return;try{if(file.size>1024*1024)throw new Error("Template maksimum 1 MB");await api.importScene(JSON.parse(await file.text()));setLayoutOptions((await api.layouts()).layouts||[]);notify("Scene template diimpor.","ok");}catch(e){notify(e.message,"err");}}
  const [showProduction,setShowProduction]=useState(false);
  const [layoutBusy, setLayoutBusy] = useState(false);
  const [layoutDraft, setLayoutDraft] = useState(null);
  const [system, setSystem] = useState(null);
  // Layout preferences are persisted in the backend and mirrored locally so a browser
  // refresh or application restart does not reset the editor workspace geometry.
  const [tlH, setTlH] = useState(() => clamp(Number(readCompilerPreference("dvc-tl-h")) || 272, 180, 520));
  const [binWidth, setBinWidth] = useState(() => clamp(Number(readCompilerPreference("dvc-bin-w")) || 286, 210, 440));
  const [inspectorWidth, setInspectorWidth] = useState(() => clamp(Number(readCompilerPreference("dvc-inspector-w")) || 304, 220, 440));
  const [trackHeaderWidth, setTrackHeaderWidth] = useState(() => clamp(Number(readCompilerPreference("dvc-track-header-w")) || 220, 168, 320));
  const [showGeometry, setShowGeometry] = useState(false);
  const [showGovernance, setShowGovernance] = useState(false);
  const compilerPrefsRef = useRef({});
  const persistCompilerLayout = useCallback((patch) => {
    compilerPrefsRef.current = { ...compilerPrefsRef.current, ...patch };
    const prefs = compilerPrefsRef.current;
    if (patch.timelineHeight != null) writeCompilerPreference("dvc-tl-h", patch.timelineHeight);
    if (patch.mediaBinWidth != null) writeCompilerPreference("dvc-bin-w", patch.mediaBinWidth);
    if (patch.inspectorWidth != null) writeCompilerPreference("dvc-inspector-w", patch.inspectorWidth);
    if (patch.trackHeaderWidth != null) writeCompilerPreference("dvc-track-header-w", patch.trackHeaderWidth);
    // Merge with existing preference payload to avoid erasing unrelated Compiler settings.
    fetch("/api/v2/preferences/compiler").then(r => r.ok ? r.json() : {}).then(current =>
      fetch("/api/v2/preferences/compiler", {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...(current?.payload || {}), ...prefs })
      })
    ).catch(() => {});
  }, []);
  useEffect(() => {
    let active = true;
    fetch('/api/v2/preferences/compiler').then(r=>r.ok?r.json():null).then(result=>{
      const payload = result?.payload || {};
      compilerPrefsRef.current = { ...payload };
      const height=Number(payload.timelineHeight), bin=Number(payload.mediaBinWidth), inspector=Number(payload.inspectorWidth), trackHeader=Number(payload.trackHeaderWidth);
      if(active&&Number.isFinite(height)&&height>=180&&height<=520){setTlH(height);writeCompilerPreference('dvc-tl-h',height);}
      if(active&&Number.isFinite(bin)&&bin>=210&&bin<=440){setBinWidth(bin);writeCompilerPreference('dvc-bin-w',bin);}
      if(active&&Number.isFinite(inspector)&&inspector>=220&&inspector<=440){setInspectorWidth(inspector);writeCompilerPreference('dvc-inspector-w',inspector);}
      if(active&&Number.isFinite(trackHeader)&&trackHeader>=168&&trackHeader<=320){setTrackHeaderWidth(trackHeader);writeCompilerPreference('dvc-track-header-w',trackHeader);}
    }).catch(()=>{});
    return()=>{active=false;};
  }, []);
  const [workspace, setWorkspace] = useState("edit");
  const [safeArea, setSafeArea] = useState(false);
  const importRef = useRef(null);
  const [missing, setMissing] = useState([]);
  const [showMissing, setShowMissing] = useState(false);
  const [actionDialog, setActionDialog] = useState(null);
  const [dialogValue, setDialogValue] = useState("");
  const [dialogBusy, setDialogBusy] = useState(false);
  const checkedRef = useRef(false);
  const missingIds = useMemo(() => new Set(missing.map((m) => m.id)), [missing]);
  const mm = useMemo(() => {
    if (!project) return {};
    const m = mediaMap(project);
    for (const id of missingIds) if (m[id]) m[id] = { ...m[id], missing: true };
    return m;
  }, [project, missingIds]);
  const selected = project?.clips.find((c) => c.id === selectedId) || null;

  useEffect(() => { api.system().then(setSystem).catch(() => {}); }, []);
  // Durable editor autosave: every 45 seconds while dirty, and immediately when
  // the tab is backgrounded/page-hidden. A single in-flight save prevents
  // overlapping writes. The editor remains visible with its last good snapshot
  // when a later refresh fails.
  useEffect(() => {
    let disposed = false;
    const persist = async () => {
      if (disposed || !dirtyRef.current || savingRef.current || autoSaveInFlightRef.current) return;
      autoSaveInFlightRef.current = true;
      try { await ed.save(); if (!disposed) setAutoSaveError(""); }
      catch (error) { if (!disposed) setAutoSaveError(error?.message || String(error)); }
      finally { autoSaveInFlightRef.current = false; }
    };
    const timer = window.setInterval(() => { void persist(); }, 45000);
    const onVisibility = () => { if (document.hidden) void persist(); else void persist(); };
    const onPageHide = () => { void persist(); };
    const onRestore = () => { if (!document.hidden) void persist(); };
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("pagehide", onPageHide);
    window.addEventListener("focus", onRestore);
    window.addEventListener("pageshow", onRestore);
    window.addEventListener("online", onRestore);
    return () => { disposed = true; window.clearInterval(timer); document.removeEventListener("visibilitychange", onVisibility); window.removeEventListener("pagehide", onPageHide); window.removeEventListener("focus", onRestore); window.removeEventListener("pageshow", onRestore); window.removeEventListener("online", onRestore); };
  }, [ed.save]);
  useEffect(() => { if (!project?.id) return; const key = "dvc-open-export:" + project.id; if (readCompilerPreference(key)) { removeCompilerPreference(key); setShowExport(true); } }, [project?.id]);

  // cek media yang hilang / berpindah folder saat proyek dibuka
  const checkMissing = useCallback(async (open) => {
    const p = ed.getProject();
    if (!p || !p.media.length) { setMissing([]); return; }
    try {
      const st = await api.checkMedia(p.media);
      const miss = st.filter((x) => !x.exists);
      setMissing(miss);
      if (open && miss.length) setShowMissing(true);
    } catch { /* abaikan */ }
  }, [ed]);
  useEffect(() => { if (project && !checkedRef.current) { checkedRef.current = true; checkMissing(true); } }, [project, checkMissing]);

  const onRelinked = (res) => {
    const oldId = res.relinked_from;
    const { relinked_from: _a, warning: _b, ...media } = res;
    commit((p) => {
      const exists = p.media.some((x) => x.id === media.id && x.id !== oldId);
      const list = exists ? p.media.filter((x) => x.id !== oldId) : p.media.map((x) => (x.id === oldId ? { ...x, ...media } : x));
      return { ...p, media: list, clips: p.clips.map((c) => (c.media_id === oldId ? { ...c, media_id: media.id } : c)) };
    });
    setMissing((ms) => ms.filter((x) => x.id !== oldId));
  };
  useEffect(() => { document.title = project ? `${project.name} · Drone Video Compiler` : "Drone Video Compiler"; }, [project?.name]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    document.body.classList.add("dvc-compiler-editor-open");
    return () => document.body.classList.remove("dvc-compiler-editor-open");
  }, []);
  useEffect(() => {
    if (!project?.id) return;
    const key = "dvc-export-error:" + project.id;
    const message = readCompilerPreference(key);
    if (message) { removeCompilerPreference(key); notify(`Proyek berhasil dibuat, tetapi ekspor otomatis belum dapat diantrekan: ${message}`, "warn"); }
  }, [project?.id, notify]);

  // perbarui status thumbnail/waveform/proxy media yang masih diproses
  useEffect(() => {
    if (!project) return undefined;
    const pending = project.media.filter((m) => m.proxy === "pending" || ((m.kind === "video" || m.kind === "image") && !m.thumb) || (m.has_audio && !m.wave)).map((m) => m.id);
    if (!pending.length) return undefined;
    const t = setTimeout(() => api.mediaStatus(pending).then(ed.patchMedia).catch(() => {}), 1500);
    return () => clearTimeout(t);
  }, [project?.media]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    const f = (e) => { if (ed.dirty) { e.preventDefault(); e.returnValue = ""; } };
    window.addEventListener("beforeunload", f);
    return () => window.removeEventListener("beforeunload", f);
  }, [ed.dirty]);

  const queueAutomaticExport = useCallback(async (savedProject) => {
    if (!savedProject?.id) return null;
    if (!Array.isArray(savedProject.clips) || !savedProject.clips.length) {
      notify("Proyek tersimpan, tetapi ekspor belum dibuat karena timeline masih kosong.", "warn");
      return null;
    }
    const history = await api.renders(savedProject.id);
    const active = history.find(j => ["queued", "running", "interrupted"].includes(j.status));
    if (active) {
      setShowExport(true);
      notify(`Ekspor tidak dibuat ganda. Render ${active.id} masih ${active.status === "queued" ? "menunggu antrean/resource" : active.status === "running" ? "berjalan" : "dipulihkan"}.`, "warn");
      return active;
    }
    // Backend rasterizes editable text/shape layers with Pillow when no browser
    // text_images payload is supplied. This makes Save → Auto Export work headless.
    const job = await api.render(savedProject.id, savedProject.export || {}, null);
    setShowExport(true);
    return job;
  }, [notify]);

  const save = useCallback(async () => {
    try {
      const hadEdits = ed.dirty;
      const saved = await ed.save();
      if (autoExportOnSave && hadEdits) {
        setAutoExportBusy(true);
        try {
          const job = await queueAutomaticExport(saved || ed.getProject());
          if (job) notify(job.status === "done" ? "Proyek disimpan; ekspor sudah selesai." : "Proyek disimpan; ekspor otomatis masuk antrean.", "ok");
        } finally { setAutoExportBusy(false); }
      } else notify(hadEdits ? "Proyek disimpan." : "Proyek sudah mutakhir; tidak perlu render ulang.", "ok");
    } catch (e) { notify(`Gagal menyimpan/menjadwalkan ekspor: ${e.message}`, "err"); }
  }, [ed, notify, autoExportOnSave, queueAutomaticExport]);

  const saveToFile = async () => {
    const p = ed.getProject();
    const data = JSON.stringify({ ...p, format: "drone-video-compiler-project", saved_at: new Date().toISOString() }, null, 2);
    const fname = `${p.name.replace(/[\\/:*?"<>|]+/g, "_")}.dvcproj.json`;
    try {
      if (window.showSaveFilePicker) {
        const h = await window.showSaveFilePicker({ suggestedName: fname, types: [{ description: "Proyek Drone Video Compiler", accept: { "application/json": [".json"] } }] });
        const w = await h.createWritable(); await w.write(data); await w.close();
      } else {
        const a = document.createElement("a");
        a.href = URL.createObjectURL(new Blob([data], { type: "application/json" })); a.download = fname; a.click();
        setTimeout(() => URL.revokeObjectURL(a.href), 2000);
      }
      const hadEdits = ed.dirty;
      const saved = await ed.save();
      notify("Proyek disimpan ke file dan ke pustaka proyek.", "ok");
      if (autoExportOnSave && hadEdits) { const job = await queueAutomaticExport(saved || p); if (job) setShowExport(true); }
    } catch (e) { if (e.name !== "AbortError") notify(e.message, "err"); }
  };

  const ensureSaved = useCallback(async (override) => (override || ed.dirty ? ed.save(override) : ed.getProject()), [ed]);

  // ------------------------------------------------------------- aksi klip
  const addMedia = (list) => commit((p) => {
    const have = new Set(p.media.map((x) => x.id));
    const add = list.filter((x) => !have.has(x.id));
    return add.length ? { ...p, media: [...p.media, ...add] } : p;
  });

  const placeClip = (p, c) => {
    const overl = p.clips.some((x) => x.track === c.track && x.start < clipEnd(c) - 1e-3 && clipEnd(x) > c.start + 1e-3);
    if (overl && (c.track === "V1" || c.track === "A1")) c.start = round3(trackEnd(p, c.track));
    return c;
  };

  const dropMedia = (mid, trackId, t) => {
    const m = mm[mid];
    if (!m || m.missing || isTrackLocked(ed.getProject(), trackId)) return;
    const c = newClip(m.kind, trackId, t, m);
    commit((p) => ({ ...p, clips: [...p.clips, c] }));
    setSelectedId(c.id);
  };
  const dropText = (trackId, t) => {
    if (isTrackLocked(ed.getProject(), trackId)) { notify("Track terkunci.", "warn"); return; }
    const c = newClip("text", trackId, t);
    commit((p) => ({ ...p, clips: [...p.clips, c] }));
    setSelectedId(c.id);
  };
  const addAtPlayhead = (m) => {
    if (!m) { dropText("T1", time); return; }
    const tr = defaultTrackFor(m);
    if (m.missing || isTrackLocked(ed.getProject(), tr)) { notify("Media tidak tersedia atau track terkunci.", "warn"); return; }
    commit((p) => {
      const c = placeClip(p, newClip(m.kind, tr, time, m));
      setSelectedId(c.id);
      return { ...p, clips: [...p.clips, c] };
    });
  };
  const removeMedia = (m) => {
    if (project.clips.some(c => c.media_id === m.id && isTrackLocked(project, c.track))) { notify("Media dipakai track terkunci.", "warn"); return; }
    const used = project.clips.filter((c) => c.media_id === m.id).length;
    const remove = () => commit((p) => ({ ...p, media: p.media.filter((x) => x.id !== m.id), clips: p.clips.filter((c) => c.media_id !== m.id) }));
    if (!used) { remove(); return; }
    setActionDialog({ kind: "confirm", title: "Hapus media dari proyek?", message: `"${m.name}" dipakai ${used} klip di timeline. Media dan klip terkait akan dihapus dari proyek. File asli di komputer tidak dihapus.`, confirmText: "Hapus media & klip", tone: "danger", onConfirm: remove });
  };

  const doSplit = () => {
    const p = ed.getProject();
    const splitAt = Math.max(0,Math.round(time*(Number(p.settings?.fps)||30))/(Number(p.settings?.fps)||30));
    if (selected && isTrackLocked(p, selected.track)) { notify("Track terkunci.", "warn"); return; }
    if (selected?.link_group && p.clips.some(c=>c.link_group===selected.link_group&&isTrackLocked(p,c.track))) { notify("Split diblokir karena salah satu track A/V tertaut terkunci.", "warn"); return; }
    const targets = selected ? (splitAt > selected.start && splitAt < clipEnd(selected)
      ? (selected.link_group ? p.clips.filter(c => (c.id===selected.id||c.link_group===selected.link_group)&&splitAt>c.start&&splitAt<clipEnd(c)) : [selected]) : [])
      : p.clips.filter((c) => splitAt > c.start && splitAt < clipEnd(c) && !p.tracks.find((t) => t.id === c.track)?.locked && !(c.link_group && p.clips.some(x=>x.link_group===c.link_group&&isTrackLocked(p,x.track))));
    if (targets.some(animated)) { notify("Split klip dengan keyframe dibatasi. Hapus keyframe terlebih dahulu.", "warn"); return; }
    if (!targets.length) { notify("Tidak ada klip di posisi playhead untuk di-split."); return; }
    commit((cur) => {
      let clips = cur.clips;
      const linkedGroups = new Set(targets.map(c=>c.link_group).filter(Boolean));
      for (const c of targets) {
        const r = splitClip(c, splitAt);
        if (r) clips = clips.flatMap((x) => (x.id === c.id ? r : [x]));
      }
      // A/V pairs stay linked per segment. After a split, left and right segments
      // receive distinct group IDs so dragging one segment cannot move every segment.
      for (const oldGroup of linkedGroups) {
        const members=clips.filter(c=>c.link_group===oldGroup), keys=new Map();
        for (const member of members) {
          const key=[member.start,member.duration,member.in||0].map(v=>Number(v).toFixed(5)).join('|');
          if(!keys.has(key))keys.set(key,uid('link'));
          member.link_group=keys.get(key);
        }
      }
      return { ...cur, clips };
    });
  };
  const doDelete = () => {
    if (!selected) { notify("Pilih klip yang akan dihapus."); return; }
    if (isTrackLocked(project, selected.track)) { notify("Track terkunci.", "warn"); return; }
    if (selected.link_group && project.clips.some(c=>c.link_group===selected.link_group&&isTrackLocked(project,c.track))) { notify("Hapus diblokir karena salah satu track A/V tertaut terkunci.", "warn"); return; }
    commit((p) => ({ ...p, clips: p.clips.filter((c) => c.id !== selected.id && !(selected.link_group && c.link_group === selected.link_group)) }));
    setSelectedId(null);
  };
  const doRippleDelete = () => {
    if (!selected) return;
    const result = rippleDelete(ed.getProject(), selected.id);
    if (result.error) { notify(result.error, "warn"); return; }
    setPlaying(false); commit(result.project); setSelectedId(null);
    setTime(t => Math.min(t, projectDuration(result.project)));
  };
  const doRippleAll = () => {
    if (!selected) { notify("Pilih klip untuk Multi-track Ripple.", "warn"); return; }
    const result = rippleAll(ed.getProject(), selected.id);
    if (result.error) { notify(result.error, "warn"); return; }
    setPlaying(false); commit(result.project); setSelectedId(null);
    setTime(t => Math.min(t, projectDuration(result.project)));
  };
  const doRollingEdit = () => {
    if (!selected) { notify("Pilih klip pertama pada pasangan rolling edit.", "warn"); return; }
    const result = rolling(ed.getProject(), selected.id, time, mm);
    if (result.error) { notify(result.error, "warn"); return; }
    commit(result.project);
  };
  const doLinkAudio = () => {
    if (!selected) { notify("Pilih klip video terlebih dahulu.", "warn"); return; }
    const result = createLinkedAudio(ed.getProject(), selected.id, mm);
    if (result.error) { notify(result.error, "warn"); return; }
    commit(result.project); setSelectedId(result.audio_clip_id || selected.id);
    notify("Audio sumber dipisahkan dan ditautkan ke video.", "ok");
  };
  const doCopyAttributes = () => {
    if (!selected) { notify("Pilih klip untuk menyalin atribut.", "warn"); return; }
    setCopiedAttributes(styleOf(selected)); notify("Atribut visual klip disalin.", "ok");
  };
  const doPasteAttributes = () => {
    if (!selected || !copiedAttributes) return;
    const result = pasteStyle(ed.getProject(), selected.id, copiedAttributes);
    if (result.error) { notify(result.error, "warn"); return; }
    commit(result.project); notify("Atribut visual diterapkan ke klip terpilih.", "ok");
  };
  const doDuplicate = () => {
    if (!selected || isTrackLocked(project, selected.track)) return;
    const group = selected.link_group ? uid('link') : null;
    const originals = selected.link_group ? project.clips.filter(c=>c.link_group===selected.link_group) : [selected];
    if (originals.some(c=>isTrackLocked(project,c.track))) { notify('Salah satu track tertaut terkunci.','warn'); return; }
    const copies = originals.map(c=>({...c,id:uid('c'),start:round3(c.start+selected.duration),transition:'none',...(group?{link_group:group}:{})}));
    commit((p) => ({ ...p, clips: [...p.clips, ...copies] }));
    setSelectedId(copies.find(c=>c.link_role==='video')?.id||copies[0].id);
  };
  const livePatch = (id, patch) => live((p) => ({ ...p, clips: p.clips.map((c) => (c.id === id ? { ...c, ...patch } : c)) }));
  const addAdjustmentLayer = () => {
    const p=ed.getProject();let track=p.tracks.find(t=>t.id==='V3');
    if(track?.locked){notify('Track V3 terkunci.','warn');return;}
    const id=uid('c');
    commit(cur=>{
      let tracks=cur.tracks;
      if(!tracks.some(t=>t.id==='V3')){
        const at=Math.max(0,tracks.findIndex(t=>t.id==='V2'));
        tracks=[...tracks.slice(0,at),{id:'V3',kind:'video',name:'V3 · Adjustment Layer',hidden:false,muted:false,volume:1,locked:false},...tracks.slice(at)];
      }
      return {...cur,tracks,clips:[...cur.clips,{id,track:'V3',start:round3(time),duration:5,in:0,opacity:1,keyframes:{},effects:[],adjustment:{brightness:0,contrast:1,saturation:1,blur:0}}]};
    });
    setSelectedId(id);
  };
  const openLayouts = async () => {
    try {
      const payload = await api.layouts();
      setLayoutOptions(payload.layouts || []);
      const meta=projectEventMetadata(project);
      setLayoutDraft(old => ({ location:old?.location||meta.location||project.name, date:old?.date||meta.date, time:old?.time||meta.time, timezone:old?.timezone||meta.timezone, reference:old?.reference||meta.reference, passengers:old?.passengers||"", vehicles:old?.vehicles||"", duration:old?.duration||"8" }));
      setShowLayouts((value) => !value);
    } catch (e) { notify(`Template tidak dapat dimuat: ${e.message}`, "err"); }
  };
  const captureScene = async () => {
    if(layoutBusy||!sceneName.trim())return;
    setLayoutBusy(true);
    try{const current=ed.getProject();const status=await api.mediaStatus(current.media.map(m=>m.id));const fresh={...current,media:current.media.map(m=>status[m.id]||m)};await api.captureLayout(sceneName.trim(),time,fresh);setLayoutOptions((await api.layouts()).layouts||[]);setSceneName('');notify('Scene teks/shape/aset tersimpan dan dapat diekspor.','ok');}
    catch(e){notify(e.message,'err');}finally{setLayoutBusy(false);}
  };
  const applyLayout = async (layoutId) => {
    if (layoutBusy) return;
    setLayoutBusy(true);
    try {
      const d = layoutDraft || {};
      const meta=projectEventMetadata(project);
      const eventDate=d.date||meta.date;
      const reference=d.reference||meta.reference;
      const dayLabel = institutionalDayLabel(eventDate, reference);
      if (reference && !dayLabel) throw new Error("Tanggal monitoring dan acuan H harus valid (YYYY-MM-DD).");
      const length = Number(d.duration || 8);
      if (!Number.isFinite(length) || length < 0.1 || length > 3600) throw new Error("Durasi template harus 0,1–3600 detik.");
      for (const key of ["passengers","vehicles"]) if (d[key] && !/^\d{1,12}$/.test(d[key])) throw new Error("Statistik harus bilangan bulat nonnegatif tanpa pemisah.");
      const values = {
        location: meta.location || project.name || "Nama Simpul",
        date: eventDate || "Tanggal belum teridentifikasi",
        time: meta.time || "Jam belum teridentifikasi",
        timezone: meta.timezone || "WIB",
        traffic: meta.traffic || "Tidak Teridentifikasi",
        source: meta.source || "Sumber video",
        ...Object.fromEntries(Object.entries(d).filter(([k,v])=>k!=="duration" && k!=="reference" && v!=="")),
        day_label:dayLabel || "Pantauan udara",
        passengers:d.passengers ? Number(d.passengers).toLocaleString("id-ID") : "",
        vehicles:d.vehicles ? Number(d.vehicles).toLocaleString("id-ID") : "",
      };
      const result = await api.applyLayout(project.id, layoutId, { start: time, duration: length, values, dry_run: true });
      const inserted = result.created_clips || [];
      if (inserted.some(c=>c.track==="T1") && isTrackLocked(ed.getProject(), "T1")) throw new Error("Track T1 terkunci. Template tidak diterapkan.");
      if (inserted.some(c=>c.track==="I1") && isTrackLocked(ed.getProject(), "I1")) throw new Error("Track I1 terkunci. Buka kunci untuk memakai aset template.");
      const createdMedia=result.created_media||[];
      commit((current) => ({ ...current, media:[...current.media,...createdMedia.filter(m=>!current.media.some(x=>x.id===m.id))], clips: [...current.clips, ...inserted] }));
      if (inserted.length) setSelectedId(inserted[0].id);
      setShowLayouts(false);
      notify(result.message || "Template komposisi diterapkan.", "ok");
    } catch (e) { notify(e.message || "Template gagal diterapkan.", "err"); }
    finally { setLayoutBusy(false); }
  };

  // ------------------------------------------------------------- pintasan keyboard
  const keyRef = useRef();
  keyRef.current = (e) => {
    if (e.target.closest?.('[role="dialog"], [role="alertdialog"]')) return;
    const tag = e.target.tagName;
    const typing = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || e.target.isContentEditable;
    const mod = e.ctrlKey || e.metaKey;
    if (mod && e.key.toLowerCase() === "s") { e.preventDefault(); save(); return; }
    if (typing || e.target.closest?.("button, a, [role=button]")) return;
    if (mod && e.key.toLowerCase() === "z" && !e.shiftKey) { e.preventDefault(); undo(); }
    else if (mod && (e.key.toLowerCase() === "y" || (e.key.toLowerCase() === "z" && e.shiftKey))) { e.preventDefault(); redo(); }
    else if (mod && e.key.toLowerCase() === "d") { e.preventDefault(); doDuplicate(); }
    else if (e.key === " ") { e.preventDefault(); togglePlay(); }
    else if (e.key === "Delete" || e.key === "Backspace") { e.preventDefault(); if (e.shiftKey) doRippleDelete(); else doDelete(); }
    else if (e.key.toLowerCase() === "s") doSplit();
    else if (e.key === "Home") { setPlaying(false); setTime(0); }
    else if (e.key === "End") { setPlaying(false); setTime(projectDuration(ed.getProject())); }
    else if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
      e.preventDefault();
      const d = (e.shiftKey ? 1 : 1 / (project.settings?.fps || 30)) * (e.key === "ArrowLeft" ? -1 : 1);
      setPlaying(false); setTime((t) => clamp(t + d, 0, projectDuration(ed.getProject())));
    } else if (e.key === "Escape") setSelectedId(null);
    else if (e.key === "+" || e.key === "=") setZoom((z) => clamp(z * 1.3, 2, 400));
    else if (e.key === "-") setZoom((z) => clamp(z / 1.3, 2, 400));
  };
  useEffect(() => { const f = (e) => keyRef.current(e); window.addEventListener("keydown", f); return () => window.removeEventListener("keydown", f); }, []);

  const togglePlay = () => {
    if (!playing && time >= projectDuration(ed.getProject()) - 0.05) setTime(0);
    setPlaying((v) => !v);
  };

  const onPanelSplitterDown = (e, panel) => {
    if (e.button !== 0) return;
    e.preventDefault();
    const x0 = e.clientX;
    const initial = panel === "media" ? binWidth : inspectorWidth;
    let finalWidth = initial;
    const move = (ev) => {
      const dx = ev.clientX - x0;
      finalWidth = panel === "media"
        ? clamp(initial + dx, 210, 440)
        : clamp(initial - dx, 220, 440);
      if (panel === "media") setBinWidth(finalWidth); else setInspectorWidth(finalWidth);
    };
    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      window.removeEventListener("pointercancel", up);
      document.body.classList.remove("dvc-panel-resizing");
      persistCompilerLayout(panel === "media" ? { mediaBinWidth: finalWidth } : { inspectorWidth: finalWidth });
    };
    document.body.classList.add("dvc-panel-resizing");
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up, { once: true });
    window.addEventListener("pointercancel", up, { once: true });
  };
  const onPanelSplitterKey = (e, panel) => {
    if (!["ArrowLeft", "ArrowRight"].includes(e.key)) return;
    e.preventDefault();
    const delta = e.key === "ArrowRight" ? 16 : -16;
    if (panel === "media") {
      const value = clamp(binWidth + delta, 210, 440);
      setBinWidth(value); persistCompilerLayout({ mediaBinWidth: value });
    } else {
      const value = clamp(inspectorWidth - delta, 220, 440);
      setInspectorWidth(value); persistCompilerLayout({ inspectorWidth: value });
    }
  };
  const onSplitterDown = (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    const y0 = e.clientY, h0 = tlH;
    let finalHeight = h0;
    const move = (ev) => {
      finalHeight = clamp(h0 - (ev.clientY - y0), 180, Math.max(180, Math.min(520, window.innerHeight * 0.46)));
      setTlH(finalHeight);
    };
    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      window.removeEventListener("pointercancel", up);
      document.body.classList.remove("dvc-panel-resizing", "dvc-row-resizing");
      persistCompilerLayout({ timelineHeight: finalHeight });
    };
    document.body.classList.add("dvc-panel-resizing", "dvc-row-resizing");
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up, { once: true });
    window.addEventListener("pointercancel", up, { once: true });
  };

  const goHome = () => {
    if (!ed.dirty) { window.location.hash = "#/"; return; }
    setActionDialog({ kind: "confirm", title: "Kembali ke daftar proyek?", message: "Perubahan belum disimpan. Tetap kembali? Perubahan yang belum disimpan dapat hilang.", confirmText: "Tetap kembali", tone: "danger", onConfirm: () => { window.location.hash = "#/"; } });
  };
  const rename = () => {
    setDialogValue(project.name);
    setActionDialog({ kind: "prompt", title: "Ganti nama proyek", message: "Masukkan nama proyek yang baru.", confirmText: "Simpan nama", onConfirm: (value) => {
      if (!value.trim()) { notify("Nama proyek tidak boleh kosong.", "warn"); return; }
      commit((p) => ({ ...p, name: value.trim() }));
    }});
  };
  const submitActionDialog = async () => {
    if (!actionDialog?.onConfirm || dialogBusy) return;
    if (actionDialog.kind === "prompt" && !dialogValue.trim()) { notify("Nama proyek tidak boleh kosong.", "warn"); return; }
    setDialogBusy(true);
    try { await actionDialog.onConfirm(dialogValue); setActionDialog(null); }
    catch (e) { notify(e.message || String(e), "err"); }
    finally { setDialogBusy(false); }
  };

  if (ed.error && !project) return <div className="home dvc-editor-load-state"><div className="note err" role="alert"><b>Proyek belum dapat dimuat dari penyimpanan lokal.</b><p>{ed.error}</p><p>Data proyek tidak dihapus. Periksa koneksi API lokal dan lokasi penyimpanan, lalu coba lagi.</p><button type="button" className="btn primary" onClick={ed.reload} disabled={ed.loading}>Coba muat ulang</button> <a className="btn" href="#/">Kembali ke daftar proyek</a></div></div>;
  if (!project) return <div className="home dvc-editor-load-state"><div className="note"><b>{ed.loading ? "Memuat proyek…" : "Menunggu data proyek"}</b><p>Editor membaca file proyek dari backend lokal. Tampilan tidak akan mengosongkan atau menghapus data saat proses pemuatan gagal.</p><button type="button" className="btn" onClick={ed.reload} disabled={ed.loading}>Coba lagi</button></div></div>;
  const selectedLocked = !!selected && isTrackLocked(project, selected.track);
  const btn = (n, label, onClick, opts = {}) => (
    <button className={`tb ${opts.cls || ""}`} onClick={onClick} disabled={opts.disabled} title={opts.title || label}><Icon n={n} size={16} /><span>{label}</span></button>);
  const openExport = () => {
    setPlaying(false);
    if (missing.some((m) => project.clips.some((c) => c.media_id === m.id))) {
      notify("Ada media yang hilang dan masih dipakai klip — panggil ulang dulu sebelum export.", "warn");
      setShowMissing(true);
      return;
    }
    setShowExport(true);
  };
  const activeWorkflowStep = showExport ? 6 : showGovernance ? 5 : selected ? 4 : project.clips.length ? 3 : project.media.length ? 2 : 1;
  const workflowSteps = [
    [1, "Project setup", () => { setSelectedId(null); setWorkspace("edit"); }],
    [2, "Import media", () => importRef.current?.()],
    [3, "Assemble timeline", () => setWorkspace("timeline")],
    [4, "Edit & inspect", () => setWorkspace("edit")],
    [5, "Review & governance", () => setShowGovernance(true)],
    [6, "Export & verify", openExport],
  ];

  return (
    <div className={`ed dvc-workspace dvc-workspace-${workspace}`} style={{ "--dvc-timeline-height": `${tlH}px`, "--dvc-bin-width": `${binWidth}px`, "--dvc-inspector-width": `${inspectorWidth}px`, "--dvc-track-header-width": `${trackHeaderWidth}px` }}>
      <header className="toolbar">
        <div className="dvc-project-line"><button className="ib" onClick={goHome} title="Daftar proyek"><Icon n="back" /></button>
        <Logo size={26} />
        <button className="pname" onClick={rename} title="Ganti nama proyek">{project.name}{ed.dirty && <i className="dirty" title="Ada perubahan belum disimpan" />}</button>
        <span className="dvc-save-state" role="status">{ed.saving ? "Menyimpan…" : ed.dirty ? "Belum disimpan" : "Tersimpan"}</span>
        <span className="dvc-project-context">Video Compiler / Editor</span></div>
        <nav className="dvc-workflow" aria-label="Alur produksi enam tahap">
          {workflowSteps.map(([step, label, action], index) => <React.Fragment key={step}>
            {index > 0 && <span className="dvc-workflow-arrow" aria-hidden="true">›</span>}
            <button type="button" className={`dvc-workflow-step ${activeWorkflowStep === step ? "active" : ""} ${step < activeWorkflowStep ? "complete" : ""}`} aria-current={activeWorkflowStep === step ? "step" : undefined} onClick={action}>
              <b>{step}</b><span>{label}</span>
            </button>
          </React.Fragment>)}
        </nav>
        <div className="dvc-action-line" aria-label="Command ribbon">
          <div className="tb-group" aria-label="Perintah editing">
            <div className="dvc-ribbon-group"><span className="dvc-ribbon-label">Media & template</span>
            <div className="dvc-command-cluster" aria-label="Media dan template">
              {btn("import", "Import", () => importRef.current?.(), { title: "Impor media (video, audio, gambar)" })}
              {btn("layers", "Template", openLayouts, { title: "Tambahkan layout teks editable" })}
            </div>
          </div>
            <div className="dvc-ribbon-group"><span className="dvc-ribbon-label">Operasi klip</span>
            <div className="dvc-command-cluster" aria-label="Operasi klip">
              {btn("split", "Potong klip", doSplit, { title: "Bagi klip di playhead (S)" })}
              {btn("trash", "Delete", doDelete, { disabled: !selected || selectedLocked, title: "Hapus klip terpilih (Delete)" })}
              {btn("trash", "Ripple", doRippleDelete, { disabled: !selected || selectedLocked, title: "Hapus dan rapatkan track ini saja (Shift+Delete)" })}
            </div>
          </div>
            <div className="dvc-ribbon-group"><span className="dvc-ribbon-label">Riwayat</span>
            <div className="dvc-command-cluster" aria-label="Riwayat perubahan">
              {btn("undo", "Undo", undo, { disabled: !ed.canUndo, title: "Undo (Ctrl+Z)" })}
              {btn("redo", "Redo", redo, { disabled: !ed.canRedo, title: "Redo (Ctrl+Y)" })}
            </div>
          </div>
            <div className="dvc-ribbon-group"><span className="dvc-ribbon-label">Proyek & template</span>
            <div className="dvc-command-cluster" aria-label="Penyimpanan proyek">
              {btn("save", ed.saving ? "Menyimpan…" : "Save Project", save, { title: "Simpan proyek (Ctrl+S)", cls: ed.dirty ? "attn" : "" })}
              {btn("file", "Simpan ke file", saveToFile, { title: "Simpan salinan proyek (.json) ke folder pilihan" })}
              <button type="button" className="tb" onClick={exportFullTemplate} title="Ekspor template lengkap: animasi, efek, track, shape, teks, transisi"><Icon n="file" size={15}/><span>Ekspor Template</span></button>
              <button type="button" className="tb" onClick={()=>fullTemplateRef.current?.click()} title="Terapkan template lengkap ke media di Media Bin"><Icon n="import" size={15}/><span>Impor Template</span></button>
              <input ref={fullTemplateRef} hidden type="file" accept=".json,.dvctemplate.json" onChange={e=>{const f=e.target.files?.[0];e.target.value="";void importFullTemplate(f);}} />
            </div>
          </div>
          </div>
        <label className="dvc-auto-export-toggle" title="Saat Save Project ditekan, simpan proyek lalu antrekan render otomatis">
          <input type="checkbox" checked={autoExportOnSave} disabled={autoExportBusy} onChange={e=>{const value=e.target.checked;setAutoExportOnSave(value);try{writeCompilerPreference("dvc-auto-export-on-save",value?"1":"0");}catch{}}}/>
          <span>{autoExportBusy ? "Menyiapkan ekspor…" : "Auto-export saat Save"}</span>
        </label>
        {missing.length > 0 && <button className="tb missing" onClick={() => setShowMissing(true)} title="Beberapa file media berpindah folder atau tidak ditemukan"><Icon n="folder" size={16} /><span>{missing.length} media hilang</span></button>}
        <button className="tb primary" onClick={openExport} disabled={!project.clips.length}><Icon n="export" size={16} /><span>Export</span></button></div>
        <div className="dvc-workspace-line" role="group" aria-label="Workspace tools">
          <div className="dvc-tool-group" aria-label="Workspace">
            <span className="dvc-tool-label">Workspace</span>
            {[ ["edit","Editing"], ["preview","Preview fokus"], ["timeline","Timeline fokus"] ].map(([id,label]) => <button key={id} type="button" className={`btn sm ${workspace===id ? "on" : ""}`} aria-pressed={workspace===id} onClick={()=>setWorkspace(id)}>{label}</button>)}
            <button type="button" className="btn sm" onClick={()=>setShowGeometry(v=>!v)} aria-expanded={showGeometry}>Ukuran panel</button>
          </div>
          <div className="dvc-tool-group" aria-label="Sequence dan edit">
            <span className="dvc-tool-label">Sequence & edit</span>
            <button type="button" className="btn sm" onClick={()=>{setPlaying(false);setShowProduction(v=>!v);}}>Split / Kolase</button>
            <button type="button" className="btn sm" onClick={addAdjustmentLayer} title="Tambahkan efek komposit di atas track video">Adjustment Layer</button>
            <button type="button" className="btn sm" disabled={!selected} onClick={doRollingEdit} title="Rolling edit pada batas klip terpilih dan klip berikutnya">Rolling Edit</button>
            <button type="button" className="btn sm" disabled={!selected} onClick={doRippleAll} title="Ripple semua track secara sinkron">Multi-track Ripple</button>
            <button type="button" className="btn sm" disabled={!selected || !mm[selected.media_id]?.has_audio} onClick={doLinkAudio} title="Pisahkan audio sumber dan tautkan ke video">Link A/V</button>
          </div>
          <div className="dvc-tool-group" aria-label="Attributes">
            <span className="dvc-tool-label">Attributes</span>
            <button type="button" className="btn sm" disabled={!selected} onClick={doCopyAttributes} title="Salin transformasi dan efek klip">Copy Attributes</button>
            <button type="button" className="btn sm" disabled={!selected || !copiedAttributes} onClick={doPasteAttributes} title="Tempel atribut visual ke klip">Paste Attributes</button>
          </div>
          <div className="dvc-tool-group" aria-label="Marker dan view">
            <span className="dvc-tool-label">Marker & view</span>
            <button type="button" className="btn sm" onClick={()=>{const label=window.prompt('Catatan marker pada playhead');if(label)commit(p=>marker(p,time,label));}}>Tambah marker</button>
            <button type="button" className="btn sm" onClick={async()=>{try{await ed.save();const p=await api.duplicateProject(project.id,project.name+' · Alternatif');window.location.hash='#/p/'+p.id;}catch(e){notify(e.message,'err');}}}>Alternatif edit</button>
            {(project.settings?.markers||[]).length>0&&<select aria-label="Navigasi marker" value="" onChange={e=>{if(e.target.value!== ''){setTime(Number(e.target.value));setPlaying(false);}}}><option value="">Marker ({project.settings.markers.length})</option>{project.settings.markers.map(m=><option key={m.id} value={m.time}>{fmtTime(m.time)} · {m.label}</option>)}</select>}
            <button type="button" className={`btn sm ${safeArea ? "on" : ""}`} aria-pressed={safeArea} onClick={()=>setSafeArea(v=>!v)}>Safe area</button>
          </div>
          <ProjectGovernancePanel project={project} onSaved={ensureSaved} notify={notify} open={showGovernance} onToggle={setShowGovernance}/>
        </div>
        {showGeometry && <div className="dvc-geometry-popover" role="dialog" aria-label="Workspace geometry">
          <div className="dvc-geometry-head"><b>Workspace geometry</b><button type="button" className="ib" onClick={()=>setShowGeometry(false)} aria-label="Tutup">×</button></div>
          <label>Media Bin <output>{binWidth} px</output><input type="range" min="210" max="440" step="2" value={binWidth} onChange={e=>{const v=Number(e.target.value);setBinWidth(v);}} onPointerUp={()=>persistCompilerLayout({mediaBinWidth:binWidth})} onKeyUp={()=>persistCompilerLayout({mediaBinWidth:binWidth})}/></label>
          <label>Inspector <output>{inspectorWidth} px</output><input type="range" min="220" max="440" step="2" value={inspectorWidth} onChange={e=>{const v=Number(e.target.value);setInspectorWidth(v);}} onPointerUp={()=>persistCompilerLayout({inspectorWidth})} onKeyUp={()=>persistCompilerLayout({inspectorWidth})}/></label>
          <label>Timeline <output>{tlH} px</output><input type="range" min="180" max="520" step="2" value={tlH} onChange={e=>{const v=Number(e.target.value);setTlH(v);}} onPointerUp={()=>persistCompilerLayout({timelineHeight:tlH})} onKeyUp={()=>persistCompilerLayout({timelineHeight:tlH})}/></label>
          <label>Track header <output>{trackHeaderWidth} px</output><input type="range" min="168" max="320" step="2" value={trackHeaderWidth} onChange={e=>{const v=Number(e.target.value);setTrackHeaderWidth(v);}} onPointerUp={()=>persistCompilerLayout({trackHeaderWidth})} onKeyUp={()=>persistCompilerLayout({trackHeaderWidth})}/></label>
          <small>Nilai tersimpan ke preferensi workspace lokal dan backend.</small>
        </div>}
        {(ed.error || autoSaveError) && <div className="dvc-persistence-warning" role="alert"><span>{autoSaveError ? `Autosave belum berhasil: ${autoSaveError}` : `Penyegaran proyek tertunda: ${ed.error}. Snapshot terakhir tetap ditampilkan.`}</span><button type="button" className="btn sm" onClick={async()=>{setAutoSaveError("");if(ed.dirty){try{await ed.save();}catch(error){setAutoSaveError(error?.message||String(error));return;}}ed.reload();}} disabled={ed.loading}>Coba lagi</button></div>}
      </header>
      {showProduction&&<PlatformDialog open={showProduction} title="Studio produksi" wide onClose={()=>setShowProduction(false)}><ProductionStudio project={project} embedded/></PlatformDialog>}
      {showLayouts && <div className="layout-template-popover"><div className="layout-template-head"><b>Template Studio · Scene Graph</b><button className="ib" onClick={() => setShowLayouts(false)}>×</button></div><p>Layer teks dan shape ditambahkan pada playhead. Tanggal, jam, zona waktu, lokasi, dan sumber diisi otomatis dari metadata proyek, metadata media, atau slot video. Statistik hanya diisi dari sumber resmi.</p>
        {layoutDraft && <div className="dvc-layout-fields">{[["location","Nama simpul","text"],["date","Tanggal monitoring","date"],["time","Jam / rentang rujukan","text"],["timezone","Zona waktu","text"],["reference","Tanggal acuan H","date"],["passengers","Penumpang resmi","text"],["vehicles","Kendaraan resmi","text"],["duration","Durasi layer (detik)","number"]].map(([key,label,type])=><label key={key} className="field">{label}<input type={type} value={layoutDraft[key]} onChange={e=>setLayoutDraft(old=>({...old,[key]:e.target.value}))}/></label>)}</div>}
        <div className="scene-template-capture"><label className="field">Nama scene reusable<input maxLength={100} value={sceneName} onChange={e=>setSceneName(e.target.value)} placeholder="Nama preset teks, shape, dan aset"/></label><button type="button" className="btn sm" disabled={layoutBusy||!sceneName.trim()} onClick={captureScene}>Simpan layer aktif sebagai scene</button><p className="muted xs">Capture layer teks/shape T1 dan aset gambar tersimpan I1 di playhead (termasuk keyframe). Footage video/audio tidak disalin. Aset impor harus tersedia pada folder Aset Editor saat template dipakai di PC lain. Gunakan token seperti <code>{'{{location}}'}</code> atau <code>{'{{date}}'}</code> untuk data dinamis. Logo dan footage tetap di Media Bin.</p></div>
        <button type="button" className="btn" onClick={()=>sceneFileRef.current?.click()}>Impor template scene (.json)</button><input hidden ref={sceneFileRef} type="file" accept=".json" onChange={e=>{const file=e.target.files?.[0];e.target.value="";void importScene(file);}}/>
        {layoutOptions.map((layout) => <div className="dvc-template-row" key={layout.id}><button className="layout-template-option" disabled={layoutBusy} onClick={() => applyLayout(layout.id)}><b>{layout.name}</b><small>{layout.description}</small><span>{layout.element_count} layer</span></button>{layout.id.startsWith("scene_")&&<button type="button" className="btn sm" onClick={()=>downloadScene(layout.id)}>Ekspor template</button>}</div>)}</div>}
      <div className="ed-mid">
        <MediaBin media={project.media.map((m) => mm[m.id] || m)} onRelink={() => setShowMissing(true)} onImported={(l) => { addMedia(l); notify(`${l.length} media diimpor.`, "ok"); }} onRemove={removeMedia}
          onAdd={addAtPlayhead} notify={notify} importRef={importRef} />
        <div className="dvc-panel-splitter vertical" role="separator" aria-orientation="vertical" aria-label="Ubah lebar Media Bin" aria-valuenow={binWidth} tabIndex={0}
          onPointerDown={e=>onPanelSplitterDown(e,"media")} onKeyDown={e=>onPanelSplitterKey(e,"media")} title="Seret untuk mengubah lebar Media Bin; gunakan tombol panah kiri/kanan" />
        <Preview safeArea={safeArea} project={project} mm={mm} time={time} playing={playing} onPlayingChange={setPlaying} onTime={setTime}
          selectedId={selectedId} onSelect={setSelectedId} onLivePatch={livePatch} onCommitFrom={(snap) => commit((p) => p, snap)} />
        <div className="dvc-panel-splitter vertical" role="separator" aria-orientation="vertical" aria-label="Ubah lebar Inspector" aria-valuenow={inspectorWidth} tabIndex={0}
          onPointerDown={e=>onPanelSplitterDown(e,"inspector")} onKeyDown={e=>onPanelSplitterKey(e,"inspector")} title="Seret untuk mengubah lebar Inspector; gunakan tombol panah kiri/kanan" />
        <Inspector project={project} mm={mm} selected={selected} live={live} commit={commit} time={time}
          onSplit={doSplit} onDelete={doDelete} onDuplicate={doDuplicate} notify={notify} />
      </div>
      <div className="splitter dvc-timeline-splitter" role="separator" aria-orientation="horizontal" aria-label="Ubah tinggi timeline" tabIndex={0}
        onPointerDown={onSplitterDown} title="Seret untuk mengubah tinggi timeline" />
      <Timeline project={project} mm={mm} zoom={zoom} setZoom={setZoom} time={time} onSeek={(t) => { setPlaying(false); setTime(t); }}
        selectedId={selectedId} onSelect={setSelectedId} live={live} commit={commit} onDropMedia={dropMedia} onDropText={dropText}
        notify={notify} snapOn={snapOn} setSnapOn={setSnapOn} trackHeaderWidth={trackHeaderWidth} />
      {showMissing && missing.length > 0 && <MissingMedia missing={missing} project={project} notify={notify} onRelinked={onRelinked}
        onClose={() => setShowMissing(false)} />}
      {showExport && <ExportDialog project={project} mm={mm} system={system} onClose={() => setShowExport(false)} ensureSaved={ensureSaved}
        notify={(t) => notify(t, "err")} onExportSettings={(x) => commit((p) => ({ ...p, export: { ...p.export, ...x } }))} />}
      <PlatformDialog open={!!actionDialog} title={actionDialog?.title} onClose={() => setActionDialog(null)} onConfirm={submitActionDialog}
        confirmText={actionDialog?.confirmText} tone={actionDialog?.tone} busy={dialogBusy}>
        <p>{actionDialog?.message}</p>
        {actionDialog?.kind === "prompt" && <label className="dvp-dialog-field">Nama proyek<input autoFocus value={dialogValue} maxLength={120} onChange={(e) => setDialogValue(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter" && dialogValue.trim()) void submitActionDialog(); }} /></label>}
      </PlatformDialog>
    </div>
  );
}
