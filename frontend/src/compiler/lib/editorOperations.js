import {clipEnd,isTrackLocked,mediaMaxDuration,round3,uid} from './model.js';
const fail=error=>({error});
const monitoring=p=>!!(p.settings?.daily_snapshot||p.settings?.comparison);
const animated=c=>Object.keys(c.keyframes||{}).length>0||!!(c.video_fade_in||c.video_fade_out||c.fade_in||c.fade_out||c.transition&&c.transition!=='none');
const snap=(p,t)=>Math.round(t*(Number(p.settings?.fps)||30))/(Number(p.settings?.fps)||30);
export function rolling(p,id,boundary,mm){
 const c=p.clips.find(x=>x.id===id);if(!c||monitoring(p)||isTrackLocked(p,c.track))return fail('Rolling hanya untuk track umum yang tidak terkunci.');
 const next=p.clips.filter(x=>x.track===c.track&&x.id!==id&&Math.abs(x.start-clipEnd(c))<.002).sort((a,b)=>a.start-b.start);
 if(next.length!==1||[c,next[0]].some(animated))return fail('Butuh dua klip berdampingan tanpa fade atau keyframe.');
 const b=next[0],t=snap(p,boundary),delta=t-b.start,nd=c.duration+delta,bd=b.duration-delta,bi=(b.in||0)+delta;
 if(!Number.isFinite(t)||nd<.1||bd<.1||bi<0||nd+(c.in||0)>mediaMaxDuration(mm[c.media_id])+1e-5||bi+bd>mediaMaxDuration(mm[b.media_id])+1e-5)return fail('Batas trim melebihi media sumber.');
 if(p.clips.some(x=>x.track===c.track&&x.id!==c.id&&x.id!==b.id&&x.start<clipEnd(b)&&clipEnd(x)>c.start))return fail('Track overlap; rolling dibatalkan.');
 const cs=c.link_group?p.clips.find(x=>x.link_group===c.link_group&&x.id!==c.id):null;
 const bs=b.link_group?p.clips.find(x=>x.link_group===b.link_group&&x.id!==b.id):null;
 if(Boolean(c.link_group)!==Boolean(cs)||Boolean(b.link_group)!==Boolean(bs))return fail('Pasangan audio/video tidak lengkap; rolling dibatalkan untuk mencegah desinkronisasi.');
 if([cs,bs].filter(Boolean).some(x=>isTrackLocked(p,x.track)))return fail('Track audio/video tertaut terkunci.');
 return {project:{...p,clips:p.clips.map(x=>x.id===id?{...x,duration:nd}:x.id===b.id?{...x,start:t,duration:bd,in:bi}:cs&&x.id===cs.id?{...x,duration:nd}:bs&&x.id===bs.id?{...x,start:t,duration:bd,in:bi}:x)}};
}
export function rippleAll(p,id){
 const c=p.clips.find(x=>x.id===id);if(!c||monitoring(p))return fail('Ripple lintas track hanya untuk proyek umum.');
 const group=c.link_group;const removed=new Set([id,...(group?p.clips.filter(x=>x.link_group===group).map(x=>x.id):[])]);
 const a=Math.min(...p.clips.filter(x=>removed.has(x.id)).map(x=>x.start));
 const b=Math.max(...p.clips.filter(x=>removed.has(x.id)).map(clipEnd));const d=b-a;
 const affected=p.clips.filter(x=>!removed.has(x.id)&&x.start>=b-.001);
 if([...p.clips].filter(x=>removed.has(x.id)||affected.some(y=>y.id===x.id)).some(x=>isTrackLocked(p,x.track)))return fail('Ada track terkunci dalam perubahan.');
 if(p.clips.some(x=>!removed.has(x.id)&&x.start<b-.001&&clipEnd(x)>a+.001))return fail('Klip lintas batas harus dipotong/dihapus secara eksplisit; tidak ada perubahan.');
 const markers=(p.settings?.markers||[]).filter(m=>m.time<a||m.time>=b).map(m=>({...m,time:m.time>=b?Math.max(0,m.time-d):m.time}));
 return {project:{...p,settings:{...p.settings,markers,length:p.settings?.length?Math.max(0,p.settings.length-d):null},clips:p.clips.filter(x=>!removed.has(x.id)).map(x=>x.start>=b-.001?{...x,start:Math.max(0,x.start-d)}:x)}};
}

export function createLinkedAudio(p,id,mm){
 const c=p.clips.find(x=>x.id===id),m=c&&mm[c.media_id];
 if(!c||!m||m.kind!=='video'||!m.has_audio)return fail('Pilih klip video yang memiliki audio sumber.');
 if(monitoring(p))return fail('Snapshot monitoring dikunci; audio tidak dipisah pada proyek sumber resmi.');
 if(isTrackLocked(p,c.track))return fail('Track video terkunci.');
 const audio=p.tracks.find(t=>t.kind==='audio'&&t.id==='A1')||p.tracks.find(t=>t.kind==='audio');
 if(!audio||isTrackLocked(p,audio.id))return fail('Track audio tidak tersedia atau terkunci.');
 const group=c.link_group||uid('link');
 if(p.clips.some(x=>x.link_group===group&&x.track===audio.id))return fail('Klip audio tertaut sudah tersedia.');
 const audioClip={...c,id:uid('c'),track:audio.id,link_group:group,link_role:'audio',source_audio_muted:false,
   volume:c.volume??1,fade_in:c.fade_in??0,fade_out:c.fade_out??0,vol_start:c.vol_start??0,vol_end:c.vol_end??0};
 const videoClip={...c,link_group:group,link_role:'video',source_audio_muted:true};
 return {project:{...p,clips:p.clips.flatMap(x=>x.id===id?[videoClip,audioClip]:[x])},audio_clip_id:audioClip.id};
}

export function unlinkGroup(p,id){
 const c=p.clips.find(x=>x.id===id);if(!c?.link_group)return fail('Klip ini belum memiliki tautan audio/video.');
 if(p.clips.some(x=>x.link_group===c.link_group&&isTrackLocked(p,x.track)))return fail('Salah satu track tertaut terkunci.');
 return {project:{...p,clips:p.clips.filter(x=>!(x.link_group===c.link_group&&x.link_role==='audio')).map(x=>x.link_group===c.link_group?(({link_group,link_role,...rest})=>({...rest,source_audio_muted:false}))(x):x)}};
}
export const styleOf=c=>JSON.parse(JSON.stringify(Object.fromEntries(['scale','x','y','opacity','effects','video_fade_in','video_fade_out'].filter(k=>c[k]!==undefined).map(k=>[k,c[k]]))));
export function pasteStyle(p,id,style){const c=p.clips.find(x=>x.id===id);if(!c||!style||monitoring(p)||isTrackLocked(p,c.track)||Object.keys(c.keyframes||{}).length)return fail('Pilih klip umum tanpa keyframe pada track tidak terkunci.');return {project:{...p,clips:p.clips.map(x=>x.id===id?{...x,...style,video_fade_in:Math.min(x.duration,style.video_fade_in||0),video_fade_out:Math.min(x.duration,style.video_fade_out||0)}:x)}};}
export function marker(p,t,label){if(!label.trim()||!Number.isFinite(t)||t<0)return p;return {...p,settings:{...p.settings,markers:[...(p.settings?.markers||[]),{id:uid('m'),time:snap(p,t),label:label.trim().slice(0,100)}].sort((a,b)=>a.time-b.time).slice(0,200)}};}
