// Scene graph v2: clip-local keyframes, endpoint hold, destination interpolation.
export const keyLimits={x:[-.5,1.5],y:[-.5,1.5],offset_x:[-1.5,1.5],offset_y:[-1.5,1.5],opacity:[0,1]};
export function valueAt(keys,t,base){
  if(!keys?.length)return base;
  if(t<=keys[0].time)return keys[0].value;
  for(let i=1;i<keys.length;i++){
    const a=keys[i-1],b=keys[i];
    if(t<b.time){let u=(t-a.time)/(b.time-a.time);if(b.ease==='smooth')u=u*u*(3-2*u);if(b.ease==='hold')u=0;return a.value+(b.value-a.value)*u;}
  }
  return keys.at(-1).value;
}
export function evaluatedClip(c,t){const out={...c};for(const [name,keys] of Object.entries(c.keyframes||{}))out[name]=valueAt(keys,t,c[name]);return out;}
export function setKey(c,name,time,value,ease='linear'){
  const keys=(c.keyframes?.[name]||[]).filter(k=>Math.abs(k.time-time)>1e-6);
  if(keys.length>=16)throw new Error('Maksimum 16 keyframe per properti.');
  if(!keyLimits[name]||!Number.isFinite(value)||value<keyLimits[name][0]||value>keyLimits[name][1]||!Number.isFinite(time)||time<0||time>86400)throw new Error('Keyframe di luar batas.');
  return {...c.keyframes,[name]:[...keys,{time,value,ease}].sort((a,b)=>a.time-b.time)};
}
// Split and left-trim of animated clips are blocked until curve slicing is implemented.
export function animated(c){return Object.values(c.keyframes||{}).some(k=>k.length);}
