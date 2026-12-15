// Standalone Sources Dashboard. No npm/runtime dependency; served directly by FastAPI.
(function initLocalTheme(){
  try { const t = localStorage.getItem("dvp-theme"); document.documentElement.dataset.theme = t === "dark" ? "dark" : "light"; }
  catch { document.documentElement.dataset.theme = "light"; }
})();
function toggleTheme(){
  const root=document.documentElement;
  const next=root.dataset.theme==="dark"?"light":"dark";
  root.dataset.theme=next; root.style.colorScheme=next;
  try{localStorage.setItem("dvp-theme",next)}catch{}
  window.dispatchEvent(new Event("dvp-theme"));
}

const UI_PALETTES=[["default","Teal"],["ocean","Ocean"],["jade","Jade"],["amethyst","Amethyst"],["amber","Amber"],["rose","Rose"],["indigo","Indigo"],["slate","Slate"],["arctic","Arctic"],["coral","Coral"],["forest","Forest"],["plum","Plum"]];
function sourcePalette(value){if(!UI_PALETTES.some(([k])=>k===value))value='default';document.documentElement.dataset.dvpPalette=value;const el=document.getElementById('src-palette');if(el)el.value=value;}
try{sourcePalette(localStorage.getItem('dvp-palette'));}catch{sourcePalette('default');}
window.addEventListener('storage',e=>{if(e.key==='dvp-palette')sourcePalette(e.newValue);});
const UI_APPEARANCE={density:[['compact','Rapat'],['standard','Standar'],['comfortable','Lapang']],motion:[['productive','Ringan'],['expressive','Ekspresif'],['off','Nonaktif']]};
function sourceAppearance(key,value){const options=UI_APPEARANCE[key];if(!options.some(([k])=>k===value))value=key==='density'?'standard':'productive';document.documentElement.dataset[key==='density'?'dvpDensity':'dvpMotionPreference']=value;const el=document.getElementById('src-'+key);if(el)el.value=value;window.dispatchEvent(new Event('dvp-appearance'));}
for(const key of Object.keys(UI_APPEARANCE)){try{sourceAppearance(key,localStorage.getItem('dvp-'+key));}catch{sourceAppearance(key);}}
window.addEventListener('storage',e=>{for(const key of Object.keys(UI_APPEARANCE))if(e.key==='dvp-'+key)sourceAppearance(key,e.newValue);});
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const youtubePolicyAccepted = () => { try { return localStorage.getItem("dvp-youtube-policy-accepted") === "true"; } catch { return false; } };
const YT_PREF_KEY = "dvp-youtube-download-preferences-v2";
const YT_LEGACY_PREF_KEY = "dvp-youtube-download-preferences-v1";
function readYoutubePreferences(){
  const defaults={auto_download_youtube:true,rights_confirmed:true,auto_process:true,metadata_screening_enabled:true,monitor_enabled:true,
    poll_interval_minutes:10,max_downloads_per_run:25,max_downloads_per_hour:0,target_downloads_per_hour:25,download_delay_seconds:8,download_quality:1080,auto_download_mirror:false,
    max_channel_playlists:1000,
    location_label:"",media_max_mb:20480,media_url_template:"",trusted_media_hosts:""};
  try{
    const current=localStorage.getItem(YT_PREF_KEY);
    if(current){
      const saved=JSON.parse(current)||{};
      return {...defaults,...saved,
        download_quality:saved.download_quality===undefined||saved.download_quality===null?1080:Number(saved.download_quality),
        download_quality_policy_rev13561:true,
        target_downloads_per_hour:Math.max(25,Number(saved.target_downloads_per_hour||25)),
        metadata_screening_enabled:saved.metadata_screening_enabled ?? true};
    }
    const legacy=JSON.parse(localStorage.getItem(YT_LEGACY_PREF_KEY)||"null");
    if(legacy && typeof legacy==="object"){
      // Rev. 20 follows the user's explicit workflow: YouTube sources are owned/authorized.
      // Migrate old UI preferences once with automatic download and rights consent enabled;
      // any subsequent opt-out is saved in v2 and is never overwritten.
      const migrated={...defaults,...legacy,
        metadata_screening_enabled:legacy.metadata_screening_enabled ?? true,
        auto_download_youtube:true,rights_confirmed:true};
      localStorage.setItem(YT_PREF_KEY,JSON.stringify(migrated));
      return migrated;
    }
    return defaults;
  }catch{return defaults;}
}
function persistYoutubePreferences(){
  const p={auto_download_youtube:$("yt-rights-confirmed").checked,rights_confirmed:$("yt-rights-confirmed").checked,
    auto_process:$("yt-auto-process").checked,metadata_screening_enabled:$("yt-metadata-screening").checked,
    monitor_enabled:$("yt-monitor-enabled").checked,poll_interval_minutes:Number($("yt-poll-interval").value||10),
    max_downloads_per_run:Number($("yt-max-downloads").value||25),max_downloads_per_hour:0,target_downloads_per_hour:Number($("yt-target-hourly-downloads").value||25),download_delay_seconds:Number($("yt-download-delay").value||8),
    download_quality:Number($("yt-download-quality").value??1080),download_quality_policy_rev13561:true,auto_download_mirror:$("yt-auto-download-mirror").checked,
    max_channel_playlists:Number($("yt-max-playlists").value||1000),
    location_label:$("yt-location-label").value,media_max_mb:Number($("yt-media-max").value||20480),
    media_url_template:$("yt-media-template").value,trusted_media_hosts:$("yt-media-hosts").value};
  try{localStorage.setItem(YT_PREF_KEY,JSON.stringify(p));}catch{}
  fetch('/api/v2/preferences/sources',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({youtube:p})}).catch(()=>{});
}
async function hydratePersistentSourcePreferences(){
  try{
    const result=await api('/api/v2/preferences/sources');
    const saved=result?.payload?.youtube;
    if(saved&&typeof saved==='object'){
      try{localStorage.setItem(YT_PREF_KEY,JSON.stringify(saved));}catch{}
      hydrateYoutubePreferences();
    void hydratePersistentSourcePreferences();
    }
  }catch{}
}
function hydrateYoutubePreferences(){
  const p=readYoutubePreferences();
  const set=(id,value)=>{const el=$(id);if(el&&value!==undefined&&value!==null)el.value=String(value);};
  const check=(id,value)=>{const el=$(id);if(el)el.checked=!!value;};
  check("yt-rights-confirmed",p.rights_confirmed);check("yt-auto-download",p.rights_confirmed);
  check("yt-auto-process",p.auto_process);check("yt-metadata-screening",p.metadata_screening_enabled);
  check("yt-monitor-enabled",p.monitor_enabled);check("yt-auto-download-mirror",p.auto_download_mirror);
  set("yt-poll-interval",Math.max(10,p.poll_interval_minutes||10));set("yt-max-downloads",Math.min(100,Math.max(1,p.max_downloads_per_run||25)));set("yt-target-hourly-downloads",Math.min(100,Math.max(25,p.target_downloads_per_hour||25)));
  set("yt-download-delay",Math.max(5,p.download_delay_seconds||8));set("yt-download-quality",p.download_quality??1080);
  set("yt-max-playlists",Math.min(5000,Math.max(1,p.max_channel_playlists||1000)));
  set("yt-location-label",p.location_label);set("yt-media-max",p.media_max_mb||20480);
  set("yt-media-template",p.media_url_template);set("yt-media-hosts",p.trusted_media_hosts);
  check("yt-import-rights",p.rights_confirmed);check("yt-import-download",p.rights_confirmed);
}

/** Confirmation modal uses the same DOM shell and visual tokens as the Trimmer. */
function srcConfirm(message, { title = "Konfirmasi tindakan", confirmText = "Lanjutkan", danger = false } = {}) {
  // A single global confirmation layer prevents duplicate dialogs from repeated
  // clicks or duplicated legacy event bindings.
  if (document.querySelector("[data-dvp-dialog-backdrop]")) return Promise.resolve(false);
  return new Promise((resolve) => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const backdrop = document.createElement("div");
    backdrop.className = "modal-backdrop";
    backdrop.dataset.dvpDialogBackdrop = "";
    Object.assign(backdrop.style,{position:"fixed",inset:"0",zIndex:"2147483000",display:"flex",alignItems:"center",justifyContent:"center",padding:"clamp(10px,2vw,22px)",background:"rgba(10,20,32,.58)",backdropFilter:"blur(6px)"});
    const dialog = document.createElement("section");
    dialog.className = "modal";
    Object.assign(dialog.style,{width:"min(540px,calc(100vw - 24px))",maxHeight:"min(88dvh,760px)",display:"flex",flexDirection:"column",overflow:"hidden",margin:"0",padding:"0",color:"var(--dvp-text,#17232d)",background:"var(--dvp-surface,#fff)",border:"1px solid var(--dvp-border,#d8e0e8)",borderRadius:"16px",boxShadow:"0 26px 76px rgba(0,0,0,.28)"});
    dialog.setAttribute("role", danger ? "alertdialog" : "dialog");
    dialog.setAttribute("aria-modal", "true");
    dialog.tabIndex = -1;
    const titleId = `src-dialog-title-${Math.random().toString(36).slice(2)}`;
    const messageId = `${titleId}-message`;
    dialog.setAttribute("aria-labelledby", titleId);
    dialog.setAttribute("aria-describedby", messageId);
    const head = document.createElement("header"); head.className = "modal-head";
    const heading = document.createElement("h3"); heading.id = titleId; heading.textContent = title;
    const close = document.createElement("button"); close.type = "button"; close.className = "btn-icon"; close.textContent = "×"; close.setAttribute("aria-label", "Tutup dialog");
    head.append(heading, close);
    const body = document.createElement("div"); body.className = "modal-body"; Object.assign(body.style,{overflowY:"auto",minHeight:"0",padding:"17px 20px",lineHeight:"1.65"});
    const text = document.createElement("p"); text.id = messageId; text.textContent = message; body.append(text);
    const foot = document.createElement("footer"); foot.className = "modal-foot";
    const cancel = document.createElement("button"); cancel.type = "button"; cancel.className = "modal-action secondary"; cancel.textContent = "Batal";
    const accept = document.createElement("button"); accept.type = "button"; accept.className = `modal-action ${danger ? "danger" : "primary"}`; accept.textContent = confirmText;
    Object.assign(head.style,{display:"flex",alignItems:"center",justifyContent:"space-between",gap:"12px",padding:"16px 20px 12px",borderBottom:"1px solid var(--dvp-border,#d8e0e8)"});
    Object.assign(foot.style,{display:"flex",justifyContent:"flex-end",gap:"8px",padding:"12px 20px 16px",borderTop:"1px solid var(--dvp-border,#d8e0e8)"});
    for(const button of [close,cancel,accept])Object.assign(button.style,{minHeight:"36px",padding:"7px 14px",borderRadius:"9px",cursor:"pointer"});
    Object.assign(accept.style,{background:danger?"#b91c1c":"#0f766e",color:"white",border:"1px solid transparent"});
    Object.assign(cancel.style,{background:"var(--dvp-surface-muted,#f1f5f9)",color:"var(--dvp-text,#17232d)",border:"1px solid var(--dvp-border,#d8e0e8)"});
    foot.append(cancel, accept); dialog.append(head, body, foot); backdrop.append(dialog); document.body.append(backdrop);
    let settled = false;
    const finish = (value) => {
      if (settled) return; settled = true;
      document.removeEventListener("keydown", onKeyDown, true);
      backdrop.remove();
      if (previous?.isConnected) previous.focus({ preventScroll: true });
      resolve(value);
    };
    const onKeyDown = (event) => {
      if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); finish(false); return; }
      if (event.key !== "Tab") return;
      const focusable = [close, cancel, accept].filter((node) => !node.disabled && node.getClientRects().length);
      if (event.shiftKey && document.activeElement === focusable[0]) { event.preventDefault(); focusable.at(-1).focus(); }
      else if (!event.shiftKey && document.activeElement === focusable.at(-1)) { event.preventDefault(); focusable[0].focus(); }
    };
    close.addEventListener("click", () => finish(false));
    cancel.addEventListener("click", () => finish(false));
    accept.addEventListener("click", () => finish(true));
    backdrop.addEventListener("pointerdown", (event) => { if (event.target === backdrop) finish(false); });
    document.addEventListener("keydown", onKeyDown, true);
    accept.focus({ preventScroll: true });
  });
}

const api = async (url, options={}) => {
  if (url.startsWith("/api/sources/youtube") && !youtubePolicyAccepted()) {
    throw new Error("Baca dan setujui Kebijakan Data Sumber Video serta Ketentuan YouTube terlebih dahulu.");
  }
  const res = await fetch(url, {headers:{"Content-Type":"application/json", ...(options.headers||{})}, ...options});
  const data = await res.json().catch(()=>({detail:`HTTP ${res.status}`}));
  if (!res.ok) {
    const reason = data.detail || res.statusText || `HTTP ${res.status}`;
    if (res.status === 405) throw new Error(`HTTP 405 Method Not Allowed: endpoint menolak metode ${options.method || "GET"}. Periksa kecocokan frontend/backend Rev. 11. (${reason})`);
    const error=new Error(typeof reason==="string"?reason:JSON.stringify(reason));error.code=data.reason||null;throw error;
  }
  return data;
};
let state = {youtube:{channels:[],videos:[]}, institution:{}, folder:{}};
let activeTab = "youtube";

function readSourceNavGroups(){
  const defaults={workspace:true,production:true,intelligence:true,system:true};
  try{
    const saved=JSON.parse(localStorage.getItem("dvp-sidebar-groups-v1")||"null");
    if(!saved||typeof saved!=="object"||Array.isArray(saved))return defaults;
    return Object.fromEntries(Object.keys(defaults).map(key=>[key,saved[key]!==false]));
  }catch{return defaults;}
}
function persistSourceNav(key,value){
  try{localStorage.setItem(key,value)}catch{}
  window.dispatchEvent(new Event("dvp-sidebar-preferences-change"));
}
function initSourceSidebar(){
  const sidebar = document.getElementById("src-admin-sidebar");
  const shell = document.querySelector(".src-app-shell");
  const collapse = document.getElementById("src-sidebar-collapse");
  const mobileToggle = document.getElementById("src-mobile-menu");
  const scrim = document.getElementById("src-mobile-scrim");
  const setCollapsed = (collapsed, persist=true) => {
    sidebar?.classList.toggle("sidebar-collapsed", collapsed);
    collapse?.setAttribute("aria-expanded", String(!collapsed));
    collapse?.setAttribute("aria-label", collapsed ? "Perluas navigasi" : "Ciutkan navigasi");
    collapse?.setAttribute("title", collapsed ? "Perluas navigasi" : "Ciutkan navigasi");
    if (collapse) collapse.innerHTML = navSvg(collapsed ? "expand" : "collapse");
    if(persist) persistSourceNav("dvp-sidebar-collapsed",String(collapsed));
  };
  const setMobileOpen = (open) => {
    if (!shell || !sidebar || !scrim || !mobileToggle) return;
    const wasOpen = shell.classList.contains("src-mobile-open");
    if (wasOpen === open) return;
    shell.classList.toggle("src-mobile-open", open);
    shell.classList.toggle("is-mobile-nav-open", open);
    scrim.hidden = !open;
    mobileToggle.setAttribute("aria-expanded", String(open));
    mobileToggle.setAttribute("aria-label", open ? "Tutup navigasi" : "Buka navigasi");
    mobileToggle.setAttribute("title", open ? "Tutup navigasi" : "Buka navigasi");
    document.body.classList.toggle("dvp-nav-locked", open);
    if (open) window.requestAnimationFrame(() => sidebar.querySelector("a[href]")?.focus({preventScroll:true}));
    else mobileToggle.focus({preventScroll:true});
  };
  const syncGroups = (groups) => {
    sidebar?.querySelectorAll(".admin-nav-group[data-nav-group]").forEach((group)=>{
      const id=group.dataset.navGroup;
      const expanded=groups[id]!==false;
      group.classList.toggle("is-open",expanded);
      group.querySelector(".admin-nav-group-toggle")?.setAttribute("aria-expanded",String(expanded));
      group.querySelector(".admin-nav-group-body")?.setAttribute("aria-hidden",String(!expanded));
    });
  };
  const syncPreferences = () => {
    let collapsed=false;
    try{collapsed=localStorage.getItem("dvp-sidebar-collapsed")==="true"}catch{}
    setCollapsed(collapsed,false);
    syncGroups(readSourceNavGroups());
  };
  syncPreferences();
  collapse?.addEventListener("click", () => setCollapsed(!sidebar?.classList.contains("sidebar-collapsed")));
  mobileToggle?.addEventListener("click", () => setMobileOpen(true));
  scrim?.addEventListener("click", () => setMobileOpen(false));
  sidebar?.querySelectorAll("a[href]").forEach((link) => link.addEventListener("click", () => setMobileOpen(false)));
  sidebar?.querySelectorAll(".admin-nav-group-toggle").forEach((button) => {
    button.addEventListener("click", () => {
      const group = button.closest(".admin-nav-group[data-nav-group]");
      if (!group) return;
      const next={...readSourceNavGroups(),[group.dataset.navGroup]:!group.classList.contains("is-open")};
      persistSourceNav("dvp-sidebar-groups-v1",JSON.stringify(next));
      syncGroups(next);
    });
  });
  window.addEventListener("storage",(event)=>{
    if(!event.key||["dvp-sidebar-collapsed","dvp-sidebar-groups-v1"].includes(event.key))syncPreferences();
  });
  window.addEventListener("dvp-sidebar-preferences-change",syncPreferences);
  window.addEventListener("keydown", (event) => {
    if (event.key === "Escape") setMobileOpen(false);
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "b") { event.preventDefault(); setCollapsed(!sidebar?.classList.contains("sidebar-collapsed")); }
    if (event.key === "Tab" && shell?.classList.contains("src-mobile-open")) {
      const items = Array.from(sidebar?.querySelectorAll('a[href], button:not([disabled]), [tabindex]:not([tabindex="-1"])') || [])
        .filter((element) => !element.closest('[aria-hidden="true"]') && getComputedStyle(element).visibility !== "hidden");
      if (!items.length) { event.preventDefault(); return; }
      const first = items[0], last = items[items.length - 1];
      if (event.shiftKey && (document.activeElement === first || !sidebar.contains(document.activeElement))) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && (document.activeElement === last || !sidebar.contains(document.activeElement))) { event.preventDefault(); first.focus(); }
    }
  });
  window.addEventListener("resize", () => { if (window.innerWidth > 900) setMobileOpen(false); }, { passive: true });
}
function navSvg(name){
  const symbols={
    home:"dashboard",sources:"database",download:"download",analysis:"activity",
    trim:"scissors",compile:"clapperboard",traffic:"traffic-cone",models:"brain",
    projects:"folder",batches:"layers",templates:"template",review:"clipboard-check",
    exports:"file-output",ops:"gauge",settings:"settings",theme:"moon",menu:"menu",
    collapse:"panel-left-close",expand:"panel-left-open"
  };
  const symbol=symbols[name]||"database";
  const size=name==="collapse"||name==="expand"||name==="theme"?16:18;
  return `<svg class="dvp-navigation-glyph" viewBox="0 0 24 24" width="${size}" height="${size}" focusable="false" aria-hidden="true"><use href="/assets/icons/platform-navigation.svg#${symbol}"></use></svg>`;
}

