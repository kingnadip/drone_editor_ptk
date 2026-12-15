import {useEffect,useMemo,useState} from 'react';
import BriefingStudio from '../../shared/BriefingStudio.jsx';

function jakartaDate(){
 try { return new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Jakarta',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date()); }
 catch { return new Date().toISOString().slice(0,10); }
}

function projectContext(project){
 const settings=project?.settings||{},snapshot=settings.daily_snapshot||{},snapSettings=snapshot.settings||{};
 const first=(snapshot.slots||[]).filter(x=>x?.time).sort((a,b)=>String(a.time).localeCompare(String(b.time)))[0];
 const clip=(project?.clips||[]).filter(c=>c.media_id&&String(c.track||'').startsWith('V')).sort((a,b)=>(a.start||0)-(b.start||0))[0];
 const media=(project?.media||[]).find(m=>m.id===clip?.media_id)||(project?.media||[]).find(m=>m.kind==='video');
 const meta=media?.metadata||{};
 const date=settings.event_date||snapshot.event_date||meta.event_date||(first?.time?String(first.time).slice(0,10):'');
 return {node:settings.location||snapshot.node||meta.location||'',date:date||jakartaDate(),reference:settings.reference_date||snapSettings.institutional?.reference_date||''};
}

async function json(url,options){const response=await fetch(url,options);let data={};try{data=await response.json()}catch{}if(!response.ok)throw new Error(typeof data.detail==='string'?data.detail:`Permintaan gagal (${response.status})`);return data;}

export default function ProductionStudio({project=null,embedded=false}){
 const context=useMemo(()=>projectContext(project),[project]);
 const [nodes,setNodes]=useState([]),[presets,setPresets]=useState([]),[preset,setPreset]=useState('institutional_nataru_2025'),[template,setTemplate]=useState(null),[reference,setReference]=useState(context.reference),[error,setError]=useState(''),[day,setDay]=useState(context.date),[selectedNode,setSelectedNode]=useState(context.node),[open,setOpen]=useState(embedded);
 useEffect(()=>{if(!embedded)return;setOpen(true)},[embedded]);
 useEffect(()=>{if(!project)return;setDay(context.date);setSelectedNode(context.node);if(context.reference)setReference(context.reference)},[context.date,context.node,context.reference,project]);
 useEffect(()=>{if(!open||!day)return;let live=true;setError('');const [year,month,date]=day.split('-').map(Number);Promise.all([
  json('/api/v2/monitoring/daily?'+new URLSearchParams({year:String(year),month:String(month),day:String(date)})),
  json('/api/v2/monitoring/daily/templates')
 ]).then(([d,p])=>{if(!live)return;const available=d.nodes||[];setNodes(available);setPresets(p.names||[]);setSelectedNode(old=>available.includes(old)?old:(available.includes(context.node)?context.node:(available[0]||'')));}).catch(e=>live&&setError(e.message));return()=>{live=false}},[open,day,context.node]);
 useEffect(()=>{if(!open)return;let live=true;setTemplate(null);setError('');json('/api/v2/monitoring/daily/template?'+new URLSearchParams({name:preset})).then(d=>{if(!live)return;setTemplate(d.template||null);setReference(old=>old||d.template?.institutional?.reference_date||context.reference||'');}).catch(e=>live&&setError(e.message));return()=>{live=false}},[open,preset,context.reference]);
 return <details className="dvc-production-entry" open={open} onToggle={e=>setOpen(e.currentTarget.open)}><summary>Studio produksi otomatis · Split, Quad, PiP, Highlights, Briefing</summary>{open&&<><div className="dvc-studio-config"><label>Preset kegiatan<select value={preset} onChange={e=>setPreset(e.target.value)}>{[...new Set([preset,...presets])].map(n=><option key={n}>{n}</option>)}</select></label><label>Simpul awal<select value={selectedNode} onChange={e=>setSelectedNode(e.target.value)} disabled={!nodes.length}>{nodes.map(n=><option key={n}>{n}</option>)}</select></label><label>Tanggal awal pilihan video<input type="date" min="2000-01-01" max="2050-12-31" value={day} onChange={e=>setDay(e.target.value)}/></label><label>Tanggal acuan H<input type="date" min="2000-01-01" max="2050-12-31" value={reference} onChange={e=>setReference(e.target.value)}/></label></div><p className="muted xs">Tanggal dan simpul awal diprefill dari metadata proyek yang sedang dibuka. Pilihan video berikutnya mengambil metadata sumber harian yang terdaftar.</p>{nodes.length&&template&&reference&&day&&selectedNode?<BriefingStudio key={preset+'|'+selectedNode+'|'+day} target={{name:selectedNode,date:day}} nodes={nodes} payload={async()=>({...template,style:'institutional',institutional:{...template.institutional,reference_date:reference}})}/>:<p>{error||(!reference?'Isi tanggal acuan H pada preset kegiatan.':'Memuat preset dan master simpul, atau pilih tanggal yang memiliki video terdaftar.')}</p>}{error&&<p role="alert">{error}</p>}</>}</details>;
}
