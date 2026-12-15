import {useEffect,useState} from "react";

async function call(path,method="GET",body){
 const r=await fetch("/api/compiler"+path,{method,headers:body?{"Content-Type":"application/json"}:undefined,body:body?JSON.stringify(body):undefined});
 let d={};try{d=await r.json()}catch{}
 if(!r.ok)throw new Error(typeof d.detail==="string"?d.detail:`Request failed (${r.status})`);
 return d;
}
export default function ProjectGovernancePanel({project,onSaved,notify,open:controlledOpen,onToggle}){
 const [localOpen,setLocalOpen]=useState(false);
 const open=typeof controlledOpen === "boolean" ? controlledOpen : localOpen;
 const toggleOpen=()=>{
  const next=!open;
  if(typeof controlledOpen === "boolean") onToggle?.(next);
  else setLocalOpen(next);
 };
 const [data,setData]=useState(null),[templates,setTemplates]=useState([]),
 [projects,setProjects]=useState([]),[templateName,setTemplateName]=useState("Institutional Master"),
 [templateId,setTemplateId]=useState(""),[rolloutProjects,setRolloutProjects]=useState([]),[revision,setRevision]=useState(""),[child,setChild]=useState(""),
 [nestAt,setNestAt]=useState("0"),[adjustStart,setAdjustStart]=useState("0"),[adjustDuration,setAdjustDuration]=useState("10"),
 [brightness,setBrightness]=useState("0"),[contrast,setContrast]=useState("1"),[saturation,setSaturation]=useState("1"),
 [error,setError]=useState(""),[busy,setBusy]=useState(false),[digest,setDigest]=useState(null);
 async function refresh(){
  const [w,t,p]=await Promise.all([call(`/workspace/${project.id}`),call("/workspace/templates"),call("/projects")]);
  setData(w);setTemplates(t.templates||[]);setProjects((p||[]).filter(x=>x.id!==project.id));setTemplateId(t.templates?.[0]?.id||"");
 }
 useEffect(()=>{if(open)refresh().catch(e=>setError(e.message));},[open,project.id]);
 async function run(fn,success){
  setBusy(true);setError("");
  try{await onSaved?.();const result=await fn();notify?.(success||"Perubahan tersimpan di SQLite.","ok");await refresh();return result;}
  catch(e){setError(e.message);notify?.(e.message,"err");return false;}
  finally{setBusy(false);}
  return true;
 }
 const selectedTemplate=templates.find(x=>x.id===templateId);
 return <section className="dvc-governance">
  <button type="button" className="dvc-governance-toggle" aria-expanded={open} onClick={toggleOpen}>
   <span><b>Editorial Control & Template Governance</b><small>Template versioning · Nested sequence · Approval · Revision · Adjustment · Cluster</small></span>
   <span>{open?"Tutup":"Buka panel"}⌄</span>
  </button>
  {open&&<div className="dvc-governance-body">
   <div className="dvc-governance-grid">
    <section className="dvc-governance-card">
     <h4>Template global berversi</h4>
     <label>Nama template<input value={templateName} maxLength={100} onChange={e=>setTemplateName(e.target.value)}/></label>
     <button disabled={busy||!templateName.trim()} onClick={()=>run(()=>call("/workspace/templates","POST",{name:templateName,source_project_id:project.id}),"Versi template disimpan.")}>Simpan versi dari proyek ini</button>
     <label>Versi tersedia<select value={templateId} onChange={e=>setTemplateId(e.target.value)}><option value="">Pilih template</option>{templates.map(t=><option key={t.id} value={t.id}>{t.name} · v{t.version}</option>)}</select></label>
     {selectedTemplate&&<small>SHA-256 {selectedTemplate.sha256?.slice(0,16)}… · v{selectedTemplate.version}</small>}
     <label>Rollout global ke proyek lain<select multiple size="3" value={rolloutProjects} onChange={e=>setRolloutProjects(Array.from(e.target.selectedOptions).map(o=>o.value))}>{projects.map(p=><option key={p.id} value={p.id}>{p.name}</option>)}</select></label>
     <button disabled={busy||!templateId} onClick={()=>run(()=>call(`/workspace/templates/${templateId}/rollout`,"POST",{project_ids:[project.id,...rolloutProjects]}),"Template diterapkan ke proyek terpilih.").then(()=>window.location.reload())}>Terapkan versi ke {1+rolloutProjects.length} proyek</button>
    </section>
    <section className="dvc-governance-card">
     <h4>Nested Sequence (editable flatten)</h4>
     <label>Proyek sumber<select value={child} onChange={e=>setChild(e.target.value)}><option value="">Pilih proyek</option>{projects.map(p=><option key={p.id} value={p.id}>{p.name}</option>)}</select></label>
     <label>Mulai pada detik<input type="number" min="0" step="0.001" value={nestAt} onChange={e=>setNestAt(e.target.value)}/></label>
     <button disabled={busy||!child} onClick={()=>run(()=>call(`/projects/${project.id}/nest`,"POST",{child_project_id:child,start_seconds:Number(nestAt)}),"Sequence dimasukkan ke timeline sebagai klip editable.").then(ok=>{if(ok)window.location.reload()})}>Masukkan sequence</button>
     <small>Subsequence diratakan ke track baru agar dapat dirender oleh compiler saat ini; relasi sumber dicatat di SQLite.</small>
     <ul>{(data?.nested_sequences||[]).map(n=><li key={n.id}>Child {n.child_project_id} · {n.inserted_clip_ids.length} klip<button disabled={busy} onClick={()=>run(()=>call(`/projects/${project.id}/nest/${n.id}`,"DELETE"),"Nested sequence dilepas.") .then(ok=>{if(ok)window.location.reload()})}>Lepas</button></li>)}</ul>
    </section>
    <section className="dvc-governance-card">
     <h4>Adjustment Layer</h4>
     <div className="dvc-governance-fields">
      <label>Mulai (s)<input type="number" min="0" step=".001" value={adjustStart} onChange={e=>setAdjustStart(e.target.value)}/></label>
      <label>Durasi (s)<input type="number" min=".1" step=".1" value={adjustDuration} onChange={e=>setAdjustDuration(e.target.value)}/></label>
      <label>Brightness<input type="number" min="-1" max="1" step=".05" value={brightness} onChange={e=>setBrightness(e.target.value)}/></label>
      <label>Contrast<input type="number" min="0" max="3" step=".05" value={contrast} onChange={e=>setContrast(e.target.value)}/></label>
      <label>Saturation<input type="number" min="0" max="3" step=".05" value={saturation} onChange={e=>setSaturation(e.target.value)}/></label>
     </div>
     <button disabled={busy} onClick={()=>run(()=>call(`/projects/${project.id}/adjustment-layers`,"POST",{name:"Adjustment Layer",start_seconds:Number(adjustStart),duration:Number(adjustDuration),brightness:Number(brightness),contrast:Number(contrast),saturation:Number(saturation),blur:0}),"Adjustment layer ditambahkan ke timeline.").then(ok=>{if(ok)window.location.reload()})}>Tambahkan adjustment</button>
     <ul>{(data?.adjustment_layers||[]).map(a=><li key={a.id}>{a.name} · {a.start_seconds}s / {a.duration}s<button disabled={busy} onClick={()=>run(()=>call(`/projects/${project.id}/adjustment-layers/${a.id}`,"DELETE"),"Adjustment layer dihapus.").then(ok=>{if(ok)window.location.reload()})}>Hapus</button></li>)}</ul>
    </section>
    <section className="dvc-governance-card">
     <h4>Revision Request Manager</h4>
     <textarea value={revision} rows="3" maxLength={5000} placeholder="Catat arahan/perubahan dari pimpinan…" onChange={e=>setRevision(e.target.value)}/>
     <button disabled={busy||!revision.trim()} onClick={()=>run(async()=>{const r=await call(`/workspace/${project.id}/revision-requests`,"POST",{request:revision,requested_by:"operator"});setRevision("");return r;},"Instruksi revisi dicatat.")}>Simpan instruksi revisi</button>
     <ul>{(data?.revision_requests||[]).slice(0,5).map(r=><li key={r.id}><b>{r.status}</b> · {r.request}<button disabled={busy||r.status==="resolved"} onClick={()=>run(()=>call(`/workspace/revision-requests/${r.id}`,"PATCH",{status:"resolved",resolution:"Selesai diverifikasi operator"}),"Revisi ditandai selesai.")}>Tandai selesai</button></li>)}</ul>
    </section>
    <section className="dvc-governance-card">
     <h4>Protected Master & Alternate Edit</h4>
     <p>{data?.master?.protected?(data.master.integrity_ok?"Master terlindungi dan checksum sesuai.":"Peringatan: checksum proyek berbeda dari approval."):"Master belum dikunci."}</p>
     <button disabled={busy||data?.master?.protected} onClick={()=>run(()=>call(`/workspace/${project.id}/protect`,"POST",{approved_by:"operator",note:"Approved dari Video Compiler"}),"Master dilindungi.")}>Protect / Approve Master</button>
     <button disabled={busy||!data?.master?.protected} onClick={()=>{const reason=window.prompt("Alasan membuka proteksi master?");if(reason)void run(()=>call(`/workspace/${project.id}/unprotect`,"POST",{reason}),"Proteksi master dicabut.");}}>Cabut proteksi</button>
     <button disabled={busy} onClick={()=>run(()=>call(`/workspace/${project.id}/alternates`,"POST",{name:project.name+" · Alternate"}),"Alternate edit dibuat.")}>Buat Alternate Edit</button>
     <small>{(data?.alternates||[]).length} alternate tercatat</small>
    </section>
    <section className="dvc-governance-card">
     <h4>Cluster & Multi-PC Digest</h4>
     <button disabled={busy} onClick={async()=>{setBusy(true);try{setDigest(await call("/cluster/digest"));}catch(e){setError(e.message)}finally{setBusy(false)}}}>Periksa status cluster</button>
     {digest&&<pre>{JSON.stringify({sqlite:digest.sqlite,continuity:digest.continuity?.members?.length||0,jobs:digest.jobs?.jobs?.length??digest.jobs?.length??0,transfers:digest.transfers?.length??0,error:digest.diagnostic_error||null},null,2)}</pre>}
    </section>
   </div>
   {error&&<p className="dvc-governance-error" role="alert">{error}</p>}
  </div>}
 </section>;
}