function layout(){
  $("source-app").innerHTML = `
  <div class="dvp-platform-shell src-app-shell dvp-platform-module-sources" data-platform-module="sources">
    <aside class="sidebar admin-sidebar" id="src-admin-sidebar" aria-label="Navigasi utama">
      <div class="brand admin-brand">
        <div class="brand-logo" aria-hidden="true"><img src="/favicon.svg" alt="" width="32" height="32" /></div>
        <div class="brand-copy"><div class="brand-name">Drone Video Platform</div><div class="brand-sub">Monitoring workspace</div></div>
        <button id="src-sidebar-collapse" type="button" class="sidebar-toggle admin-collapse-toggle" title="Ciutkan navigasi" aria-label="Ciutkan navigasi" aria-expanded="true">${navSvg("collapse")}</button>
      </div>
      <nav class="admin-sidebar-nav" aria-label="Menu platform">
        <div class="admin-nav-cluster"><div class="admin-nav-caption">Platform</div>
          <a class="admin-nav-item" href="/" data-nav="home" data-nav-key="home"><span class="admin-nav-icon">${navSvg("home")}</span><span class="admin-nav-label">Dashboard</span></a>
          <a class="admin-nav-item active" href="/sources/" data-nav="sources" data-nav-key="sources" aria-current="page"><span class="admin-nav-icon">${navSvg("sources")}</span><span class="admin-nav-label">Manajemen sumber</span></a>
          <a class="admin-nav-item" href="/analysis/" data-nav="analysis" data-nav-key="analysis"><span class="admin-nav-icon">${navSvg("analysis")}</span><span class="admin-nav-label">AI Analysis</span></a>
          <a class="admin-nav-item" href="/trimmer/" data-nav="trimmer" data-nav-key="trimmer"><span class="admin-nav-icon">${navSvg("trim")}</span><span class="admin-nav-label">AI Trimmer</span></a>
          <a class="admin-nav-item" href="/downloader/" data-nav="downloader" data-nav-key="downloader"><span class="admin-nav-icon">${navSvg("download")}</span><span class="admin-nav-label">Downloader</span></a>
          <a class="admin-nav-item" href="/compiler/" data-nav="compiler" data-nav-key="compiler"><span class="admin-nav-icon">${navSvg("compile")}</span><span class="admin-nav-label">Video compiler</span></a>
        </div>
        <div class="admin-nav-divider"></div>
        <section class="admin-nav-group is-open" data-nav-group="workspace"><button type="button" class="admin-nav-group-toggle" aria-expanded="true"><span class="admin-nav-group-label">Workspace</span><span class="admin-group-chevron"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg></span></button><div class="admin-nav-group-body" aria-hidden="false"><div class="admin-nav-group-inner">
          <a class="admin-nav-item" href="/trimmer/#/"><span class="admin-nav-icon">${navSvg("home")}</span><span class="admin-nav-label">Ringkasan Trimmer</span></a>
          <a class="admin-nav-item" href="/trimmer/#/projects"><span class="admin-nav-icon">${navSvg("projects")}</span><span class="admin-nav-label">Proyek</span></a>
          <a class="admin-nav-item" href="/trimmer/#/batches"><span class="admin-nav-icon">${navSvg("batches")}</span><span class="admin-nav-label">Batch processing</span></a>
        </div></div></section>
        <section class="admin-nav-group is-open" data-nav-group="production"><button type="button" class="admin-nav-group-toggle" aria-expanded="true"><span class="admin-nav-group-label">Produksi video</span><span class="admin-group-chevron"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg></span></button><div class="admin-nav-group-body" aria-hidden="false"><div class="admin-nav-group-inner">
          <a class="admin-nav-item" href="/trimmer/#/templates"><span class="admin-nav-icon">${navSvg("templates")}</span><span class="admin-nav-label">Template pemantauan</span></a>
          <a class="admin-nav-item" href="/trimmer/#/review"><span class="admin-nav-icon">${navSvg("review")}</span><span class="admin-nav-label">Review & editing</span></a>
          <a class="admin-nav-item" href="/trimmer/#/exports"><span class="admin-nav-icon">${navSvg("exports")}</span><span class="admin-nav-label">Riwayat ekspor</span></a>
        </div></div></section>
        <section class="admin-nav-group is-open" data-nav-group="intelligence"><button type="button" class="admin-nav-group-toggle" aria-expanded="true"><span class="admin-nav-group-label">AI & model</span><span class="admin-group-chevron"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg></span></button><div class="admin-nav-group-body" aria-hidden="false"><div class="admin-nav-group-inner">
          <a class="admin-nav-item" href="/trimmer/#/models"><span class="admin-nav-icon">${navSvg("models")}</span><span class="admin-nav-label">AI Studio</span></a>
          <a class="admin-nav-item" href="/trimmer/#/intelligence"><span class="admin-nav-icon">${navSvg("traffic")}</span><span class="admin-nav-label">Transport Intelligence</span></a>
        </div></div></section>
        <section class="admin-nav-group is-open" data-nav-group="system"><button type="button" class="admin-nav-group-toggle" aria-expanded="true"><span class="admin-nav-group-label">Sistem</span><span class="admin-group-chevron"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg></span></button><div class="admin-nav-group-body" aria-hidden="false"><div class="admin-nav-group-inner">
          <a class="admin-nav-item" href="/trimmer/#/operations"><span class="admin-nav-icon">${navSvg("ops")}</span><span class="admin-nav-label">Pusat Operasi</span></a>
          <a class="admin-nav-item" href="/trimmer/#/settings"><span class="admin-nav-icon">${navSvg("settings")}</span><span class="admin-nav-label">Pengaturan</span></a>
        </div></div></section>
      </nav>
      <div class="sidebar-foot admin-sidebar-foot"><div class="admin-health-line"><span class="dot dot-ok"></span><span class="admin-health-label">Ruang kerja lokal</span></div><div class="admin-health-detail">Data tetap di perangkat ini</div></div>
    </aside>
    <button type="button" id="src-mobile-scrim" class="src-mobile-scrim" aria-label="Tutup navigasi" hidden></button>
    <div class="dvp-platform-main">
      <header class="dvp-platform-topbar"><button id="src-mobile-menu" type="button" class="src-icon-btn dvp-platform-icon-button" aria-label="Buka navigasi" aria-controls="src-admin-sidebar" aria-expanded="false" title="Buka navigasi">${navSvg("menu")}</button><div class="dvp-platform-heading"><div class="dvp-platform-eyebrow">Drone Video Platform / Workspace</div><h1>Manajemen Sumber</h1></div><div class="dvp-platform-topbar-actions"><span id="backend-status" class="dvp-platform-status">Memeriksa backend…</span><select id="src-palette" class="dvp-palette-control" aria-label="Palet aksen antarmuka">${UI_PALETTES.map(([k,n])=>`<option value="${k}">${n}</option>`).join("")}</select>${Object.entries(UI_APPEARANCE).map(([key,options])=>`<select id="src-${key}" class="dvp-appearance-control" aria-label="${key==='density'?'Kepadatan layout':'Intensitas animasi'}">${options.map(([k,n])=>`<option value="${k}">${n}</option>`).join("")}</select>`).join("")}<button id="theme-btn" type="button" class="dvp-platform-icon-button" aria-label="Ganti tema" title="Ganti tema">${navSvg("theme")}</button></div></header>
      <main class="dvp-platform-content"><div class="dvp-platform-page-frame" data-platform-frame="sources"><div class="src-shell">
    <header class="src-top">
      <div><a class="src-back" href="/">← Kembali ke overview</a><h1>Manajemen Sumber Video</h1><p>Inventaris URL YouTube, Streams/live, metadata, unduhan otomatis, dan pengaturan sumber dalam satu tempat.</p></div>
      <div class="src-actions"><a class="src-btn secondary" href="/trimmer/#/intelligence">Transport Intelligence →</a><a class="src-btn secondary" href="/downloader/">Buka Downloader →</a></div>
    </header>
    <nav class="src-tabs" role="tablist" aria-label="Navigasi manajemen sumber">
      <button id="src-tab-youtube" type="button" role="tab" aria-selected="true" aria-controls="tab-youtube" data-tab="youtube" class="active" tabindex="0">YouTube</button>
      <button id="src-tab-strategy" type="button" role="tab" aria-selected="false" aria-controls="tab-strategy" data-tab="strategy" tabindex="-1">PostgreSQL Strategi</button>
      <button id="src-tab-institution" type="button" role="tab" aria-selected="false" aria-controls="tab-institution" data-tab="institution" tabindex="-1">API Instansi</button>
      <button id="src-tab-folders" type="button" role="tab" aria-selected="false" aria-controls="tab-folders" data-tab="folders" tabindex="-1">Folder & Adobe</button>
    </nav>
    <div id="toast" class="src-toast" hidden></div>
    <section id="tab-youtube" class="src-panel" role="tabpanel" aria-labelledby="src-tab-youtube" tabindex="0">
      <article class="src-card src-guide">
        <div class="card-title"><div><h2>Alur kerja otomatis — ikuti dari atas ke bawah</h2><p>Konfigurasi satu kali. Setelah aktif, worker mengikuti interval setiap sumber (minimal 10 menit untuk Streams/live dan playlist) serta memproses file otomatis tanpa perlu klik setiap siklus.</p></div><span class="tag green">5 langkah</span></div>
        <div class="src-grid two">
          <div><b>01 · Siapkan konektor</b><p class="hint">Aplikasi menyiapkan yt-dlp, EJS, dan runtime JavaScript (Deno/Node) otomatis. YouTube Data API key tidak diperlukan.</p></div>
          <div><b>02 · Pilih sumber atau kata kunci</b><p class="hint">Cari berdasarkan kata kunci nama simpul transportasi, atau masukkan URL satu video, channel, playlist, dan tab Streams.</p></div>
          <div><b>03 · Aktifkan unduhan otomatis</b><p class="hint">Centang yt-dlp, konfirmasi hak/izin, dan pilih kualitas. File diunduh setelah video ditemukan.</p></div>
          <div><b>04 · Pemeriksaan setiap video di dalam sumber</b><p class="hint">Nama channel/playlist hanya menjadi alamat kontainer, bukan gerbang relevansi. Setiap video yang ditemukan dinilai dari judul video, metadata independen, konteks laporan, LLM lokal bila tersedia, dan bukti visual cepat bila diperlukan.</p></div>
          <div><b>05 · Unduh dan teruskan otomatis</b><p class="hint">Video yang memenuhi bukti relevansi dan hak/izin masuk antrean unduhan. File yang berhasil divalidasi otomatis didaftarkan ke Media Library, AI Analysis, Transport Intelligence, dan batch Trimmer/Compiler sesuai metadata yang tersedia.</p></div>
          <div><b>06 · Operasional sumber</b><p class="hint">Sumber dapat dijeda/diaktifkan, metadata dicoba ulang, dan riwayat publik dipindai ulang tanpa menghapus video yang sudah tersimpan.</p></div>
        </div>
        <p class="hint">Tidak ada ceiling tetap per jam. Sasaran awal 25 unduhan sukses/rolling-hour; prioritas current-day, aging histori, retry, dan slot resource berjalan adaptif. Throughput aktual bergantung pada koneksi, ketersediaan arsip video, dan kemampuan PC.</p>
        <p><a href="/sources-static/manual-rev16.html" target="_blank" rel="noopener">Buka panduan lengkap penggunaan Rev. 16 →</a></p>
      </article>
      <article class="src-card">
        <div class="card-title"><div><h2>YouTube — inventaris Streams/live dan playlist</h2><p>Pemantauan persisten hanya mengambil tab Streams/live beserta arsip historis dan playlist yang dipilih. Tab Videos induk dan pencarian massal tidak digunakan.</p></div><span class="tag green">Gratis · tanpa API key</span></div>
        <label><input id="yt-policy-consent" type="checkbox" style="width:auto;margin-right:8px" />Saya telah membaca <a href="/sources-static/privacy.html" target="_blank" rel="noopener">Kebijakan Data Sumber Video</a> dan memahami <a href="https://www.youtube.com/t/terms" target="_blank" rel="noopener">Ketentuan YouTube</a>.</label>
        <div class="notice"><b>Jalur konektor bertingkat.</b> yt-dlp adalah mesin utama untuk discovery dan unduhan; youtubei.js/InnerTube lokal menjadi fallback metadata berpaginasi; Invidious dan Piped adalah relay komunitas tanpa API key; RSS Atom menjadi fallback ringan (umumnya sekitar 15 item). Konektor komunitas hanya mengambil metadata dan dapat offline, lambat, atau membatasi request. Tidak ada API key, cookies akun, bypass DRM, paywall, atau akses privat. Pencarian nama channel menghasilkan kandidat uploader dari video publik sehingga wajib diverifikasi sebelum disimpan.</div>
        <div id="yt-connector-health" class="monitor-status">Status konektor lokal akan diperiksa di sini setelah kebijakan disetujui.</div>
        <div id="yt-system-alerts" class="src-alert-list" aria-live="polite"></div>
        <div id="yt-metadata-jobs" class="src-job-strip" aria-live="polite"><b>Inventaris metadata</b><span>Antrean metadata akan tampil setelah sumber dimuat.</span></div>
      </article>
      <article class="src-card">
        <div class="card-title"><div><h2>1. Tambah sumber YouTube ke inventaris</h2><p>Tambahkan URL playlist atau channel. Channel otomatis diarahkan ke Streams/live. URL video satuan masuk antrean pemrosesan satu kali dan tidak menjadi sumber pemantauan berulang.</p></div><span class="tag green">Tanpa API key</span></div>
        <div class="src-grid two">
          <div><label>1. Jenis sumber</label><select id="yt-scope"><option value="auto">Deteksi otomatis dari URL</option><option value="video">Satu video → antrean unduh satu kali</option><option value="channel">URL/handle channel → Streams/live</option><option value="playlist">Playlist tertentu</option><option value="streams">Streams/live dan arsip historis</option></select></div>
          <div><label>Nama sumber (opsional)</label><input id="yt-label" placeholder="Contoh: Pantauan Pelabuhan Merak" /></div>
        </div>
        <div id="yt-search-query-wrap" class="compact-fields" hidden><label>2. Kata kunci video yang dicari</label><input id="yt-search-query" placeholder="Contoh: drone aerial port traffic, aerial toll road monitoring" /><p class="hint">Masukkan frasa, objek, lokasi, atau aktivitas. Contoh: <b>drone aerial Pelabuhan Merak</b>, <b>aerial traffic toll road Indonesia</b>, <b>drone terminal bus parking</b>. Pencarian publik via yt-dlp; tidak perlu API key.</p></div>
        <div id="yt-source-url-wrap"><label>2. URL sumber YouTube</label><input id="yt-source-url" placeholder="Tempel URL playlist atau https://youtube.com/@channel/streams" /><p class="hint">Satu video masuk antrean satu kali; hasil dan statusnya disimpan pada antrean laporan video. Playlist untuk tautan playlist; Channel otomatis diarahkan ke Streams/live (bukan tab Videos).</p></div>
        <div id="yt-channel-name-wrap" class="src-grid two compact-fields">
          <div><label>Atau cari berdasarkan nama channel</label><input id="yt-channel-name" placeholder="Contoh: kanal resmi pelabuhan / instansi" /></div>
          <div class="toggle-wrap" style="align-items:end"><button id="yt-resolve-channel" class="src-btn secondary">Cari nama channel</button><span class="hint">Hasil berupa kandidat uploader dari video publik. Periksa handle dan sampel videonya sebelum memilih.</span></div>
        </div>
        <div id="yt-channel-choices" class="result-box" hidden></div>
        <div class="compact-fields node-keyword-card">
          <label for="yt-node-keywords"><b>Daftar simpul / lokasi yang dipantau (global)</b></label>
          <textarea id="yt-node-keywords" rows="4" placeholder="Pelabuhan Penyeberangan Merak\nJalan Akses\nGerbang / Loket Tiket\nArea Parkir\nDermaga 1\nTerminal\nStasiun\nGerbang Tol"></textarea>
          <div class="button-row"><button id="save-yt-node-keywords" class="src-btn secondary">Simpan daftar simpul</button><span class="hint">Simpul membantu normalisasi nama, metadata lokasi, dan konteks analisis setelah video lolos pemeriksaan visual. Simpul tidak dipakai untuk menolak sumber URL yang sudah Anda verifikasi atau membuat pencarian umum.</span></div>
        </div>
        <details class="src-advanced">
          <summary>Filter lanjutan (opsional) — tanggal, ukuran batch per siklus, dan filter judul</summary>
          <div class="src-grid two compact-fields">
            <div><label>Tanggal mulai (inklusif)</label><input type="date" id="yt-date-from" min="2000-01-01" max="2050-12-31" /></div>
            <div><label>Tanggal akhir (inklusif)</label><input type="date" id="yt-date-to" min="2000-01-01" max="2050-12-31" /></div>
            <div><label>Batch discovery per siklus (tetap)</label><input id="yt-max-scan" type="number" min="100" max="100" value="100" readonly aria-readonly="true" /><p class="hint">Tetap 100 posisi sumber per siklus. Tidak ada batas total histori pada sisi aplikasi: cursor disimpan dan dilanjutkan ke batch berikutnya hingga indeks publik berakhir. Ini bukan batas total 100 video.</p></div>
            <div><label>Batas playlist publik per channel</label><input id="yt-max-playlists" type="number" min="1" max="5000" value="1000" /><p class="hint">Default 1.000, dapat dinaikkan sampai 5.000 playlist per channel. Playlist diproses bertahap dalam antrean.</p></div>
            <div class="toggle-wrap"><label><input id="yt-include-live" type="checkbox" checked style="width:auto;margin-right:8px" />Sertakan live yang sedang berlangsung (khusus Streams)</label></div>
            <div><label>Kata kunci drone (satu per baris)</label><textarea id="yt-drone-keywords" rows="4">drone
uav
uas
aerial
aerial view
drone view
fpv
quadcopter
udara
pemantauan udara
pantauan udara</textarea><p class="hint">Hanya untuk discovery umum berbasis pencarian. Tidak dipakai untuk menolak playlist/channel URL yang Anda masukkan sendiri; video tetap diperiksa satu per satu secara visual.</p></div>
            <div class="toggle-wrap"><label><input id="yt-drone-only" type="checkbox" style="width:auto;margin-right:8px" />Hanya simpan metadata yang cocok dengan kata kunci drone</label></div>
            <div class="toggle-wrap"><label><input id="yt-require-node-match" type="checkbox" checked style="width:auto;margin-right:8px" />Wajib cocok dengan salah satu simpul (filter ketat)</label><p class="hint">Hanya berlaku pada discovery umum berbasis kata kunci. Untuk URL playlist/channel terverifikasi, filter ini dilewati; relevansi diputuskan per video melalui sampel visual.</p></div>
          </div>
          <p class="hint">Discovery persisten berjalan pada tab Streams/live atau playlist yang Anda tambahkan manual. Parser WhatsApp hanya membuat sumber Streams/live dari channel dan tidak mengambil tab playlist. Urutan identifikasi per video: nama/judul cocok langsung lolos; jika tidak cocok, periksa metadata independen; jika keduanya tidak cocok, baru lakukan preview visual. Nama atau metadata yang cocok langsung masuk antrean unduhan sesuai hak/izin.</p>
          <div class="button-row"><button id="yt-clear-dates" class="src-btn ghost">Gunakan semua riwayat</button><button id="yt-last-30-days" class="src-btn ghost">Batasi 30 hari terakhir</button></div>
        </details>

        <details class="src-advanced src-automation-settings">
          <summary>Pengaturan unduhan otomatis, jadwal worker, dan AI pipeline</summary>
          <p class="hint">Pengaturan ini menjadi bagian dari sumber yang sama. Setelah disimpan, worker menjalankan discovery dan unduhan otomatis pada interval yang dipilih; tombol Refresh hanya memperbarui tampilan.</p>
        <div class="src-grid two">
          <div><label>Interval siklus discovery (menit)</label><input id="yt-poll-interval" type="number" min="10" max="1440" value="10" /><p class="hint">Discovery histori berjalan 100 posisi per siklus. Sumber Streams/live dan playlist dilanjutkan minimal setiap 10 menit; isi interval lebih besar bila ingin mengurangi request.</p></div>
          <div class="toggle-wrap"><label><input id="yt-monitor-enabled" type="checkbox" checked style="width:auto;margin-right:8px" />Aktifkan pemantauan otomatis</label></div>
          <div><label>Label lokasi default untuk workspace</label><input id="yt-location-label" placeholder="Contoh: Pel. Merak - Area Pantauan" /></div>
          <div><label>Maksimum file diunduh per siklus</label><input id="yt-max-downloads" type="number" min="1" max="100" value="25" /><p class="hint">Batas per sumber setiap kali worker menguras antrean.</p></div>
          <div><label>Target unduhan selesai per jam</label><input id="yt-target-hourly-downloads" type="number" min="25" max="100" value="25" /><p class="hint">Target minimum 25 video selesai dalam rolling 60 menit. Ini sasaran throughput, bukan batas maksimum; sistem menyesuaikan antrean, jeda, dan konkurensi berdasarkan resource serta respons sumber.</p></div>
          <div><label>Jeda antarunduhan (detik)</label><input id="yt-download-delay" type="number" min="5" max="60" value="8" /></div>
          <div class="toggle-wrap"><label><input id="yt-auto-process" type="checkbox" checked style="width:auto;margin-right:8px" />Kirim file sah yang sudah terunduh ke pipeline Trimmer/Compiler otomatis</label></div>
          <div class="toggle-wrap"><label><input id="yt-metadata-screening" type="checkbox" checked style="width:auto;margin-right:8px" />Aktifkan pengayaan metadata (tidak menjadi gerbang relevansi untuk URL terverifikasi)</label><p class="hint">Urutan keputusan bersifat OR, bukan AND: nama/judul simpul cocok langsung diterima; bila tidak cocok, metadata independen (channel/deskripsi/lokasi) diperiksa; bila keduanya tidak cocok, sistem baru menjalankan preview visual. Bukti visual positif dapat diterima, sedangkan bukti yang belum meyakinkan tetap menunggu retry. Tanggal dan jam hanya diisi dari bukti nyata, tidak ditebak.</p></div>
        </div>
        <div class="notice warning"><b>Unduhan dan hak penggunaan.</b> Worker memakai yt-dlp + FFmpeg untuk video yang dapat diakses publik dan yang memang Anda miliki atau telah diizinkan pemiliknya. Video privat, khusus anggota, DRM, paywall, atau akses yang memerlukan login/cookies tidak dibypass. Live yang masih berlangsung ditandai menunggu hingga arsip selesai. Tidak ada batas maksimum tetap 30 file/jam: sasaran awal minimal 25 unduhan berhasil per rolling 60 menit, sedangkan concurrency dan jeda menyesuaikan CPU, RAM, disk, antrean, serta backoff sumber. Kinerja aktual tetap bergantung pada jaringan, durasi/ukuran video, dan pembatasan upstream. Antrean tidak mengunduh ulang file yang sudah tercatat.</div>
        <div class="src-grid two compact-fields">
          <div><label>Template URL direct-media mirror resmi (opsional)</label><input id="yt-media-template" placeholder="https://media.instansi.go.id/drone/{video_id}.mp4" /></div>
          <div><label>Host media tepercaya (pisahkan dengan koma)</label><input id="yt-media-hosts" placeholder="media.instansi.go.id, cdn.instansi.go.id" /></div>
          <div><label>Batas ukuran file per video (MB)</label><input id="yt-media-max" type="number" min="10" max="20480" value="20480" /></div>
          <div class="toggle-wrap"><label><input id="yt-auto-download" type="checkbox" checked disabled style="width:auto;margin-right:8px" />Unduh otomatis video yang lolos identifikasi (aktif setelah konfirmasi hak/izin)</label></div>
          <div class="toggle-wrap"><label><input id="yt-auto-download-mirror" type="checkbox" style="width:auto;margin-right:8px" />Gunakan direct-media mirror resmi jika tersedia</label></div>
          <div><label>Kualitas unduhan default</label><select id="yt-download-quality"><option value="1080" selected>1080p, turun otomatis ke 720p / 480p jika tidak tersedia</option><option value="720">Batasi maksimum 720p</option><option value="480">Batasi maksimum 480p</option><option value="0">Kualitas tertinggi tanpa batas resolusi</option><option value="1440">Batasi maksimum 1440p</option><option value="2160">Batasi maksimum 2160p / 4K</option></select><p class="hint">Default mengutamakan 1080p; bila tidak tersedia, yt-dlp memilih kualitas terbaik yang tersedia di bawah batas tersebut (mis. 720p atau 480p). Opsi tanpa batas tetap tersedia.</p></div>
        </div>
        <label><input id="yt-rights-confirmed" type="checkbox" checked style="width:auto;margin-right:8px" />Saya pemilik video atau telah memperoleh izin/hak yang diperlukan untuk mengunduh dan memproses semua video pada sumber ini.</label>
        <p class="hint">Mode yt-dlp memerlukan yt-dlp dan FFmpeg. Unduhan mengikuti konfirmasi hak/izin, sama seperti jalur Dashboard WhatsApp. Setelah hak/izin dikonfirmasi, video yang lolos identifikasi otomatis masuk antrean unduhan; bila konfirmasi tidak aktif, discovery metadata tetap berjalan tetapi transfer media ditahan.</p>
        <details class="src-help"><summary>Pengaturan mirror media resmi (opsional)</summary><p>Template mirror wajib memuat <code>{video_id}</code>. Gunakan hanya endpoint yang disediakan dan diotorisasi pemilik/instansi.</p></details>
        <div class="button-row"><button id="save-youtube-source" class="src-btn secondary">Simpan & masukkan antrean otomatis</button><button id="save-run-youtube-source" class="src-btn ghost">Simpan, antrekan & jalankan sekarang</button></div>
        </details>

        <div class="button-row"><button id="discover-youtube" class="src-btn primary">Simpan sumber & ambil metadata</button><button id="clear-youtube-results" class="src-btn ghost">Bersihkan hasil</button></div>
        <div id="yt-discovery-summary" class="result-box" hidden></div>
        <div id="yt-discovery-results" class="src-card table-card" style="margin-top:14px"><div class="empty">Tempel URL lalu sistem akan menyimpan sumber dan memasukkannya ke antrean otomatis.</div></div>
      </article>
      <article class="src-card">
        <div class="card-title"><div><h2>2. Impor sumber dari Google Drive / SharePoint</h2><p>Tempel tautan file atau folder publik. Sistem menelusuri folder dan subfolder, mengunduh video/dokumen yang didukung, membaca metadata serta URL YouTube di dokumen, lalu mendaftarkan video ke Media Library dan pipeline otomatis.</p></div><span class="tag blue">Google Drive · SharePoint · OneDrive</span></div>
        <div class="src-grid two">
          <div style="grid-column:1/-1"><label>URL share Google Drive atau SharePoint</label><input id="cloud-source-url" type="url" placeholder="https://drive.google.com/drive/folders/... atau https://tenant.sharepoint.com/:f:/s/..." autocomplete="off" /><p class="hint">Harus berupa tautan publik / Anyone with the link. Link yang meminta login, OTP, atau izin organisasi tidak dapat diakses tanpa akun dan tidak akan dibypass.</p></div>
          <div><label>Batas file per impor</label><input id="cloud-source-max-files" type="number" min="1" max="5000" value="1000" /><p class="hint">Termasuk file pada subfolder.</p></div>
          <div><label>Batas ukuran total impor (GB)</label><input id="cloud-source-max-gb" type="number" min="20" max="200" step="0.5" value="200" /><p class="hint">Setiap video/file maksimal 20 GB; total satu batch impor maksimal 200 GB.</p></div>
          <div class="toggle-wrap" style="grid-column:1/-1"><label><input id="cloud-source-rights" type="checkbox" style="width:auto;margin-right:8px" />Saya memiliki akses dan izin untuk mengunduh serta memproses file pada tautan cloud ini.</label></div>
        </div>
        <div class="notice info"><b>Privasi & penamaan otomatis.</b> Link share dipakai hanya selama proses berjalan dan tidak disimpan sebagai teks biasa; riwayat menyimpan host dan hash link. Nama file yang tidak terstruktur dinormalisasi dari nama file, folder/subfolder, dan metadata yang benar-benar ditemukan. Tanggal/jam yang tidak tersedia tetap ditandai “BelumTeridentifikasi”, bukan ditebak. File asli di cloud tidak diubah.</div>
        <div class="button-row"><button id="cloud-source-submit" class="src-btn primary">Telusuri subfolder & impor otomatis</button><button id="cloud-source-refresh" class="src-btn ghost">Refresh riwayat cloud</button></div>
        <div id="cloud-source-result" class="result-box" hidden></div>
        <div id="cloud-source-jobs" class="src-card table-card" style="margin-top:12px"><div class="empty">Belum ada impor cloud.</div></div>
      </article>
      <div class="src-section-head"><div><h2>Sumber YouTube terjadwal</h2><p>Daftar channel Streams/live dan playlist yang diperiksa otomatis; setiap sumber memiliki tanggal, batch tetap 100 posisi, cursor histori, dan interval siklus sendiri.</p></div><div class="button-row"><button id="run-due-youtube-sources" class="src-btn primary">Jalankan yang jatuh tempo</button><button id="refresh-youtube-sources" class="src-btn secondary">Refresh status</button></div></div>
      <div id="yt-sources-list" class="src-card table-card"><div class="empty">Memuat sumber terjadwal…</div></div>
      <div class="monitor-status" id="yt-monitor-status">Status worker pemantauan akan ditampilkan di sini.</div>
      <div class="src-section-head"><div><h2>Video terverifikasi dan riwayat unduhan</h2><p>Video yang cocok berdasarkan nama simpul/channel atau metadata masuk inventaris dan tetap terlihat selama pemantauan visual, unduhan, dan analisis. Kandidat yang tidak cocok ditolak sebelum antrean. URL video WhatsApp satuan tidak disimpan sebagai sumber permanen.</p></div><div class="button-row"><button id="download-youtube-manager" class="src-btn secondary">Unduh data manajemen sumber (JSON)</button><button id="download-youtube-inventory" class="src-btn secondary">Unduh inventaris video (CSV)</button><button id="clear-youtube-metadata" class="src-btn ghost">Hapus metadata lokal</button></div></div>
      <div id="yt-video-list" class="src-card table-card"><div class="empty">Belum ada metadata.</div></div>
    </section>
    <section id="tab-strategy" class="src-panel" role="tabpanel" aria-labelledby="src-tab-strategy" tabindex="0" hidden>
      <article class="src-card">
        <div class="card-title"><div><h2>PostgreSQL Strategi — sumber data instansi</h2><p>Koneksi read-only ke database Strategi melalui jaringan kantor. Data masuk ke antrean sumber yang sama dengan URL YouTube dan parser laporan; tidak ada tabel atau record yang ditulis ke PostgreSQL.</p></div><span id="strategy-state" class="tag gray">Belum diperiksa</span></div>
        <div class="notice"><b>Konfigurasi awal sudah ditanam pada aplikasi:</b> 192.168.59.128:5432 · strategidb · nusantarahub. Password tidak ditanam dan harus dimasukkan secara manual; setelah disimpan, password dilindungi Windows DPAPI CurrentUser. Pembaruan otomatis setiap 1 menit untuk delta terindeks. Sinkronisasi pertama dijalankan setelah konfigurasi aktif. Sistem membaca master lokasi dan metadata live streaming, menormalkan video ID, menolak duplikasi, lalu meneruskan item yang diizinkan ke antrean downloader existing. Password disimpan DPAPI CurrentUser pada Windows dan tidak dikirim kembali ke browser.</div>
        <div class="src-grid two">
          <div><label>Host / IP PostgreSQL kantor</label><input id="st-host" maxlength="253" value="192.168.59.128" autocomplete="off"></div>
          <div><label>Port</label><input id="st-port" type="number" min="1" max="65535" value="5432"></div>
          <div><label>Database</label><input id="st-database" maxlength="128" value="strategidb" autocomplete="off"></div>
          <div><label>Username read-only</label><input id="st-username" maxlength="128" value="nusantarahub" autocomplete="username"></div>
          <div><label>Password</label><input id="st-password" type="password" maxlength="1024" autocomplete="new-password" placeholder="Isi saat pertama kali / jika kredensial berubah"></div>
          <div><label>Mode TLS</label><select id="st-sslmode"><option value="require">require — enkripsi koneksi</option><option value="verify-full">verify-full — validasi sertifikat dan host</option><option value="disable">disable — hanya dengan izin admin</option></select></div>
        </div>
        <label><input id="st-allow-unencrypted" type="checkbox" style="width:auto;margin-right:8px">Admin mengizinkan koneksi tanpa TLS (risiko penyadapan).</label>
        <div class="src-section-head"><div><h2>Jadwal dan kebijakan impor</h2><p>Polling delta sumber setiap 1 menit. Tanpa tanggal, rolling membaca histori 7 hari dan jadwal mendatang 7 hari; dengan tanggal, rentang historis dipindai berurutan dari tanggal tertua dan dilanjutkan memakai cursor yang aman untuk tipe DATE maupun TIMESTAMP. Master lokasi diperbarui setiap 20 menit.</p></div></div>
        <div class="src-grid three">
          <div><label>Interval pemeriksaan</label><input id="st-interval" value="1 menit" readonly></div>
          <div><label>Histori rolling (hari ke belakang)</label><input id="st-days" type="number" min="1" max="31" value="7"></div>
          <div><label>Mode</label><input value="Read-only · coordinator" readonly></div>
          <div><label>Tanggal mulai historis (opsional)</label><input id="st-date-from" type="text" inputmode="numeric" autocomplete="off" maxlength="10" placeholder="dd/mm/yyyy" aria-describedby="st-date-help"></div>
          <div><label>Tanggal akhir historis (opsional)</label><input id="st-date-to" type="text" inputmode="numeric" autocomplete="off" maxlength="10" placeholder="dd/mm/yyyy" aria-describedby="st-date-help"></div>
        </div>
        <p id="st-date-help" class="hint">Isi dd/mm/yyyy atau yyyy-mm-dd. Historis maksimal 366 hari inklusif; tanpa tanggal, sistem membaca rolling 7 hari ke belakang dan 7 hari ke depan (termasuk jadwal siaran mendatang). Draft tidak berubah selama polling.</p><p id="st-draft" role="status" class="hint"></p><label><input id="st-enabled" type="checkbox" style="width:auto;margin-right:8px">Aktifkan pemantauan data baru otomatis.</label>
        <label><input id="st-rights-confirmed" type="checkbox" style="width:auto;margin-right:8px">Saya memiliki izin mengunduh dan mengolah video publik yang terdaftar pada sumber ini.</label>
        <div class="button-row"><button id="st-test" class="src-btn secondary">Uji koneksi read-only</button><button id="st-save" class="src-btn primary">Simpan konfigurasi</button><button id="st-sync" class="src-btn secondary">Periksa data sekarang</button><button id="st-driver" class="src-btn ghost">Pasang / retry driver</button><button id="st-disconnect" class="src-btn danger">Putuskan koneksi & hapus password</button></div>
        <div id="st-result" class="result-box" role="status" aria-live="polite" hidden></div>
        <div id="st-diagnostics" class="notice" role="status">Diagnostik koneksi belum diperiksa.</div>
        <div id="st-runtime" class="notice">Status koneksi belum dimuat.</div>
        <p class="hint">PC anggota cluster tidak membuat koneksi ke PostgreSQL. Hanya koordinator membaca database; master lokasi dan metadata yang diizinkan dibagikan melalui snapshot SQLite multi-PC yang ditandatangani.</p>
      </article>
      <article class="src-card">
        <div class="card-title"><div><h2>Inbox PostgreSQL Strategi</h2><p>Riwayat metadata yang telah dibaca dan status deduplikasi / handoff.</p></div><button id="st-refresh" class="src-btn secondary">Refresh status</button></div>
        <div id="st-progress" class="src-grid three" role="status"></div><div id="st-inbox-counts" class="src-grid three"></div>
        <div id="st-recent" class="table-card"><div class="empty">Belum ada data.</div></div>
      </article>
    </section>

    <section id="tab-institution" class="src-panel" role="tabpanel" aria-labelledby="src-tab-institution" tabindex="0" hidden>
      <article class="src-card">
        <div class="card-title"><div><h2>Koneksi API instansi</h2><p>Gunakan endpoint resmi yang memang disediakan instansi.</p></div><span id="institution-state" class="tag gray">Belum dikonfigurasi</span></div>
        <div class="src-grid two">
          <div><label>Nama koneksi</label><input id="inst-name" placeholder="API Data Pemantauan" /></div>
          <div><label>URL endpoint (HTTPS; HTTP hanya untuk intranet)</label><input id="inst-url" placeholder="https://api.instansi.go.id/v1/pemantauan" /></div>
          <div><label><input id="inst-private" type="checkbox" style="width:auto;margin-right:8px" />Endpoint berada di intranet/private network</label><p class="subhint">Aktifkan hanya jika endpoint resmi instansi memang memakai IP jaringan internal. HTTP hanya diizinkan saat opsi ini aktif; loopback tetap ditolak.</p></div>
          <div><label>Metode autentikasi</label><select id="inst-auth"><option value="none">Tanpa autentikasi</option><option value="bearer">Bearer token</option><option value="header">API key pada header</option></select></div>
          <div><label>Nama header (untuk API key)</label><input id="inst-header" value="X-API-Key" /></div>
          <div><label>Token / API key</label><input id="inst-token" type="password" autocomplete="off" placeholder="Kosongkan jika tidak ingin mengganti token" /></div>
          <div><label>Path daftar data (JSON)</label><input id="inst-items-path" value="items" placeholder="data.items" /></div>
          <div><label>Interval polling (menit)</label><input id="inst-interval" type="number" min="5" max="1440" value="60" /></div>
          <div><label><input id="inst-enabled" type="checkbox" style="width:auto;margin-right:8px" />Aktifkan koneksi ini</label><p class="subhint">Polling otomatis akan mengikuti interval jika worker sumber diaktifkan.</p></div>
          <div><label><input id="inst-auto-download" type="checkbox" style="width:auto;margin-right:8px" />Unduh otomatis direct media yang diizinkan</label><p class="subhint">Hanya file video langsung dari host API atau host yang Anda izinkan. URL YouTube dan halaman web biasa tidak diunduh.</p></div>
          <div><label>Host media tepercaya tambahan (opsional)</label><input id="inst-media-hosts" placeholder="media.instansi.go.id, cdn.instansi.go.id" /><p class="subhint">Satu atau beberapa hostname, pisahkan dengan koma. Host API utama otomatis dipercaya.</p></div>
          <div><label>Batas item per polling API</label><input id="inst-max-items" type="number" min="1" max="10000" value="5000" /><p class="subhint">Batas per satu polling, bukan kuota harian. Default 5.000 item, maksimal 10.000.</p></div>
          <div><label>Batas ukuran per video (MB)</label><input id="inst-media-max" type="number" min="10" max="20480" value="20480" /><p class="subhint">Unduhan yang melewati batas akan ditolak.</p></div>
        </div>
        <h3>Pemetaan nama field respons JSON</h3>
        <p class="subhint">Isi nama field dari respons API instansi agar data dapat dibaca sebagai laporan internal.</p>
        <div class="src-grid three">
          <div><label>Tanggal</label><input id="map-date" value="date" /></div>
          <div><label>Jam</label><input id="map-time" value="time" /></div>
          <div><label>Lokasi / simpul</label><input id="map-location" value="location" /></div>
          <div><label>Kondisi lalin</label><input id="map-traffic" value="traffic" /></div>
          <div><label>URL video</label><input id="map-video" value="video_url" /></div>
          <div><label>Deskripsi</label><input id="map-description" value="description" /></div>
        </div>
        <div class="button-row"><button id="save-institution" class="src-btn primary">Simpan koneksi</button><button id="test-institution" class="src-btn secondary">Uji koneksi</button><button id="poll-institution" class="src-btn secondary">Ambil data sekarang</button></div>
        <div id="inst-result" class="result-box" hidden></div>
      </article>
      <div class="src-section-head"><div><h2>Data API instansi yang diterima</h2><p>Video direct media yang sah dapat diunduh otomatis bila opsi di atas diaktifkan.</p></div><button id="clear-pending" class="src-btn ghost">Bersihkan antrean</button></div>
      <div id="institution-pending" class="src-card table-card"><div class="empty">Memuat antrean…</div></div>
      <div class="notice">Pengunduhan dibatasi pada URL file video langsung melalui HTTPS (HTTP hanya bila intranet diaktifkan), host API/allowlist, Content-Type video atau ekstensi video yang dikenal, dan batas ukuran. URL YouTube ditangani melalui pengaturan YouTube terpisah. Pastikan sumber dan hak penggunaan media memang diizinkan instansi.</div>
    </section>
    <section id="tab-folders" class="src-panel" role="tabpanel" aria-labelledby="src-tab-folders" tabindex="0" hidden>
      <article class="src-card">
        <div class="card-title"><div><h2>Pengaturan folder pemantauan</h2><p>Seluruh root, pola nama, dan subfolder dapat diubah dari dashboard ini.</p></div><span class="tag blue">Fleksibel</span></div>
        <label>Folder root (kosong = lokasi default aplikasi)</label><input id="folder-root" placeholder="D:\\DroneMonitoring" />
        <label>Pola nama folder induk</label><input id="folder-pattern" value="Pemantauan_{day}_{date}_{location}" />
        <div class="hint">Token yang didukung: <code>{day}</code>, <code>{date}</code>, <code>{location}</code>, <code>{time}</code>, <code>{incident}</code>.</div>
        <label>Daftar subfolder — satu nama per baris</label><textarea id="folder-subfolders" rows="9"></textarea>
        <div class="button-row"><button id="save-folders" class="src-btn primary">Simpan pengaturan folder</button><button id="reset-folders" class="src-btn ghost">Kembalikan default</button></div>
        <div class="notice">Subfolder awal mengikuti struktur: 00 Exports, 01 Script Working Files, 02 RAW, 03 MUSIC, 04 Graphics, 06 SFX, 07 Templates. Folder 05 VO tidak dibuat. Pengaturan ini menjadi konfigurasi untuk workspace baru; perubahan tidak memindahkan atau menimpa folder produksi yang sudah ada.</div>
      </article>
    </section>
    <footer class="src-footer">Drone Video Platform · sumber lokal dan metadata · <a href="/">Ringkasan</a> · <a href="/docs">API docs</a></footer>
      </div></div></main>
    </div>
  </div>`;
  initSourceSidebar();
  bind();
}

