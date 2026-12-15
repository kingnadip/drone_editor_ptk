import { useState } from 'react';
import { valueAt, setKey, keyLimits } from '../lib/sceneGraph.js';
export default function KeyframePanel({clip:c,kind,time,fps,set,notify}){
 const [prop,P]=useState('opacity'),[ease,E]=useState('linear'),[draft,D]=useState(null);
 const names=kind==='text'?['opacity','offset_x','offset_y']:['opacity','x','y'];
 const base=c[prop]??(prop==='opacity'?1:prop.startsWith('offset')?0:.5);
 const t=Math.max(0,Math.min(c.duration,Math.round((time-c.start)*fps)/fps));
 const keys=c.keyframes?.[prop]||[],current=valueAt(keys,t,base);
 const add=()=>{try{set({keyframes:setKey(c,prop,t,draft===null?current:draft.trim()===''?NaN:Number(draft),ease)});D(null);}catch(e){notify(e.message);}};
 const remove=at=>set({keyframes:{...c.keyframes,[prop]:keys.filter(k=>k.time!==at)}});
 const effects=c.effects||[];
 return <div className="sec scene-keyframes"><div className="sec-title">Motion & keyframe</div><div className="sec-body">
  <p className="muted xs">Waktu lokal klip: {t.toFixed(3)} dtk. Kurva menahan nilai awal/akhir; posisi dan opacity beranimasi saat export. Drag posisi dan split dibatasi pada klip ber-keyframe.</p>
  <label className="field">Properti<select value={prop} onChange={e=>{P(e.target.value);D(null);}}>{names.map(n=><option key={n}>{n}</option>)}</select></label>
  <div className="grid2"><label className="field">Nilai<input type="number" step="0.01" min={keyLimits[prop][0]} max={keyLimits[prop][1]} value={draft===null?Number(current.toFixed(4)):draft} onChange={e=>D(e.target.value)}/></label><label className="field">Interpolasi<select value={ease} onChange={e=>E(e.target.value)}><option value="linear">Linear</option><option value="smooth">Ease in/out</option><option value="hold">Hold</option></select></label></div>
  <button type="button" className="btn sm" onClick={add}>Tambah / ubah keyframe pada playhead</button>
  <div className="scene-key-list">{keys.map(k=><div className="kv-line" key={k.time}><span>◆ {k.time.toFixed(3)}s · {k.value} · {k.ease}</span><button type="button" className="btn xs" onClick={()=>remove(k.time)}>Hapus</button></div>)}</div>
  {keys.length>0&&<button type="button" className="btn xs" onClick={()=>set({keyframes:{...c.keyframes,[prop]:[]}})}>Hapus seluruh keyframe properti</button>}
  {kind!=='text'&&<><h4>Efek visual</h4>{[['mirror_x','Mirror horizontal'],['mirror_y','Mirror vertikal'],['grayscale','Monokrom']].map(([id,label])=><label className="check" key={id}><input type="checkbox" checked={effects.includes(id)} onChange={e=>set({effects:e.target.checked?[...effects,id]:effects.filter(x=>x!==id)})}/>{label}</label>)}</>}
 </div></div>;
}