function toast(msg, bad=false){const el=$("toast");el.textContent=msg;el.className=`src-toast ${bad?"bad":"good"}`;el.hidden=false;setTimeout(()=>el.hidden=true,6500);}
function setBusy(id,busy,label){const b=$(id);if(!b)return;b.disabled=busy;if(busy){b.dataset.old=b.textContent;b.textContent=label||"Memproses…";}else if(b.dataset.old){b.textContent=b.dataset.old;delete b.dataset.old;}}

async function load(){
  try{
    const d=await api("/api/sources");state=d;
    if($("yt-node-keywords") && Array.isArray(d.youtube?.node_keywords))$("yt-node-keywords").value=d.youtube.node_keywords.join("\n");
    const consent=$("yt-policy-consent"); if(consent) consent.checked=youtubePolicyAccepted();
    hydrateYoutubePreferences();
    $("backend-status").textContent="Backend terhubung";
    $("inst-name").value=d.institution.name||"";$("inst-url").value=d.institution.endpoint_url||"";
    $("inst-auth").value=d.institution.auth_type||"none";$("inst-private").checked=!!d.institution.allow_private_network;$("inst-header").value=d.institution.auth_header||"X-API-Key";
    $("inst-items-path").value=d.institution.items_path||"items";$("inst-interval").value=d.institution.poll_interval_minutes||60;
    $("inst-enabled").checked=!!d.institution.enabled;
    $("inst-auto-download").checked=!!d.institution.auto_download_direct_media;
    $("inst-media-hosts").value=(d.institution.trusted_media_hosts||[]).join(", ");
    $("inst-media-max").value=Number(d.institution.media_max_mb||20480)===2048?20480:(d.institution.media_max_mb||20480);
    $("inst-max-items").value=d.institution.max_items_per_poll||5000;
    const m=d.institution.mapping||{};$("map-date").value=m.date||"date";$("map-time").value=m.time||"time";
    $("map-location").value=m.location||"location";$("map-traffic").value=m.traffic||"traffic";
    $("map-video").value=m.video_url||"video_url";$("map-description").value=m.description||"description";
    $("institution-state").textContent=d.institution.endpoint_url?"Endpoint tersimpan":"Belum dikonfigurasi";
    $("institution-state").className=`tag ${d.institution.endpoint_url?"green":"gray"}`;
    $("folder-root").value=d.folder.root||"";$("folder-pattern").value=d.folder.pattern||"Pemantauan_{day}_{date}_{location}";
    $("folder-subfolders").value=(d.folder.subfolders||[]).join("\n");
    setDefaultDateWindow();
    applyYoutubeScopeLimits();
    $("yt-auto-download").dispatchEvent(new Event("change"));$("yt-auto-download-mirror").dispatchEvent(new Event("change"));
    await loadYoutubeManager();await loadPending();
  }catch(e){$("backend-status").textContent="Status layanan lokal belum diperbarui";toast(e.message,true);}
}
function localDateString(d){const x=new Date(d.getTime()-d.getTimezoneOffset()*60000);return x.toISOString().slice(0,10);}
function setDefaultDateWindow(){
  // Kosong berarti seluruh riwayat publik. Rentang tanggal hanya diterapkan
  // ketika operator memilih preset 30 hari atau mengisi tanggal manual.
}

function applyYoutubeScopeLimits(){
  const max=$("yt-max-scan");
  const mode=$("yt-scope").value;
  max.min="100"; max.max="100"; max.value="100"; max.readOnly=true;
  const isSearch=false;
  const isChannelMode=mode==="channel" || mode==="streams" || mode==="auto";
  $("yt-search-query-wrap").hidden=!isSearch;
  $("yt-source-url-wrap").hidden=isSearch;
  $("yt-source-url").disabled=isSearch;
  $("yt-channel-name-wrap").hidden=isSearch || !isChannelMode;
  const minPoll=10;
  $("yt-poll-interval").min=String(minPoll);
  if(Number($("yt-poll-interval").value)<minPoll)$("yt-poll-interval").value=String(minPoll);
  $("yt-download-delay").min="5";
  if(Number($("yt-download-delay").value)<5)$("yt-download-delay").value="5";
  $("yt-max-downloads").min="1";
  $("yt-max-downloads").max="100";
}

function youtubeQueryBody(){
  return {
    source_url:$("yt-source-url").value.trim(),search_query:$("yt-search-query").value.trim()||null,
    label:$("yt-label").value.trim(),scope:$("yt-scope").value,
    date_from:$("yt-date-from").value||null,date_to:$("yt-date-to").value||null,
    max_scan:100,
    max_channel_playlists:Math.min(5000,Math.max(1,Number($("yt-max-playlists").value||1000))),
    max_downloads_per_hour:0,target_downloads_per_hour:Math.min(100,Math.max(25,Number($("yt-target-hourly-downloads").value||25))),
    metadata_drone_only:$("yt-drone-only").checked,
    drone_keywords:$("yt-drone-keywords").value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean),
    node_keywords:$("yt-node-keywords").value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean),
    require_node_match:$("yt-require-node-match").checked,
    include_current_live:$("yt-include-live").checked
  };
}
const youtubeResultSets = new Map();
// Shared selection state used by inventory rendering and bulk actions.
// Previously this Set was referenced without ever being declared, aborting
// the source dashboard render with "selectedYoutubeVideoKeys is not defined".
const selectedYoutubeVideoKeys = new Set();
const YT_VIDEO_PAGE_SIZE = 50;
let youtubeVideoPage = 0;
let youtubeVideoCount = 0;
function formatVideoDuration(value){
  const n=Math.max(0,Number(value||0));if(!n)return "Durasi —";
  const h=Math.floor(n/3600),m=Math.floor((n%3600)/60),s=Math.floor(n%60);
  return h?`${h}:${String(m).padStart(2,"0")}:${String(s).padStart(2,"0")}`:`${m}:${String(s).padStart(2,"0")}`;
}
function renderYoutubeVideos(rows,targetId="yt-video-list",page=1,totalCount=null){
  const el=$(targetId);if(!el)return;
  const serverMode=targetId==="yt-video-list";
  let data;
  if(serverMode){data=Array.isArray(rows)?rows:[];youtubeVideoCount=Number(totalCount??youtubeVideoCount??data.length);}
  else{data=Array.isArray(rows)?rows:(youtubeResultSets.get(targetId)||[]);if(Array.isArray(rows))youtubeResultSets.set(targetId,rows);data=youtubeResultSets.get(targetId)||[];}
  const count=serverMode?youtubeVideoCount:data.length;
  const pageSize=serverMode?YT_VIDEO_PAGE_SIZE:50;
  const totalPages=Math.max(1,Math.ceil(count/pageSize));
  const current=Math.max(1,Math.min(Number(page)||1,totalPages));
  if(!data.length){el.innerHTML=`<div class="empty">${count?"Memuat halaman inventaris…":"Belum ada metadata video. Tambahkan URL video satuan atau sumber Streams/live; metadata akan diproses otomatis di antrean."}</div>`;return;}
  const rowsOnPage=serverMode?data:data.slice((current-1)*pageSize,current*pageSize);
  const startIndex=(current-1)*pageSize;
  const pageKeys=rowsOnPage.map(v=>String(v.video_id||v.id||v.youtube_id||v.url||"")).filter(Boolean);
  const allPageSelected=pageKeys.length>0&&pageKeys.every(key=>selectedYoutubeVideoKeys.has(key));
  el.innerHTML=`<div class="small muted">Menampilkan ${startIndex+1}–${Math.min(startIndex+rowsOnPage.length,count)} dari ${count.toLocaleString("id-ID")} video inventaris. ${serverMode?"Halaman dimuat dari server agar tabel tidak memuat 20.000 baris sekaligus.":`Halaman ${current}/${totalPages}.`}</div><div class="button-row yt-selection-toolbar"><label class="inline-check"><input type="checkbox" data-select-youtube-page ${allPageSelected?"checked":""}/> Pilih semua di halaman ini</label><span class="small muted" data-youtube-selected-count>${selectedYoutubeVideoKeys.size} dipilih</span><button type="button" class="src-btn ghost" data-clear-youtube-selection>Kosongkan pilihan</button></div><div class="table-scroll"><table><thead><tr><th><input type="checkbox" aria-label="Pilih semua video pada halaman" data-select-youtube-page ${allPageSelected?"checked":""}/></th><th>Video / kontainer</th><th>Konteks laporan / simpul</th><th>Publikasi</th><th>Jenis</th><th>Kata kunci</th><th>Metadata / media</th></tr></thead><tbody>${rowsOnPage.map(v=>{
    const selectionKey=String(v.video_id||v.id||v.youtube_id||v.url||"");
    const date=v.live_start||v.published_at||"";const kind=v.is_live_now?"LIVE aktif":v.is_upcoming?"Live terjadwal":v.is_live_archive?"Arsip live":(v.source_scope==="playlist"?"Playlist":"Unggahan");
    const downloadStatus=String(v.download_status||"pending");
    const downloadLabels={downloaded:"Terunduh · file terverifikasi",already_in_download_archive:"Sudah ada di arsip",queued_for_download:"Menunggu antrean unduh",queued_for_next_cycle:"Menunggu siklus berikutnya",queued_retry:"Menunggu percobaan ulang",downloading:"Sedang diunduh",preparing_download:"Menyiapkan koneksi/stream",awaiting_rights_confirmation:"Menunggu konfirmasi hak/izin",pending_download_preflight:"Menunggu validasi awal",pending_identity_review:"Menunggu bukti identitas",superseded_file_deleted:"Dihapus · digantikan versi terbaru",deleted_superseded:"Dihapus permanen",deleted_by_user:"Dihapus permanen oleh pengguna",rejected_visual:"Ditolak · visual",rejected_by_visual_identity:"Ditolak · visual",rejected_high_confidence_visual:"Ditolak · visual",rejected_metadata:"Ditolak · metadata",rejected_by_ai:"Ditolak · AI",rejected_by_target_gate:"Ditolak · target area",excluded_by_node_filter:"Dikecualikan · filter simpul",rejected_by_user:"Ditolak operator",failed:"Gagal diunduh",download_failed:"Gagal diunduh",file_missing:"File tidak ditemukan",blocked_permanent:"Diblokir permanen",live_in_progress_waiting_archive:"Menunggu arsip live",upcoming_waiting_start:"Menunggu live dimulai"};
    const downloadTone=downloadStatus==="downloaded"||downloadStatus==="already_in_download_archive"?"green":downloadStatus.startsWith("rejected")||downloadStatus==="rejected_by_ai"||downloadStatus==="rejected_high_confidence_visual"||downloadStatus==="rejected_by_target_gate"||downloadStatus==="excluded_by_node_filter"||downloadStatus==="rejected_by_user"||downloadStatus==="failed"||downloadStatus==="download_failed"||downloadStatus==="file_missing"||downloadStatus==="blocked_permanent"||downloadStatus==="superseded_file_deleted"||downloadStatus==="deleted_by_user"?"red":downloadStatus.includes("queued")||downloadStatus.includes("pending")||downloadStatus==="downloading"||downloadStatus==="preparing_download"||downloadStatus==="awaiting_rights_confirmation"?"amber":"gray";
    const progress=Number(v.download_progress||0);
    const progressText=downloadStatus==="preparing_download"?`<div class="muted-cell">Menyiapkan metadata stream; transfer byte belum dimulai, bukan progres 0% palsu.</div>`:downloadStatus==="downloading"?`<div class="muted-cell">${v.download_progress==null?"Transfer aktif · ukuran total belum diketahui":`Progres ${progress.toFixed(1)}%`}${v.downloaded_bytes?` · ${(Number(v.downloaded_bytes)/1048576).toFixed(1)} MB`:""}${v.download_speed?` · ${(Number(v.download_speed)/1048576).toFixed(2)} MB/dtk`:""}</div>`:"";
    const media=`<span class="tag ${downloadTone}">${esc(downloadLabels[downloadStatus]||downloadStatus||"Metadata saja")}</span>${progressText}${v.downloaded_path?`<div class="muted-cell">${esc(v.downloaded_path)}</div>`:""}${v.download_message?`<div class="muted-cell">${esc(v.download_message)}</div>`:""}`;
    const report=v.report_metadata&&typeof v.report_metadata==="object"?v.report_metadata:{};
    const titleMeta=[v.parsed_location||report.location||v.report_location||"",v.recorded_date||report.date||v.report_date||"",v.recorded_time?(v.recorded_time+" "+(v.recorded_timezone||"")):(report.time?report.time+" "+(report.timezone||""):""),v.parsed_weekday||""].filter(Boolean).join(" · ");
    const nodeHits=(v.matched_node_keywords||[]).slice(0,3).join(", ");
    const screening=v.metadata_screening||{};const screeningStatus=screening.status||v.metadata_screening_status||"belum_diperiksa";const screeningLabels={node_identity_85_match:"Nama simpul ≥85% · unduhan langsung",title_match:"Nama simpul cocok dari judul",title_drone_match:"Kata kunci drone cocok dari judul",metadata_drone_match:"Kata kunci drone cocok dari metadata",metadata_match:"Metadata nama simpul cocok",pending_identity_evidence:"Belum ada bukti teks; visual hanya fallback"};const screeningLabel=screeningLabels[screeningStatus]||screeningStatus;const monitoring=v.monitoring_metadata||screening.monitoring_recognition||{};
    const screeningTone=["title_match","title_drone_match","metadata_drone_match","metadata_match","likely_drone_related","node_identity_85_match"].includes(screeningStatus)?"green":(screeningStatus==="pending_identity_evidence"?"amber":"gray");
    const duplicateMatches=Array.isArray(v.possible_duplicate_matches)?v.possible_duplicate_matches:[];
    const channel=v.channel_url?`<a target="_blank" rel="noopener" href="${esc(v.channel_url)}">${esc(v.channel_title||"Channel")}</a>`:esc(v.channel_title||"Channel tidak terdeteksi");
    const desc=String(v.description||"").slice(0,400);
    const reportRows=[report.weather?`Cuaca: ${report.weather}`:"",report.wave_height?`Gelombang: ${report.wave_height} ${report.wave_direction||""}`:"",report.traffic?`Lalin: ${report.traffic}`:"",report.traffic_engineering?`Rekayasa: ${report.traffic_engineering}`:"",report.notes?`Catatan: ${report.notes}`:""].filter(Boolean);
    const canonical=v.canonical_title||monitoring.canonical_title||"";
    const recognition=v.canonical_title_status||monitoring.recognition_status||"not_identified";
    const nodeIdentity=v.node_identity||monitoring.node_identity||{};
    const nodeIdentityConfidence=Number(v.node_identity_confidence??nodeIdentity.confidence??monitoring.node_identity_confidence??0);
    const nodeIdentityAccepted=String(v.node_identity_status||nodeIdentity.status||"").toLowerCase()==="identified"||monitoring.node_identity_accepted===true;
    const nodeIdentityName=String(nodeIdentity.node_name||monitoring.node_name||v.parsed_location||"").trim();
    const eventMetadataComplete=Boolean(v.canonical_title_complete??monitoring.canonical_title_complete);
    const sourceMasterAccepted=nodeIdentity.source_match_accepted!==false;
    const recognitionLabel=nodeIdentityAccepted?`Nama simpul teridentifikasi · ${nodeIdentityName||"nama standar"}${sourceMasterAccepted?" · cocok sumber":" · tidak cocok master sumber"}`:recognition==="needs_review"?"Perlu pemeriksaan nama simpul":"Nama simpul belum teridentifikasi";
    const recognitionTone=nodeIdentityAccepted?(sourceMasterAccepted?"green":"amber"):recognition==="needs_review"?"amber":"gray";
    const canonicalPanel=canonical?`<div class="yt-canonical-panel"><div class="row-inline"><span class="tag ${recognitionTone}">${esc(recognitionLabel)}${nodeIdentityAccepted?` · ${(nodeIdentityConfidence*100).toFixed(1)}%` : ""}</span><span class="tag ${eventMetadataComplete?"green":"amber"}">Metadata kejadian: ${eventMetadataComplete?"lengkap":"belum lengkap"}</span></div><div class="muted-cell">Identitas nama simpul diputuskan terpisah dari tanggal, jam, kondisi lalu lintas, dan hasil analisis AI.</div><b class="yt-canonical-title">${esc(canonical)}</b><div class="row-inline"><button class="mini" type="button" data-copy-canonical="${esc(canonical)}">Salin judul standar</button><a class="mini" href="/trimmer/#/intelligence">Buka Transport Intelligence →</a></div></div>`:`<div class="yt-canonical-panel"><span class="tag gray">Judul pantauan belum lengkap</span><div class="muted-cell">Metadata belum cukup untuk membuat judul empat komponen yang tervalidasi.</div><a class="mini" href="/trimmer/#/intelligence">Periksa metadata →</a></div>`;
    const metadataDetail=`<details class="yt-meta-details"><summary>Metadata lengkap · ${formatVideoDuration(v.duration)}</summary><div class="yt-meta-grid"><span>Channel</span><b>${channel}</b><span>Channel ID</span><b>${esc(v.channel_id||"—")}</b><span>Dipublikasikan</span><b>${esc(date?new Date(date).toLocaleString("id-ID"):"—")}</b><span>Status live</span><b>${esc(v.live_status||kind)}</b><span>Playlist / sumber</span><b>${esc(v.playlist_title||v.source_scope||"—")}</b>${desc?`<span>Deskripsi</span><b>${esc(desc)}</b>`:""}${reportRows.length?`<span>Laporan WA</span><b>${esc(reportRows.join(" · "))}</b>`:""}${(v.report_metadata_history||[]).length?`<span>Riwayat laporan</span><b>${(v.report_metadata_history||[]).length} konteks laporan tersimpan</b>`:""}${(v.source_history||[]).length?`<span>Asal sumber</span><b>${(v.source_history||[]).length} jalur sumber tertaut</b>`:""}<span>Penapisan metadata</span><b>${esc(screening.status||"belum diperiksa")} · ${esc(screening.reason||"belum ada hasil")}</b><span>Judul standar pantauan</span><b>${esc(v.canonical_title||monitoring.canonical_title||"Belum dapat dinormalisasi")}</b><span>Identitas nama simpul dari judul</span><b>${esc(nodeIdentityName||"Belum teridentifikasi")} · ${nodeIdentityAccepted?(nodeIdentityConfidence*100).toFixed(1)+"% (ambang 85%)":"perlu pemeriksaan"}</b><span>Kecocokan master sumber</span><b>${nodeIdentityAccepted?(sourceMasterAccepted?"Cocok · boleh masuk antrean unduhan":"Tidak cocok · tidak boleh diunduh dari sumber ini"):"Belum diputuskan"}</b><span>Kelengkapan metadata kejadian</span><b>${eventMetadataComplete?"Lengkap":"Belum lengkap"} · ${esc(String(monitoring.completeness_score??"—"))}%</b><span>Nama standar file</span><b>${esc(v.standard_filename||"Belum dibuat")}</b>${duplicateMatches.length?`<span>Kandidat duplikat</span><b>${duplicateMatches.length} video mirip · perlu tinjauan operator (${esc(duplicateMatches.map(x=>x.reason).join(", "))})</b>`:""}</div></details>`;
    return `<tr><td><input type="checkbox" aria-label="Pilih video ${esc(v.display_title||v.title||selectionKey)}" data-youtube-select="${esc(selectionKey)}" ${selectedYoutubeVideoKeys.has(selectionKey)?"checked":""}/></td><td><a class="video-link" target="_blank" rel="noopener" href="${esc(v.watch_url)}">${esc(v.display_title||v.canonical_title||v.title||v.video_id)}</a><div class="muted-cell">${channel} · ${esc(v.video_id||"")}</div>${v.legacy_history_only?`<span class="tag amber">Riwayat tersimpan · tidak diproses otomatis</span><div class="muted-cell">${esc(v.legacy_history_reason||"Item lama dipertahankan sebagai riwayat.")}</div>`:""}${canonicalPanel}${metadataDetail}</td><td>${esc(titleMeta||"Tidak ada konteks laporan")}${nodeHits?`<div class="muted-cell">Simpul cocok: ${esc(nodeHits)}</div>`:""}</td><td>${esc(date?new Date(date).toLocaleDateString("id-ID"):"—")}<div class="muted-cell">${formatVideoDuration(v.duration)}</div></td><td><span class="tag ${v.is_live_now?"red":"gray"}">${kind}</span></td><td>${v.drone_keyword_match?`<span class="tag green">Cocok: ${esc((v.drone_keywords_hit||[]).slice(0,3).join(", "))}</span>`:'<span class="tag gray">Belum ada kecocokan kata kunci</span>'}</td><td><span class="tag ${screeningTone}">Metadata: ${esc(screeningLabel)}</span><div class="muted-cell">${Math.round(Number(screening.score||0)*100)}% skor petunjuk metadata · bukan hasil visual AI</div><div class="muted-cell">Visual gate: ${esc((v.visual_screening||{}).status||v.visual_screening_status||"Lolos sebelum masuk inventaris")}</div>${duplicateMatches.length?`<div class="muted-cell"><span class="tag amber">${duplicateMatches.length} kandidat duplikat · review</span></div>`:""}<div class="muted-cell">${media}</div></td></tr>`;
  }).join("")}</tbody></table></div><div class="button-row yt-pagination"><button class="src-btn ghost" data-result-prev="${esc(targetId)}" ${current<=1?"disabled":""}>← Sebelumnya</button><label class="small muted">Ke halaman <input type="number" min="1" max="${totalPages}" value="${current}" data-result-page="${esc(targetId)}" style="width:68px;min-height:30px;padding:4px 7px;border:1px solid var(--admin-border);border-radius:8px;background:var(--admin-panel);color:var(--admin-text)"/> / ${totalPages}</label><button class="src-btn ghost" data-result-next="${esc(targetId)}" ${current>=totalPages?"disabled":""}>Berikutnya →</button></div>`;
  el.querySelectorAll("[data-select-youtube-page]").forEach(control=>control.addEventListener("change",()=>{pageKeys.forEach(key=>control.checked?selectedYoutubeVideoKeys.add(key):selectedYoutubeVideoKeys.delete(key));renderYoutubeVideos(null,targetId,current,serverMode?youtubeVideoCount:null);}));
  el.querySelectorAll("[data-youtube-select]").forEach(control=>control.addEventListener("change",()=>{const key=control.getAttribute("data-youtube-select");if(control.checked)selectedYoutubeVideoKeys.add(key);else selectedYoutubeVideoKeys.delete(key);const countNode=el.querySelector("[data-youtube-selected-count]");if(countNode)countNode.textContent=`${selectedYoutubeVideoKeys.size} dipilih`;el.querySelectorAll("[data-select-youtube-page]").forEach(x=>x.checked=pageKeys.length>0&&pageKeys.every(key=>selectedYoutubeVideoKeys.has(key)));}));
  el.querySelector("[data-clear-youtube-selection]")?.addEventListener("click",()=>{selectedYoutubeVideoKeys.clear();renderYoutubeVideos(null,targetId,current,serverMode?youtubeVideoCount:null);});
  el.querySelector("[data-result-page]")?.addEventListener("change",event=>{const value=Math.max(1,Math.min(totalPages,Number(event.target.value)||1));serverMode?void loadYoutubeVideoPage(value-1):renderYoutubeVideos(null,targetId,value);});
  el.querySelectorAll("[data-copy-canonical]").forEach(button=>button.addEventListener("click",async()=>{
    const value=button.getAttribute("data-copy-canonical")||"";
    try{await navigator.clipboard.writeText(value);toast("Judul standar disalin.");}
    catch{window.prompt("Salin judul standar:",value);}
  }));
  const prev=el.querySelector("[data-result-prev]");const next=el.querySelector("[data-result-next]");
  if(prev)prev.addEventListener("click",()=>serverMode?void loadYoutubeVideoPage(current-2):renderYoutubeVideos(null,targetId,current-1));
  if(next)next.addEventListener("click",()=>serverMode?void loadYoutubeVideoPage(current):renderYoutubeVideos(null,targetId,current+1));
}
async function loadYoutubeVideoPage(page){
  const next=Math.max(0,Number(page)||0);
  try{
    const r=await api(`/api/sources/youtube/sources?limit=${YT_VIDEO_PAGE_SIZE}&offset=${next*YT_VIDEO_PAGE_SIZE}`);
    youtubeVideoCount=Number(r.video_count||0);youtubeVideoPage=Math.min(next,Math.max(0,Math.ceil(youtubeVideoCount/YT_VIDEO_PAGE_SIZE)-1));
    renderYoutubeVideos(r.videos||[],"yt-video-list",youtubeVideoPage+1,youtubeVideoCount);
  }catch(e){toast(e.message,true);}
}


let youtubeAlertSeen = new Set();
let youtubeAlertInitialised = false;
async function loadYoutubeAlerts(silent=false){
  const box=$("yt-system-alerts");if(!box)return;
  try{
    const payload=await api("/api/sources/youtube/alerts?include_acknowledged=false&limit=20");
    const alerts=Array.isArray(payload.alerts)?payload.alerts:[];
    if(!alerts.length){box.innerHTML="";return;}
    const fresh=alerts.filter(a=>a.id&&!youtubeAlertSeen.has(a.id));
    // First load paints existing alerts without treating old incidents as new notifications.
    const firstLoad=!youtubeAlertInitialised;
    alerts.forEach(a=>{if(a.id)youtubeAlertSeen.add(a.id);});
    youtubeAlertInitialised=true;
    box.innerHTML=`<div class="notice warning"><b>Peringatan sistem · ${alerts.length}</b>${alerts.map(a=>`<div class="src-alert-row"><div><strong>${esc(a.title||a.kind||"Peringatan")}</strong><p>${esc(a.message||"")}</p><small>${esc(a.created_at||"")}${a.repeat_count>1?` · ${esc(a.repeat_count)} kejadian`:""}</small></div><button class="mini" data-yt-alert-ack="${esc(a.id)}">Tandai dibaca</button></div>`).join("")}</div>`;
    box.querySelectorAll("[data-yt-alert-ack]").forEach(b=>b.addEventListener("click",async()=>{try{await api(`/api/sources/youtube/alerts/${encodeURIComponent(b.dataset.ytAlertAck)}/ack`,{method:"POST",body:"{}"});await loadYoutubeAlerts(true);}catch(e){toast(e.message,true);}}));
    if(!silent&&!firstLoad&&fresh.length)toast(`${fresh.length} peringatan baru: ${fresh[0].title||"periksa status sistem"}`,true);
  }catch(e){if(!silent)console.debug("Alert YouTube belum dapat dimuat",e);}
}

async function loadYoutubeManager(){
  try{
    const r=await api(`/api/sources/youtube/sources?limit=${YT_VIDEO_PAGE_SIZE}&offset=${youtubeVideoPage*YT_VIDEO_PAGE_SIZE}`);
    let decisionPayload={decisions:[],count:0};
    try{decisionPayload=await api("/api/sources/youtube/decisions?limit=12&offset=0");}catch(decisionError){console.debug("Riwayat keputusan belum tersedia",decisionError);}
    youtubeVideoCount=Number(r.video_count||0);
    const metadataJobs=Array.isArray(r.metadata_jobs)?r.metadata_jobs:[];
    const oneShotJobs=Array.isArray(r.one_shot_jobs)?r.one_shot_jobs:[];
    const jobsEl=$("yt-metadata-jobs");
    if(jobsEl){
      const pending=metadataJobs.filter(x=>["queued","processing"].includes(x.status));
      const failed=metadataJobs.filter(x=>x.status==="error");
      const oneShotLabels={queued_source_discovery:"Antrean metadata",source_discovery:"Discovery metadata",title_metadata_check:"Pemeriksaan judul & metadata",pending_identity_review:"Menunggu bukti identitas",awaiting_rights:"Menunggu konfirmasi hak/izin",downloading:"Sedang diunduh",queued_retry:"Menunggu retry",downloaded:"Terunduh · AI Analysis masuk antrean",already_archived:"Tercatat arsip · file perlu rekonsiliasi",file_missing:"File tidak ditemukan",rejected:"Ditolak",rejected_visual:"Ditolak · visual",rejected_metadata:"Ditolak · metadata",failed:"Gagal",needs_review:"Perlu pemeriksaan",waiting_live_archive:"Menunggu arsip live"};
      const oneShotRows=oneShotJobs.slice(0,8).map(job=>`<div class="src-job-row"><span><b>${esc(job.title||job.video_id||job.job_id)}</b><small>${esc(oneShotLabels[job.status]||job.stage||job.status)}${job.message?` · ${esc(job.message)}`:""}${job.downloaded_path?`<br>${esc(job.downloaded_path)}`:""}</small></span>${job.status==="awaiting_rights"?`<button class="mini" data-one-shot-authorize="${esc(job.job_id)}">Konfirmasi hak/izin</button>`:`<span class="tag ${job.status==="downloaded"?"green":["failed","needs_review","file_missing","rejected","rejected_visual","rejected_metadata"].includes(job.status)?"red":"amber"}">${esc(oneShotLabels[job.status]||job.status)}</span>`}</div>`).join("");
      const dc=r.download_status_counts||{};
      jobsEl.innerHTML=`<b>Inventaris & status unduhan</b><span>${pending.length?`${pending.length} sumber metadata berjalan`: `${youtubeVideoCount.toLocaleString("id-ID")} video terinventaris`} · ${dc.downloaded||0} terunduh · ${dc.archived||0} tercatat arsip · ${dc.queued||0} antrean · ${dc.downloading||0} mengunduh · ${dc.awaiting_rights||0} menunggu izin · ${dc.rejected||0} ditolak · ${dc.deleted||0} dihapus · ${dc.failed||0} gagal${dc.file_missing?` · ${dc.file_missing} file hilang`:""}</span><small>URL satu video dipantau terpisah dari sumber channel/Streams. Status unduhan direkonsiliasi dengan file fisik dan Media Library.</small>${failed.length?`<small>${failed.slice(0,3).map(x=>esc(x.error||x.stage||x.source_id)).join(" · ")}</small>`:""}${oneShotRows?`<div class="src-job-list"><b>Antrean URL langsung</b>${oneShotRows}</div>`:""}${decisionPayload.decisions?.length?`<div class="src-job-list"><b>Riwayat keputusan · ditolak / dihapus / terunduh</b>${decisionPayload.decisions.slice(0,8).map(d=>`<div class="src-job-row"><span><b>${esc(d.title||d.video_id)}</b><small>${esc(d.reason||"")} · ${esc(d.at||"")}</small></span><span class="tag ${d.status==="downloaded"?"green":d.status==="rejected"?"red":"gray"}">${esc(({downloaded:"Terunduh",rejected:"Ditolak",deleted_superseded:"Dihapus permanen",deleted_by_user:"Dihapus pengguna"}[d.status]||d.status))}</span></div>`).join("")}</div>`:""}`;
      jobsEl.dataset.pending=String(pending.length);
      jobsEl.dataset.failed=String(failed.length);
      jobsEl.querySelectorAll("[data-one-shot-authorize]").forEach(button=>button.addEventListener("click",async()=>{
        button.disabled=true;button.textContent="Menyimpan…";
        try{const result=await api(`/api/sources/youtube/report-video-jobs/${encodeURIComponent(button.dataset.oneShotAuthorize)}/authorize`,{method:"POST",body:"{}"});toast(result.message||"Konfirmasi hak/izin tersimpan.");await loadYoutubeManager();}
        catch(e){toast(e.message,true);button.disabled=false;button.textContent="Konfirmasi hak/izin";}
      }));
    }
    if(youtubeVideoPage*YT_VIDEO_PAGE_SIZE>=youtubeVideoCount&&youtubeVideoPage>0){
      youtubeVideoPage=Math.max(0,Math.ceil(youtubeVideoCount/YT_VIDEO_PAGE_SIZE)-1);
      const corrected=await api(`/api/sources/youtube/sources?limit=${YT_VIDEO_PAGE_SIZE}&offset=${youtubeVideoPage*YT_VIDEO_PAGE_SIZE}`);
      renderYoutubeVideos(corrected.videos||[],"yt-video-list",youtubeVideoPage+1,youtubeVideoCount);
    }else renderYoutubeVideos(r.videos||[],"yt-video-list",youtubeVideoPage+1,youtubeVideoCount);
    try{
      const h=await api("/api/sources/youtube/health");
      const runtimes=(h.javascript_runtimes||[]).join(", ")||"tidak ditemukan";
      const relays=(h.community_fallbacks||[]).join(" + ")||"tidak aktif";
      $("yt-connector-health").textContent=`Konektor: yt-dlp ${h.yt_dlp_version||"belum terpasang"} · JS runtime ${runtimes} · EJS ${((h.ejs_components_configured||[]).join(" + "))||"belum terkonfigurasi"} · InnerTube ${h.youtubei_bridge_ready?"siap":"belum dipasang"} · Relay metadata ${relays} · RSS Atom · tanpa API key. ${h.note||""}`;
    }catch(healthError){$("yt-connector-health").textContent=`Status konektor belum dapat diperiksa: ${healthError.message}`;}
    const el=$("yt-sources-list");
    if(!r.sources?.length){el.innerHTML='<div class="empty">Belum ada sumber terjadwal. Tambahkan URL playlist atau Streams/live; URL satu video tidak disimpan sebagai sumber permanen.</div>';}
    else{
      el.innerHTML=`<div class="table-scroll"><table><thead><tr><th>Sumber</th><th>Rentang tanggal</th><th>Mode</th><th>Jadwal & antrean</th><th>Terakhir diperiksa</th><th></th></tr></thead><tbody>${r.sources.map(x=>{const scopeLabels={video:"Satu video (one-shot)",channel:"Streams/live (kontainer)",playlist:"Playlist (kontainer)",streams:"Streams/live (kontainer)"};const sourceTitle=x.scope==="search"?`Cari: ${x.search_query||x.label||"kata kunci"}`:(x.label||x.source_url);const sourceDetail=x.scope==="search"?"Discovery publik tanpa API key":x.source_url;const lr=x.last_result||{};const origin=x.created_from_report?"Dari laporan WhatsApp":x.discovered_from_source_id?`Turunan ${x.discovered_from_source_id}`:"Ditambahkan manual";const reportHistory=(x.report_metadata_history||[]).length;const relatedCount=0;const reportLocation=x.report_metadata?.location||x.location_label||"";return `<tr><td><b>${esc(sourceTitle)}</b><div class="muted-cell">${esc(sourceDetail)}</div>${reportLocation?`<div class="muted-cell">Konteks laporan: ${esc(reportLocation)}</div>`:""}<span class="tag ${x.enabled?"green":"gray"}">${x.enabled?"Aktif":"Nonaktif"}</span><span class="tag ${x.report_imported||x.created_from_report?"blue":"gray"}">${esc(origin)}</span>${reportHistory?`<span class="tag gray">${reportHistory} histori laporan</span>`:""}${x.discover_channel_playlists&&!x.created_from_report?`<span class="tag blue">${x.channel_playlists_discovered?`${esc(x.channel_playlists_found||0)} playlist channel`:'Menemukan playlist channel'}</span>`:""}${x.has_authorized_media_mirror?'<span class="tag blue">Mirror media</span>':''}</td><td>${esc(x.date_from||"Semua riwayat")} s.d. ${esc(x.date_to||"terbaru")}</td><td>${esc(scopeLabels[x.scope]||x.scope||"Deteksi otomatis")}</td><td>Setiap ${esc(x.poll_interval_minutes||10)} menit<div class="muted-cell">Discovery: 100 posisi/siklus · unduhan critical-first lalu historis tertua · total histori tanpa batas · ${x.metadata_backfill_complete?"histori publik selesai":`cursor #${esc(x.metadata_backfill_next_index||1)} · ${esc(x.metadata_backfill_scanned_total||0)} posisi diperiksa · siklus ${esc(x.metadata_backfill_cycle||0)}`} · playlist/channel ${x.discover_channel_playlists?"ekspansi playlist opsional":"playlist hanya jika URL diberikan"} · antrean ${esc(lr.queued_for_next_cycle||0)} · unduh ${esc(x.max_downloads_per_run||25)}/siklus · target global ${esc(lr.global_hourly_completed||0)}/${esc(lr.global_hourly_target||25)} sukses/60 menit (tanpa ceiling) · jeda adaptif ${esc(x.download_delay_seconds??8)} dtk dasar</div></td><td>${esc(x.last_checked_at?new Date(x.last_checked_at).toLocaleString("id-ID"):("Belum diperiksa"))}<div class="muted-cell">${esc(x.last_error || (lr.discovery_engine?`Mesin: ${lr.discovery_engine} · ditemukan: ${lr.found||0} · diunduh: ${lr.downloaded||0} · gagal: ${lr.download_failures||0}`:""))}</div><div class="muted-cell">${x.metadata_status==="processing"||x.metadata_status==="queued"?`Metadata ${esc(x.metadata_status)} · ${esc(x.metadata_stage||"Menunggu")}`:x.metadata_status==="ready"?`Inventaris: ${esc(x.metadata_scanned||0)} posisi siklus ini · ${esc(x.metadata_found||0)} kandidat cocok · ${x.metadata_backfill_complete?`histori publik selesai (${esc(x.metadata_backfill_scanned_total||0)} posisi dalam ${esc(x.metadata_backfill_cycle||0)} siklus)`:x.metadata_backfill_blocked?"cursor dipertahankan; pagination perlu dipulihkan":`berlanjut dari posisi #${esc(x.metadata_backfill_next_index||1)} · total ${esc(x.metadata_backfill_scanned_total||0)} posisi · siklus ${esc(x.metadata_backfill_cycle||0)}`}` :x.metadata_status==="error"?`Metadata error: ${esc(x.metadata_error||"periksa log")}`:x.metadata_status==="needs_source_correction"?`<span class="tag amber">Perlu koreksi URL sumber</span> ${esc(x.metadata_error||"Periksa URL Streams/live atau playlist")}`:x.metadata_status==="empty"?"Metadata kosong / tidak ada hasil publik":""}${x.channel_playlists_discovery_status==="retry_pending"?`<div class="muted-cell">Tab Playlists belum dapat diambil; akan dicoba kembali.</div>`:""}<div class="muted-cell"><span class="tag gray">Identifikasi video: judul → metadata independen per item</span></div></div></td><td>${!x.rights_confirmed?`<button class="mini" data-yt-authorize="${esc(x.source_id)}">Konfirmasi hak/izin & antrekan unduhan</button> `:""}<button class="mini" data-yt-load="${esc(x.source_id)}">Gunakan pengaturan</button> <button class="mini" data-yt-run="${esc(x.source_id)}">Jalankan sekarang</button> <button class="mini" data-yt-full-rescan="${esc(x.source_id)}">Pindai ulang riwayat</button> <button class="mini" data-yt-toggle="${esc(x.source_id)}" data-enabled="${x.enabled?"true":"false"}">${x.enabled?"Jeda":"Aktifkan"}</button> <button class="mini danger" data-yt-delete="${esc(x.source_id)}">Hapus</button></td></tr>`}).join("")}</tbody></table></div>`;
      el.querySelectorAll("[data-yt-authorize]").forEach(b=>b.addEventListener("click",async()=>{
        if(!(await srcConfirm("Saya mengonfirmasi bahwa saya memiliki hak atas konten ini atau izin yang diperlukan untuk mengunduhnya. Kandidat yang tersedia akan dimasukkan ke antrean unduhan.",{title:"Konfirmasi hak/izin unduhan",confirmText:"Konfirmasi & antrekan"})))return;
        b.disabled=true;b.textContent="Menyimpan…";
        try{const result=await api(`/api/sources/youtube/sources/${encodeURIComponent(b.dataset.ytAuthorize)}/authorize-download`,{method:"POST",body:"{}"});await loadYoutubeManager();toast(result.message||"Antrean unduhan dilanjutkan.");}
        catch(e){toast(e.message,true);b.disabled=false;b.textContent="Konfirmasi hak/izin & antrekan unduhan";}
      }));
      el.querySelectorAll("[data-yt-run]").forEach(b=>b.addEventListener("click",async()=>{
        const old=b.textContent;b.disabled=true;b.setAttribute("aria-busy","true");b.textContent="Menjalankan…";
        try{const d=await api(`/api/sources/youtube/sources/${encodeURIComponent(b.dataset.ytRun)}/run`,{method:"POST",body:"{}"});await loadYoutubeManager();toast(d.metadata_queued?"Inventaris metadata berjalan; setiap video akan disaring dari judul saja.":`${d.found||0} video ditemukan · ${d.downloaded||0} file berhasil diunduh.`);}
        catch(e){toast(e.message,true);}finally{b.disabled=false;b.removeAttribute("aria-busy");b.textContent=old;}
      }));
      el.querySelectorAll("[data-yt-toggle]").forEach(b=>b.addEventListener("click",async()=>{
        const enabled=b.dataset.enabled!=="true";
        b.disabled=true;
        try{const d=await api(`/api/sources/youtube/sources/${encodeURIComponent(b.dataset.ytToggle)}/enabled`,{method:"PUT",body:JSON.stringify({enabled})});await loadYoutubeManager();toast(d.message||"Status sumber diperbarui.");}
        catch(e){toast(e.message,true);}finally{b.disabled=false;}
      }));
      el.querySelectorAll("[data-yt-full-rescan]").forEach(b=>b.addEventListener("click",async()=>{
        if(!(await srcConfirm("Pemindaian ulang memulai kembali cursor histori publik dari awal. Sistem membaca 100 posisi per siklus (minimal setiap 10 menit) tanpa batas total historis di aplikasi. Video lama tidak dihapus.",{title:"Mulai ulang discovery bertahap?",confirmText:"Pindai ulang"})))return;
        b.disabled=true;
        try{const d=await api(`/api/sources/youtube/sources/${encodeURIComponent(b.dataset.ytFullRescan)}/retry`,{method:"POST",body:JSON.stringify({full_history:true,retry_identification_visual:false})});await loadYoutubeManager();toast(d.message||"Backfill riwayat dijadwalkan.");}
        catch(e){toast(e.message,true);}finally{b.disabled=false;}
      }));
      el.querySelectorAll("[data-yt-load]").forEach(b=>b.addEventListener("click",()=>{
        const source=(r.sources||[]).find(x=>x.source_id===b.dataset.ytLoad);if(!source)return;
        $("yt-scope").value=source.scope||"auto";$("yt-source-url").value=source.source_url||"";$("yt-search-query").value=source.search_query||"";
        $("yt-label").value=source.label||"";$("yt-date-from").value=source.date_from||"";$("yt-date-to").value=source.date_to||"";
        $("yt-max-scan").value=100;$("yt-max-playlists").value=source.max_channel_playlists??1000;$("yt-drone-only").checked=!!source.metadata_drone_only;
        $("yt-drone-keywords").value=(source.drone_keywords||[]).join("\n");$("yt-node-keywords").value=(source.node_keywords||[]).join("\n");
        $("yt-require-node-match").checked=!!source.require_node_match;$("yt-include-live").checked=source.include_current_live!==false;
        $("yt-poll-interval").value=Math.max(10,source.poll_interval_minutes||10);$("yt-auto-process").checked=source.auto_process!==false;
        $("yt-metadata-screening").checked=source.metadata_screening_enabled!==false;$("yt-max-downloads").value=source.max_downloads_per_run||25;
        $("yt-download-delay").value=source.download_delay_seconds||8;$("yt-download-quality").value=source.download_quality??1080;
        $("yt-rights-confirmed").checked=source.rights_confirmed!==false;$("yt-auto-download").checked=$("yt-rights-confirmed").checked;$("yt-auto-download-mirror").checked=!!source.auto_download_authorized_media;
        $("yt-media-max").value=Number(source.media_max_mb||20480)===2048?20480:(source.media_max_mb||20480);$("yt-location-label").value=source.location_label||"";applyYoutubeScopeLimits();persistYoutubePreferences();
        document.querySelector("#tab-youtube .src-card")?.scrollIntoView({behavior:"smooth",block:"start"});toast("Pengaturan sumber dimuat ke formulir. Hak/izin dapat diperiksa sebelum menyimpan perubahan.");
      }));
      el.querySelectorAll("[data-yt-delete]").forEach(b=>b.addEventListener("click",async()=>{if(!(await srcConfirm("Hapus jadwal sumber ini? File yang sudah diunduh tidak ikut dihapus.",{title:"Hapus sumber terjadwal?",confirmText:"Hapus sumber",danger:true})))return;try{await api(`/api/sources/youtube/sources/${encodeURIComponent(b.dataset.ytDelete)}`,{method:"DELETE"});await loadYoutubeManager();toast("Jadwal sumber dihapus.");}catch(e){toast(e.message,true);}}));
    }
    try{const ms=await api("/api/sources/monitor/status");const y=ms.youtube_selected_sources||{};$("yt-monitor-status").textContent=`Worker yt-dlp · Terakhir aktif: ${y.last_success_at?new Date(y.last_success_at).toLocaleString("id-ID"):"belum ada"} · Sumber diperiksa: ${y.last_result?.checked??0} · Dilewati karena belum jatuh tempo: ${y.last_result?.skipped??0} · Status: ${y.last_error||"normal"}`;}catch{}
    await loadYoutubeAlerts(false);
  }catch(e){$("yt-sources-list").innerHTML=`<div class="empty">${esc(e.message)}</div>`;}
}
async function resolveYoutubeChannel(){
  const name=$("yt-channel-name").value.trim();
  if(name.length<2){toast("Masukkan setidaknya dua karakter nama channel.",true);return;}
  setBusy("yt-resolve-channel",true,"Mencari channel…");
  try{
    const data=await api("/api/sources/youtube/resolve-channel",{method:"POST",body:JSON.stringify({name})});
    const box=$("yt-channel-choices");
    box.hidden=false;
    if(!data.choices?.length){box.innerHTML='<div class="empty">Tidak ada channel yang cocok. Coba nama yang lebih spesifik atau tempel URL/handle channel langsung.</div>';return;}
    box.innerHTML=`<div><b>Hasil pencarian untuk “${esc(name)}”</b><p class="hint">Periksa nama dan deskripsi. Pilih channel yang benar; jangan memilih hanya berdasarkan kemiripan nama.</p></div><div class="channel-choice-list">${data.choices.map(c=>`<div class="channel-choice"><div>${c.thumbnail_url?`<img src="${esc(c.thumbnail_url)}" alt="" width="56" height="56" loading="lazy" />`:''}</div><div class="channel-choice-info"><b>${esc(c.title||"Channel tanpa nama")}</b><div class="muted-cell">${esc(c.channel_id)}</div><p>${esc(c.description||("Contoh video: "+(c.sample_video_title||"Belum tersedia")))}</p><a target="_blank" rel="noopener" href="${esc(c.channel_url)}">Buka channel</a><div class="button-row"><button class="mini" data-yt-use-streams="${esc(c.channel_url)}">Pantau Streams / arsip live</button></div></div></div>`).join("")}</div><p class="hint">${esc(data.note||"")}</p>`;
    box.querySelectorAll("[data-yt-use-streams]").forEach(b=>b.addEventListener("click",()=>{
      $("yt-source-url").value=b.dataset.ytUseStreams+"/streams";$("yt-scope").value="streams";$("yt-label").value=$("yt-label").value||`${name} — Streams`;box.hidden=true;toast("Streams dipilih. Rentang tanggal opsional; kosongkan untuk menelusuri seluruh arsip publik.");
    }));
    toast(`${data.choices.length} kandidat channel ditemukan. Pilih yang sesuai.`);
  }catch(e){toast(e.message,true);}finally{setBusy("yt-resolve-channel",false);}
}

function policyAccepted(){if($("yt-policy-consent").checked)return true;toast("Centang persetujuan kebijakan dan ketentuan YouTube terlebih dahulu.",true);return false;}
async function discoverYoutube(){
  if(!policyAccepted())return;
  applyYoutubeScopeLimits();
  const body={...youtubeQueryBody(),enabled:$("yt-monitor-enabled").checked,
    poll_interval_minutes:Number($("yt-poll-interval").value||10),
    auto_download_youtube:$("yt-rights-confirmed").checked,
    auto_download_authorized_media:$("yt-auto-download-mirror").checked,
    download_quality:Number($("yt-download-quality").value??1080),
    rights_confirmed:$("yt-rights-confirmed").checked,
    media_url_template:$("yt-media-template").value.trim(),
    trusted_media_hosts:$("yt-media-hosts").value.split(",").map(x=>x.trim()).filter(Boolean),
    media_max_mb:Number($("yt-media-max").value||20480),
    auto_process:$("yt-auto-process").checked,metadata_screening_enabled:$("yt-metadata-screening").checked,
    location_label:$("yt-location-label").value.trim(),
    max_downloads_per_run:Math.min(100,Math.max(1,Number($("yt-max-downloads").value||25))),
    target_downloads_per_hour:Math.min(100,Math.max(25,Number($("yt-target-hourly-downloads").value||25))),
    download_delay_seconds:Math.max(5,Number($("yt-download-delay").value||8))};
  if(body.scope==="search" ? (!body.search_query && !body.node_keywords.length) : !body.source_url){toast(body.scope==="search"?"Masukkan kata kunci pencarian atau minimal satu nama simpul.":"Masukkan URL video, channel, playlist, atau Streams.",true);return;}
  if((body.auto_download_youtube||body.auto_download_authorized_media)&&!body.rights_confirmed){toast("Unduhan ditahan karena kotak hak/izin tidak dicentang. Discovery metadata tetap berjalan; centang kembali untuk mengaktifkan unduhan otomatis.",true);body.auto_download_youtube=false;body.auto_download_authorized_media=false;}
  setBusy("discover-youtube",true,"Menyimpan sumber dan menelusuri metadata…");
  try{
    const source=await api("/api/sources/youtube/sources",{method:"POST",body:JSON.stringify(body)});
    if(source.one_shot_queued){
      $("yt-discovery-summary").hidden=false;
      $("yt-discovery-summary").textContent=source.message||"Video tunggal masuk antrean pemrosesan.";
      toast("Video tunggal masuk antrean pemrosesan.");
      await loadYoutubeManager();
      return;
    }
    const d=source.metadata_queued_now
      ? {metadata_queued:true,scope:source.scope,found:0,downloaded:0,queued_for_next_cycle:0}
      : await api(`/api/sources/youtube/sources/${encodeURIComponent(source.source_id)}/run`,{method:"POST",body:"{}"});
    if(d.items)renderYoutubeVideos(d.items,"yt-discovery-results");
    $("yt-discovery-summary").hidden=false;
    $("yt-discovery-summary").textContent=`Sumber tersimpan: ${source.label||source.source_url||source.search_query}
Jenis sumber: ${d.scope||source.scope}
Inventaris metadata: ${d.metadata_queued?"dijadwalkan di background":`${d.scanned??0} item dipindai`}
Seleksi: setiap video dinilai secara terpisah berdasarkan judul video, metadata, konteks laporan, LLM lokal bila tersedia, dan bukti visual bila diperlukan. Nama channel/playlist tidak menjadi gerbang relevansi.
Video cocok: ${d.found??0}
File berhasil diunduh: ${d.downloaded??0}
Mesin discovery: ${d.discovery_engine||"yt-dlp"}
${(d.warnings||[]).join("\n")}
${d.note||""}`;
    await loadYoutubeManager();
    toast(d.metadata_queued?"Sumber tersimpan dan masuk antrean discovery per-video.":`${d.found||0} video ditemukan · sumber masuk jadwal otomatis${d.downloaded?` · ${d.downloaded} file terunduh`:""}.`);
  }catch(e){toast(e.message,true);}finally{setBusy("discover-youtube",false);}
}
async function saveYoutubeSource(runNow=false){
  if(!policyAccepted())return;
  applyYoutubeScopeLimits();
  const body={...youtubeQueryBody(),enabled:$("yt-monitor-enabled").checked,
    poll_interval_minutes:Number($("yt-poll-interval").value||10),
    auto_download_youtube:$("yt-rights-confirmed").checked,
    auto_download_authorized_media:$("yt-auto-download-mirror").checked,
    download_quality:Number($("yt-download-quality").value??1080),
    rights_confirmed:$("yt-rights-confirmed").checked,
    media_url_template:$("yt-media-template").value.trim(),
    trusted_media_hosts:$("yt-media-hosts").value.split(",").map(x=>x.trim()).filter(Boolean),
    media_max_mb:Number($("yt-media-max").value||20480),
    auto_process:$("yt-auto-process").checked,metadata_screening_enabled:$("yt-metadata-screening").checked,
    location_label:$("yt-location-label").value.trim(),
    max_downloads_per_run:Math.min(100,Math.max(1,Number($("yt-max-downloads").value||25))),
    target_downloads_per_hour:Math.min(100,Math.max(25,Number($("yt-target-hourly-downloads").value||25))),
    download_delay_seconds:Math.max(5,Number($("yt-download-delay").value||8))};
  if(body.scope==="search" ? (!body.search_query && !body.node_keywords.length) : !body.source_url){toast(body.scope==="search"?"Masukkan kata kunci pencarian atau minimal satu nama simpul.":"Masukkan URL sumber terlebih dahulu.",true);return;}
    setBusy(runNow?"save-run-youtube-source":"save-youtube-source",true,"Menyimpan sumber atau mengantrekan video…");
  try{const source=await api("/api/sources/youtube/sources",{method:"POST",body:JSON.stringify(body)});
    if(source.one_shot_queued){$("yt-discovery-summary").hidden=false;$("yt-discovery-summary").textContent=source.message||"Video tunggal masuk antrean identifikasi, unduhan berizin, validasi media, dan analisis AI.";toast("Video tunggal masuk antrean pemrosesan.");await loadYoutubeManager();return;}
    toast(`Jadwal sumber tersimpan${source.metadata_queued_now?" · inventaris metadata diantrekan":""}.`);
    if(runNow&&!source.metadata_queued_now){const d=await api(`/api/sources/youtube/sources/${encodeURIComponent(source.source_id)}/run`,{method:"POST",body:"{}"});renderYoutubeVideos(d.items||[]);toast(`${d.found||0} metadata ditemukan · ${d.downloaded||0} file berhasil diunduh.`);}
    await loadYoutubeManager();
  }catch(e){toast(e.message,true);}finally{setBusy(runNow?"save-run-youtube-source":"save-youtube-source",false);}
}
async function loadCloudSourceJobs(){
  try{
    const data=await api("/api/sources/cloud/jobs?limit=30");
    const jobs=data.jobs||[];const box=$("cloud-source-jobs");
    if(!jobs.length){box.innerHTML='<div class="empty">Belum ada impor cloud.</div>';return;}
    box.innerHTML=`<div class="table-scroll"><table><thead><tr><th>Waktu</th><th>Provider</th><th>Status</th><th>Progres</th><th>Hasil</th></tr></thead><tbody>${jobs.map(j=>`<tr><td>${esc(j.created_at||"—")}</td><td>${esc(j.provider||"—")}<div class="muted-cell">${esc(j.source_host||"")}</div></td><td><span class="tag ${j.status==="completed"?"green":j.status==="failed"?"red":j.status==="completed_with_warnings"?"yellow":"blue"}">${esc(j.status||"queued")}</span><div class="muted-cell">${esc(j.stage||"")}</div>${j.error?`<div class="muted-cell">${esc(j.error)}</div>`:""}</td><td>${Number(j.progress||0)}%<div class="muted-cell">${esc(j.downloaded_files||0)} / ${esc(j.listed_files||j.file_count||"?")}</div></td><td>${j.file_count!=null?`${esc(j.registered_video_count||0)} video · ${esc(j.document_count||0)} dokumen · ${esc(j.youtube_url_count||0)} URL YouTube`:"Menunggu hasil"}${j.errors?.length?`<div class="muted-cell">${j.errors.slice(0,2).map(esc).join("; ")}</div>`:""}</td></tr>`).join("")}</tbody></table></div>`;
  }catch(e){$("cloud-source-jobs").innerHTML=`<div class="empty">${esc(e.message)}</div>`;}
}
async function importCloudSource(){
  const url=$("cloud-source-url").value.trim();
  if(!url){toast("Tempel URL Google Drive atau SharePoint terlebih dahulu.",true);return;}
  if(!$("cloud-source-rights").checked){toast("Konfirmasi akses dan izin pemrosesan diperlukan.",true);return;}
  setBusy("cloud-source-submit",true,"Memasukkan folder ke antrean…");
  try{
    const data=await api("/api/sources/cloud/import",{method:"POST",body:JSON.stringify({url,rights_confirmed:true,max_files:Math.min(5000,Math.max(1,Number($("cloud-source-max-files").value||1000))),max_total_gb:Math.min(200,Math.max(20,Number($("cloud-source-max-gb").value||200)))})});
    const box=$("cloud-source-result");box.hidden=false;box.textContent=`Job ${data.job_id} masuk antrean. Provider: ${data.provider}. ${data.message||""}`;
    await loadCloudSourceJobs();toast("Impor cloud masuk antrean.");
  }catch(e){toast(e.message,true);}finally{setBusy("cloud-source-submit",false);}
}


async function loadPending(){try{const rows=await api("/api/sources/institution/pending");const el=$("institution-pending");if(!rows.length){el.innerHTML='<div class="empty">Belum ada data API instansi yang masuk.</div>';return;}el.innerHTML=`<div class="table-scroll"><table><thead><tr><th>Tanggal / Jam</th><th>Lokasi</th><th>Lalin</th><th>URL</th><th>Status</th></tr></thead><tbody>${rows.map(r=>`<tr><td>${esc(r.date||"—")}<div class="muted-cell">${esc(r.time||"")}</div></td><td>${esc(r.location||"—")}</td><td>${esc(r.traffic||"—")}</td><td>${r.video_url?`<a target="_blank" rel="noopener" href="${esc(r.video_url)}">Buka sumber</a>`:"—"}</td><td><span class="tag ${r.status==="downloaded_ready_for_trimmer"?"green":r.status==="download_failed"||r.status==="download_blocked"||r.status==="blocked_host"?"red":"gray"}">${esc(r.status||"pending_review")}</span>${r.downloaded_path?`<div class="muted-cell">${esc(r.downloaded_path)}</div>`:""}${r.message?`<div class="muted-cell">${esc(r.message)}</div>`:""}</td></tr>`).join("")}</tbody></table></div>`;}catch(e){$("institution-pending").innerHTML=`<div class="empty">${esc(e.message)}</div>`;}}

// Poll runtime independently of unsaved form values. Track deliberate clears too.
const strategyDirty = new Map();
let strategyEditRevision=0, strategyRequest=0, strategyApplied=0, strategySaving=false, strategyAction=null, strategyReader=false, strategyCanDisconnect=false, strategyMaxHistoricalDays=366;
const strategyFields=[["st-host","host"],["st-port","port"],["st-database","database"],["st-username","username"],["st-sslmode","sslmode"],["st-days","days"],["st-date-from","date_from"],["st-date-to","date_to"],["st-allow-unencrypted","allow_unencrypted"],["st-enabled","enabled"],["st-rights-confirmed","rights_confirmed"]];
function strategyDraftChanged(id){strategyDirty.set(id,++strategyEditRevision);$("st-draft").textContent="Perubahan belum disimpan. Refresh status tidak menghapus draft.";}
function strategyDate(raw){
  const text=String(raw||"").trim(); if(!text)return "";
  let m=/^(\d{4})-(\d{2})-(\d{2})$/.exec(text); let y,mo,d;
  if(m){[,y,mo,d]=m;}else{m=/^(\d{2})\/(\d{2})\/(\d{4})$/.exec(text);if(!m)throw new Error("Tanggal harus dd/mm/yyyy atau yyyy-mm-dd.");[,d,mo,y]=m;}
  const iso=`${y}-${mo}-${d}`, parsed=new Date(iso+"T00:00:00Z");
  if(!Number.isFinite(parsed.getTime())||parsed.toISOString().slice(0,10)!==iso||Number(y)<2000||Number(y)>2050)throw new Error("Tanggal kalender harus berada pada rentang 2000–2050.");
  return iso;
}
function strategyDateRange(from,to,maxDays=366){
  const start=strategyDate(from), end=strategyDate(to);
  if(!start&&!end)return {date_from:"",date_to:"",days:null};
  if(!start||!end)throw new Error("Isi kedua tanggal historis, atau kosongkan keduanya untuk rolling.");
  const days=(Date.parse(end+"T00:00:00Z")-Date.parse(start+"T00:00:00Z"))/86400000+1;
  if(days<1)throw new Error("Tanggal akhir historis tidak boleh sebelum tanggal mulai.");
  if(days>maxDays)throw new Error(`Rentang historis maksimal ${maxDays} hari inklusif per permintaan.`);
  return {date_from:start,date_to:end,days};
}
function updateStrategyDateHelp(){
  const el=$("st-date-help");
  try{const r=strategyDateRange($("st-date-from").value,$("st-date-to").value,strategyMaxHistoricalDays);el.textContent=r.days?`Periode historis: ${r.days} hari inklusif (maksimum ${strategyMaxHistoricalDays}). Rolling diabaikan selama tanggal historis terisi.`:`Mode rolling aktif: 7 hari ke belakang + 7 hari ke depan. Isi kedua tanggal untuk historis (maksimum ${strategyMaxHistoricalDays} hari).`;}
  catch(e){el.textContent=e.message;}
}
function applyStrategyConfig(c){for(const [id,key] of strategyFields){const el=$(id);if(!el||strategyDirty.has(id)||document.activeElement===el||c[key]===undefined||c[key]===null)continue;if(el.type==="checkbox")el.checked=!!c[key];else if(el.value!==String(c[key]))el.value=String(c[key]);}}
async function loadStrategy(){
  const request=++strategyRequest;
  try{
    const d=await api("/api/v2/strategy/status");
    const c=d.config||{};
    if(request<strategyApplied)return d;
    strategyApplied=request;
    if(!strategySaving)applyStrategyConfig(c);
    $("st-interval").value="1 menit";
    $("st-password").placeholder=d.password_saved?"Tersimpan — kosongkan untuk memakai password lama":"Isi password pertama kali";
    const reader=!!d.reader; strategyReader=reader; strategyMaxHistoricalDays=Number(d.max_historical_days)||366; updateStrategyDateHelp();
    const state=!reader?"PC anggota · master dari koordinator":d.configuration_issue?"Konfigurasi perlu diperbaiki":d.operation_active?"Operasi sedang berlangsung":!d.password_saved?"Konfigurasi belum disimpan":!c.enabled?"Tersimpan · polling nonaktif":d.runtime?.ok===false?"Polling gagal · retry terjadwal":d.runtime?.ok?"Monitoring aktif":"Aktif · menunggu pemeriksaan";
    $("strategy-state").textContent=state;$("strategy-state").className=`tag ${reader&&(d.configuration_issue||d.runtime?.ok===false)?"red":c.enabled&&reader&&d.runtime?.ok?"green":"gray"}`;
    const issue=d.configuration_issue||(!d.runtime?.ok&&d.runtime?.reason?d.runtime:null);
    $("st-diagnostics").textContent=[`Backend Strategi: ${d.strategy_revision||"versi lama / belum teridentifikasi"}`,`Konfigurasi: ${d.configuration_issue?"perlu diperbaiki":d.password_saved?"tersimpan":"belum disimpan"}`,`Driver: ${d.driver?.available?"dapat dimuat":d.driver?.state||"belum diperiksa"} · Python ${d.driver?.python||"—"} · ${d.driver?.architecture||"—"} · ${d.driver?.failure_code||d.driver?.implementation||""} ${d.driver?.action||""}`,`Operasi: ${d.operation_active?"sedang berjalan":"siap"}`,issue?`Tahap: ${issue.stage||"—"} · Kode: ${issue.reason||"—"} · ${issue.message||"Periksa hasil operasi."}`:d.runtime?.ok?`Impor terakhir: ${d.runtime.rows||0} baris · metadata ditolak: ${d.runtime.invalid_metadata||0}`:"Gunakan Uji koneksi read-only sebelum impor."].join("\n");
    const last=d.last_success?new Date(d.last_success*1000).toLocaleString("id-ID"):"Belum ada";
    const next=Number(d.next_poll_seconds||0);
    $("st-runtime").textContent=`Koordinator: ${reader?"ya":"tidak"} · Driver: ${d.driver?.available?"tersedia":d.driver?.state||"belum diperiksa"} · Password tersimpan: ${d.password_saved?"ya":"tidak"}
Master lokasi aktif: ${d.master_count||0} · Revisi master: ${d.master_revision_count||0} · Revisi inbox: ${d.inbox_revision_count||0}
Sinkronisasi terakhir: ${last}
Pemeriksaan berikutnya: ${next>0?Math.ceil(next/60)+" menit":"segera / belum dijadwalkan"}
Inbox: ${JSON.stringify(d.inbox_counts||{})}
Status job: ${JSON.stringify(d.job_status_counts||{})}
Cursor PostgreSQL: ${JSON.stringify(d.cursor||{})}
Hasil polling: ${JSON.stringify(d.runtime||{},null,2)}`;
    const progress=d.progress||{};
    $("st-progress").innerHTML=[["Video unik terdaftar",progress.registered],["Unduhan berhasil",progress.downloaded],["Diproses",progress.processing],["Menunggu",progress.waiting],["Perlu review",progress.review],["Gagal / ditolak",progress.failed]].map(([k,v])=>`<div class="notice"><b>${esc(k)}</b><div>${v==null?"—":Number(v)}</div></div>`).join("")+`<div class="notice"><b>Unduhan tercatat: ${progress.download_percent==null?"—":Number(progress.download_percent)+"%"}</b><progress max="100" value="${Number(progress.download_percent)||0}" style="width:100%"></progress><small>Berdasarkan video unik inbox, bukan total record server atau validasi file.</small></div>`;
    const counts=Object.entries(d.inbox_counts||{});
    $("st-inbox-counts").innerHTML=counts.length?counts.map(([k,v])=>`<div class="notice"><b>${esc(k)}</b><div>${Number(v)||0} record</div></div>`).join(""):'<div class="empty">Inbox masih kosong.</div>';
    const rows=d.recent||[];
    $("st-recent").innerHTML=rows.length?`<div class="table-scroll"><table><thead><tr><th>Tanggal / waktu</th><th>Lokasi</th><th>Video ID / nama standar</th><th>Inbox</th><th>Parser / downloader</th><th>Tahap terakhir</th><th>File sumber</th><th>Trimmer</th><th>Ekspor</th></tr></thead><tbody>${rows.map(r=>{const tr=r.trimmer_pipeline||{};const trStatus=tr.trimmer_status||tr.status||"menunggu";const trTone=["review","done","completed","exported"].includes(trStatus)?"green":["failed","status_unavailable"].includes(trStatus)?"red":"gray";const exStatus=r.export_status||"belum diekspor";return `<tr><td>${esc(r.event?.date||"—")}<div class="muted-cell">${esc(r.event?.time||"")} ${esc(r.event?.timezone||"")}</div></td><td>${esc(r.event?.location||"—")}</td><td>${esc(r.video_id||"—")}<div class="muted-cell">${esc(r.naming?.standard_filename||"Menunggu normalisasi")}</div><div class="muted-cell">${esc(r.naming?.canonical_title||"")}</div></td><td>${esc(r.state||"—")}</td><td><span class="tag ${r.pipeline_status==="downloaded"?"green":r.pipeline_status==="failed"?"red":"gray"}">${esc(r.pipeline_status||"menunggu worker")}</span></td><td>${esc(r.pipeline_stage||"Job tersimpan; menunggu parser per-video")}</td><td>${r.downloaded_path?`<div class="muted-cell">${esc(r.downloaded_path)}</div>`:"—"}</td><td><span class="tag ${trTone}">${esc(trStatus)}</span>${tr.trimmer_stage?`<div class="muted-cell">${esc(tr.trimmer_stage)}</div>`:""}${tr.batch_item_id?`<div class="muted-cell">Batch item #${esc(tr.batch_item_id)}</div>`:""}</td><td><span class="tag ${r.export_status==="done"?"green":r.export_status==="failed"?"red":"gray"}">${esc(exStatus)}</span>${r.export_path?`<div class="muted-cell">${esc(r.export_path)}</div>`:""}</td></tr>`;}).join("")}</tbody></table></div>`:'<div class="empty">Belum ada data impor.</div>';
    for(const id of ["st-test","st-save","st-sync","st-driver"])$(id).disabled=!reader||!!strategyAction;
    strategyCanDisconnect=!!(d.password_saved||c.enabled);$("st-disconnect").disabled=!!strategyAction||!strategyCanDisconnect;
    return d;
  }catch(e){$("strategy-state").textContent="Backend belum terhubung";$("strategy-state").className="tag gray";$("st-runtime").textContent=e.message;throw e;}
}
function strategyConfig(){const range=strategyDateRange($("st-date-from").value,$("st-date-to").value,strategyMaxHistoricalDays);return {host:$("st-host").value.trim(),port:Number($("st-port").value||5432),database:$("st-database").value.trim(),username:$("st-username").value.trim(),password:$("st-password").value,sslmode:$("st-sslmode").value,allow_unencrypted:$("st-allow-unencrypted").checked,interval:60,days:Number($("st-days").value||7),date_from:range.date_from,date_to:range.date_to,enabled:$("st-enabled").checked,rights_confirmed:$("st-rights-confirmed").checked};}
async function runStrategyAction(id,endpoint,bodyFactory,label){
  if(strategyAction)return;
  if(id==="st-sync"&&strategyDirty.size){toast("Simpan konfigurasi dahulu agar pemeriksaan memakai tanggal yang baru.",true);return;}
  strategyAction=id;
  for(const action of ["st-test","st-save","st-sync","st-driver","st-disconnect"])$(action).disabled=true;
  const saving=id==="st-save", revision=strategyEditRevision; if(saving)strategySaving=true;
  setBusy(id,true,label||"Memproses…");
  const output=$("st-result");output.hidden=false;output.textContent=label||"Memproses…";
  try{
    const result=await api(endpoint,{method:"POST",body:JSON.stringify(bodyFactory?bodyFactory():{})});
    output.textContent=JSON.stringify(result,null,2);
    if(result.ok===false){toast(result.message||`Operasi gagal: ${result.reason||"unknown"}`,true);return;}
    if(saving&&result.saved===true){
      for(const [field,rev] of strategyDirty)if(rev<=revision)strategyDirty.delete(field);
      if(!strategyDirty.has("st-password"))$("st-password").value="";
      $("st-draft").textContent=strategyDirty.size?"Masih ada perubahan baru yang belum disimpan.":"Konfigurasi tersimpan secara lokal.";
      strategyApplied=++strategyRequest;strategySaving=false;
    }
    // An operation may succeed while the subsequent status refresh fails.
    // Never replace its result with an unrelated refresh failure.
    try{await loadStrategy();}catch(_){output.textContent+="\nStatus terbaru belum dapat dimuat. Gunakan refresh status.";}
    if(id==="st-sync"){try{await api("/api/v2/youtube/report-video-jobs?limit=50");}catch(_){}}
    const summary=id==="st-sync"?`Sinkronisasi selesai · ${Number(result.scheduled_jobs||0)} job diteruskan · ${Number(result.invalid_metadata||0)} metadata ditolak.`:id==="st-driver"?(result.state==="available"?"Driver dapat dimuat.":"Instalasi driver berjalan. Periksa status sebelum uji koneksi."):result.message||"Operasi PostgreSQL Strategi selesai.";
    toast(summary);
  }catch(e){toast(e.message,true);output.textContent=(e.code?`${e.code}: `:"")+e.message;}
  finally{if(saving)strategySaving=false;strategyAction=null;setBusy(id,false);for(const action of ["st-test","st-save","st-sync","st-driver"])$(action).disabled=!strategyReader;
    $("st-disconnect").disabled=false;}
}

function bind(){
  for(const id of [...strategyFields.map(x=>x[0]),"st-password"]){const el=$(id);for(const event of ["input","change"])el.addEventListener(event,()=>{strategyDraftChanged(id);if(id==="st-date-from"||id==="st-date-to")updateStrategyDateHelp();});}
  const tabs=[...document.querySelectorAll(".src-tabs [role=tab]")];
  const activateTab=(name,focus=false)=>{if(!tabs.some(x=>x.dataset.tab===name))name="youtube";activeTab=name;tabs.forEach((x)=>{const selected=x.dataset.tab===name;x.classList.toggle("active",selected);x.setAttribute("aria-selected",String(selected));x.tabIndex=selected?0:-1;if(selected&&focus)x.focus();});document.querySelectorAll(".src-panel[role=tabpanel]").forEach(x=>{x.hidden=x.id!==`tab-${activeTab}`;});if(name==="strategy")void loadStrategy().catch(()=>{});};
  tabs.forEach((b)=>{b.addEventListener("click",()=>activateTab(b.dataset.tab));b.addEventListener("keydown",e=>{const i=tabs.indexOf(b);let next=null;if(e.key==="ArrowRight")next=(i+1)%tabs.length;else if(e.key==="ArrowLeft")next=(i-1+tabs.length)%tabs.length;else if(e.key==="Home")next=0;else if(e.key==="End")next=tabs.length-1;if(next!==null){e.preventDefault();activateTab(tabs[next].dataset.tab,true);}});});
  const requestedTab=new URLSearchParams(window.location.search).get("tab");if(requestedTab)activateTab(requestedTab);
  $("st-test").addEventListener("click",()=>runStrategyAction("st-test","/api/v2/strategy/test",strategyConfig,"Menguji koneksi…"));
  $("st-save").addEventListener("click",()=>runStrategyAction("st-save","/api/v2/strategy/configure",strategyConfig,"Menyimpan…"));
  $("st-sync").addEventListener("click",()=>runStrategyAction("st-sync","/api/v2/strategy/sync",null,"Memeriksa data baru…"));
  $("st-driver").addEventListener("click",()=>runStrategyAction("st-driver","/api/v2/strategy/driver",null,"Menyiapkan driver…"));
  $("st-disconnect").addEventListener("click",async()=>{
    if(strategyAction || document.querySelector("[data-dvp-dialog-backdrop]"))return;
    strategyAction="st-confirm-disconnect";
    const accepted=await srcConfirm("Putuskan koneksi PostgreSQL Strategi dan hapus password DPAPI lokal? Inbox, histori metadata, dan job yang sudah masuk antrean tetap dipertahankan.",{title:"Putuskan koneksi Strategi?",confirmText:"Putuskan koneksi",danger:true});
    if(!accepted){strategyAction=null;return;}
    strategyAction="st-disconnect";for(const id of ["st-test","st-save","st-sync","st-driver","st-disconnect"])$(id).disabled=true;
    setBusy("st-disconnect",true,"Memutus koneksi dan membersihkan kredensial…");const output=$("st-result");output.hidden=false;output.textContent="Memutus koneksi…";
    try{const result=await api("/api/v2/strategy/disconnect",{method:"POST",body:"{}"});output.textContent=JSON.stringify(result,null,2);strategyDirty.clear();$("st-password").value="";await loadStrategy();toast(result.message||"Koneksi Strategi diputus.");}
    catch(e){toast(e.message,true);output.textContent=e.message;}
    finally{strategyAction=null;setBusy("st-disconnect",false);for(const id of ["st-test","st-save","st-sync","st-driver"])$(id).disabled=!strategyReader;$("st-disconnect").disabled=!strategyCanDisconnect;}
  });
  $("st-refresh").addEventListener("click",()=>void loadStrategy().catch(e=>toast(e.message,true)));
  sourcePalette(document.documentElement.dataset.dvpPalette);$("src-palette").addEventListener("change",e=>{sourcePalette(e.target.value);try{localStorage.setItem('dvp-palette',e.target.value)}catch{}});
  for(const key of Object.keys(UI_APPEARANCE)){sourceAppearance(key,document.documentElement.dataset[key==='density'?'dvpDensity':'dvpMotionPreference']);$("src-"+key).addEventListener("change",e=>{sourceAppearance(key,e.target.value);try{localStorage.setItem("dvp-"+key,e.target.value);}catch{}});}
  $("theme-btn").addEventListener("click",()=>toggleTheme());
  $("yt-policy-consent").addEventListener("change",()=>{try{localStorage.setItem("dvp-youtube-policy-accepted",$("yt-policy-consent").checked?"true":"false");}catch{};toast($("yt-policy-consent").checked?"Persetujuan kebijakan disimpan pada browser ini.":"Persetujuan dicabut pada browser ini.");if($("yt-policy-consent").checked)void loadYoutubeManager();});
  $("discover-youtube").addEventListener("click",discoverYoutube);
  $("save-yt-node-keywords").addEventListener("click",async()=>{const node_keywords=$("yt-node-keywords").value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean);setBusy("save-yt-node-keywords",true,"Menyimpan simpul…");try{const d=await api("/api/sources/youtube/node-keywords",{method:"PUT",body:JSON.stringify({node_keywords})});$("yt-node-keywords").value=d.node_keywords.join("\n");toast(`${d.count} simpul/lokasi disimpan untuk seluruh pencarian.`);}catch(e){toast(e.message,true);}finally{setBusy("save-yt-node-keywords",false);}});
  $("yt-scope").addEventListener("change",applyYoutubeScopeLimits);
  $("yt-source-url").addEventListener("change",applyYoutubeScopeLimits);
  $("yt-clear-dates").addEventListener("click",()=>{$("yt-date-from").value="";$("yt-date-to").value="";toast("Filter tanggal dihapus. Discovery akan menelusuri seluruh riwayat yang tersedia.");});
  $("yt-last-30-days").addEventListener("click",()=>{const to=new Date();const from=new Date(to);from.setDate(from.getDate()-30);$("yt-date-from").value=localDateString(from);$("yt-date-to").value=localDateString(to);toast("Filter 30 hari terakhir diterapkan.");});
  $("run-due-youtube-sources").addEventListener("click",async()=>{if(!policyAccepted())return;setBusy("run-due-youtube-sources",true,"Menjalankan sumber yang jatuh tempo…");try{const d=await api("/api/sources/youtube/sources/run-due",{method:"POST",body:"{}"});await loadYoutubeManager();const failures=(d.errors||[]).length;toast(`${d.checked||0} sumber dijalankan · ${d.skipped||0} belum jatuh tempo · ${d.results?.reduce((n,x)=>n+(x.downloaded||0),0)||0} unduhan baru${failures?` · ${failures} gagal`:""}.`,failures>0);}catch(e){toast(e.message,true);}finally{setBusy("run-due-youtube-sources",false);}});
  $("yt-resolve-channel").addEventListener("click",resolveYoutubeChannel);
  $("yt-channel-name").addEventListener("keydown",e=>{if(e.key==="Enter")resolveYoutubeChannel();});
  $("clear-youtube-results").addEventListener("click",()=>{$("yt-discovery-results").innerHTML='<div class="empty">Hasil discovery dibersihkan.</div>';$("yt-discovery-summary").hidden=true;});
  $("save-youtube-source").addEventListener("click",()=>saveYoutubeSource(false));
  $("save-run-youtube-source").addEventListener("click",()=>saveYoutubeSource(true));
  $("refresh-youtube-sources").addEventListener("click",loadYoutubeManager);
  $("download-youtube-manager").addEventListener("click",()=>{
    if(!policyAccepted())return;
    const link=document.createElement("a");link.href="/api/sources/youtube/manager/export";link.download="drone-source-manager.json";document.body.appendChild(link);link.click();link.remove();
  });
  $("download-youtube-inventory").addEventListener("click",()=>{
    if(!policyAccepted())return;
    const link=document.createElement("a");link.href="/api/sources/youtube/videos/export";link.download="drone-video-inventory.csv";document.body.appendChild(link);link.click();link.remove();
  });
  $("clear-youtube-metadata").addEventListener("click",async()=>{if(!(await srcConfirm("Hapus seluruh metadata YouTube lokal yang tersimpan? Jadwal sumber tidak ikut dihapus.",{title:"Hapus metadata lokal?",confirmText:"Hapus metadata",danger:true})))return;try{const d=await api("/api/sources/youtube/videos",{method:"DELETE"});await loadYoutubeManager();toast(`${d.cleared} metadata dihapus.`);}catch(e){toast(e.message,true);}});
  const updateRights=()=>{$("yt-rights-confirmed").disabled=!$("yt-auto-download").checked&&!$("yt-auto-download-mirror").checked;persistYoutubePreferences();};
  ["yt-auto-download","yt-rights-confirmed","yt-auto-download-mirror","yt-auto-process","yt-metadata-screening","yt-monitor-enabled",
   "yt-poll-interval","yt-max-downloads","yt-target-hourly-downloads","yt-download-delay","yt-download-quality","yt-location-label","yt-media-max","yt-media-template","yt-media-hosts"]
    .forEach(id=>$(id).addEventListener("change",updateRights));updateRights();
  $("cloud-source-submit").addEventListener("click",importCloudSource);
  $("cloud-source-refresh").addEventListener("click",loadCloudSourceJobs);
  $("save-institution").addEventListener("click",async()=>{setBusy("save-institution",true);try{const body={enabled:$("inst-enabled").checked,name:$("inst-name").value,endpoint_url:$("inst-url").value,auth_type:$("inst-auth").value,allow_private_network:$("inst-private").checked,auth_header:$("inst-header").value,token:$("inst-token").value,items_path:$("inst-items-path").value,poll_interval_minutes:Number($("inst-interval").value),auto_download_direct_media:$("inst-auto-download").checked,trusted_media_hosts:$("inst-media-hosts").value.split(",").map(x=>x.trim()).filter(Boolean),media_max_mb:Number($("inst-media-max").value||20480),max_items_per_poll:Math.min(10000,Math.max(1,Number($("inst-max-items").value||5000))),mapping:{date:$("map-date").value,time:$("map-time").value,location:$("map-location").value,traffic:$("map-traffic").value,video_url:$("map-video").value,description:$("map-description").value}};await api("/api/sources/institution",{method:"PUT",body:JSON.stringify(body)});$("inst-token").value="";await load();toast("Koneksi API instansi disimpan.");}catch(e){toast(e.message,true);}finally{setBusy("save-institution",false);}});
  $("test-institution").addEventListener("click",async()=>{setBusy("test-institution",true,"Menguji endpoint…");try{const d=await api("/api/sources/institution/test",{method:"POST",body:"{}"});$("inst-result").hidden=false;$("inst-result").textContent=`Berhasil · ${d.count} data ditemukan\nField respons: ${d.top_level_keys.join(", ")}\nContoh: ${JSON.stringify(d.sample.slice(0,2),null,2)}`;toast("API instansi dapat diakses.");}catch(e){toast(e.message,true);}finally{setBusy("test-institution",false);}});
  $("poll-institution").addEventListener("click",async()=>{setBusy("poll-institution",true,"Mengambil data…");try{const d=await api("/api/sources/institution/poll",{method:"POST",body:"{}"});await loadPending();toast(`${d.added} data baru masuk antrean review.`);}catch(e){toast(e.message,true);}finally{setBusy("poll-institution",false);}});
  $("clear-pending").addEventListener("click",async()=>{if(!(await srcConfirm("Bersihkan antrean data API instansi? Data antrean yang belum diproses akan dihapus.",{title:"Bersihkan antrean?",confirmText:"Bersihkan",danger:true})))return;try{await api("/api/sources/institution/pending",{method:"DELETE"});await loadPending();toast("Antrean dibersihkan.");}catch(e){toast(e.message,true);}});
  $("save-folders").addEventListener("click",async()=>{setBusy("save-folders",true);try{const body={root:$("folder-root").value,pattern:$("folder-pattern").value,subfolders:$("folder-subfolders").value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean)};await api("/api/sources/folder",{method:"PUT",body:JSON.stringify(body)});toast("Pengaturan folder disimpan untuk workspace baru.");}catch(e){toast(e.message,true);}finally{setBusy("save-folders",false);}});
  $("reset-folders").addEventListener("click",()=>{$("folder-root").value="";$("folder-pattern").value="Pemantauan_{day}_{date}_{location}";$("folder-subfolders").value=["00 Exports","01 Script Working Files","02 RAW","03 MUSIC","04 Graphics","06 SFX","07 Templates"].join("\n");});
}

layout();load();
// UI refresh is deliberately slower than the live worker. The backend continues
// polling/queueing while this page is minimized or the workstation is locked;
// focus/online restoration triggers one immediate, single-flight refresh.
let sourceRefreshInFlight=false,cloudJobsRefreshInFlight=false;
async function refreshActiveSourceTab(){
  if(sourceRefreshInFlight)return;
  sourceRefreshInFlight=true;
  try{if(activeTab==="youtube")await loadYoutubeManager();else if(activeTab==="strategy")await loadStrategy();}
  catch(_){/* next bounded refresh retries */}
  finally{sourceRefreshInFlight=false;}
}
async function refreshCloudSourceJobs(){
  if(cloudJobsRefreshInFlight)return;
  cloudJobsRefreshInFlight=true;
  try{await loadCloudSourceJobs();}
  catch(_){/* next bounded refresh retries */}
  finally{cloudJobsRefreshInFlight=false;}
}
let lastSourceRefreshAt=Date.now(),lastSourceForegroundAt=0;
const restoreSourceViews=(force=false)=>{
  const now=Date.now();
  if(force&&now-lastSourceForegroundAt<1500)return;
  if(!force&&now-lastSourceRefreshAt<60000)return;
  if(sourceRefreshInFlight&&cloudJobsRefreshInFlight)return;
  lastSourceRefreshAt=now;if(force)lastSourceForegroundAt=now;
  void refreshActiveSourceTab();void refreshCloudSourceJobs();
};
const restoreSourceForeground=()=>restoreSourceViews(true);
restoreSourceForeground();
setInterval(()=>restoreSourceViews(false),60000);
document.addEventListener("visibilitychange",restoreSourceForeground);
window.addEventListener("focus",restoreSourceForeground);
window.addEventListener("pageshow",restoreSourceForeground);
window.addEventListener("online",restoreSourceForeground);
