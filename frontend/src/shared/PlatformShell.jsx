import { useEffect, useRef, useState } from "react";
import { Activity, Menu, SunMoon, X } from "lucide-react";
import Sidebar from "./PlatformSidebar.jsx";
import { initTheme, toggleTheme, palettes, currentPalette, setPalette, appearanceOptions, currentAppearance, setAppearance } from "./theme.js";

export default function PlatformShell({
  activePlatform = "home",
  current = "__external__",
  title = "Workspace",
  health: suppliedHealth = null,
  backendOnline: suppliedBackendOnline,
  actions = null,
  contentMode = "default",
  children,
}) {
  const [palette,setPaletteValue]=useState(currentPalette);
  useEffect(()=>{const fn=()=>setPaletteValue(document.documentElement.dataset.dvpPalette||currentPalette());window.addEventListener('dvp-palette',fn);return()=>window.removeEventListener('dvp-palette',fn);},[]);
  const [appearance,setAppearanceState]=useState(()=>({density:currentAppearance('density'),motion:currentAppearance('motion')}));
  useEffect(()=>{const fn=()=>setAppearanceState({density:currentAppearance('density'),motion:currentAppearance('motion')});window.addEventListener('dvp-appearance',fn);return()=>window.removeEventListener('dvp-appearance',fn);},[]);
  const health = suppliedHealth;
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  const mobileMenuRef = useRef(null);

  useEffect(() => {
    initTheme({ floating: false, defaultTheme: "light" });
  }, []);

  useEffect(() => {
    if (!mobileNavOpen) return undefined;
    const previousOverflow = document.body.style.overflow;
    const sidebar = document.getElementById("platform-sidebar");
    document.body.style.overflow = "hidden";
    const focusable = () => sidebar ? Array.from(sidebar.querySelectorAll(
      'a[href], button:not([disabled]), [tabindex]:not([tabindex="-1"])'
    )).filter((element) => !element.closest('[aria-hidden="true"]') && getComputedStyle(element).visibility !== "hidden") : [];
    const focusFrame = window.requestAnimationFrame(() => focusable()[0]?.focus({ preventScroll: true }));
    const onKeyDown = (event) => {
      if (event.key === "Escape") { event.preventDefault(); setMobileNavOpen(false); return; }
      if (event.key !== "Tab") return;
      const items = focusable();
      if (!items.length) { event.preventDefault(); return; }
      const first = items[0];
      const last = items[items.length - 1];
      if (event.shiftKey && (document.activeElement === first || !sidebar?.contains(document.activeElement))) {
        event.preventDefault(); last.focus();
      } else if (!event.shiftKey && (document.activeElement === last || !sidebar?.contains(document.activeElement))) {
        event.preventDefault(); first.focus();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => {
      window.cancelAnimationFrame(focusFrame);
      document.removeEventListener("keydown", onKeyDown);
      document.body.style.overflow = previousOverflow;
    };
  }, [mobileNavOpen]);

  const mobileNavWasOpen = useRef(false);
  useEffect(() => {
    if (mobileNavWasOpen.current && !mobileNavOpen) mobileMenuRef.current?.focus({ preventScroll: true });
    mobileNavWasOpen.current = mobileNavOpen;
  }, [mobileNavOpen]);

  useEffect(() => {
    const onResize = () => { if (window.innerWidth > 900) setMobileNavOpen(false); };
    window.addEventListener("resize", onResize, { passive: true });
    return () => window.removeEventListener("resize", onResize);
  }, []);

  // Local API health is not polled by the shell. A failed request from one
  // module must never flip the whole application into a false "offline" state.
  const serviceLabel = suppliedBackendOnline === true ? "Layanan lokal aktif" : "Aplikasi lokal";
  const runtimeLabel = health?.mode === "cuda" ? "GPU · CUDA" : health?.mode === "cpu" ? "CPU aktif" : health?.mode === "initializing" ? "Runtime disiapkan" : "Runtime lokal";

  return (
    <div data-platform-module={activePlatform} className={`app dvp-platform-shell dvp-platform-shell-${contentMode} dvp-platform-module-${activePlatform}${mobileNavOpen ? " is-mobile-nav-open" : ""}`}>
      <button type="button" className="dvp-platform-nav-scrim" aria-label="Tutup navigasi" hidden={!mobileNavOpen} onClick={() => setMobileNavOpen(false)} />
      <Sidebar current={current} activePlatform={activePlatform} health={health} onNavigate={() => setMobileNavOpen(false)} />
      <div className="dvp-platform-main">
        <header className="dvp-platform-topbar">
          <button ref={mobileMenuRef} type="button" className="dvp-platform-mobile-menu dvp-platform-icon-button" aria-label={mobileNavOpen ? "Tutup navigasi" : "Buka navigasi"} aria-controls="platform-sidebar" aria-expanded={mobileNavOpen} onClick={() => setMobileNavOpen((open) => !open)} title={mobileNavOpen ? "Tutup navigasi" : "Buka navigasi"}>
            {mobileNavOpen ? <X size={18} /> : <Menu size={18} />}
          </button>
          <div className="dvp-platform-heading">
            <div className="dvp-platform-eyebrow">Drone Video Platform / Workspace</div>
            <h1>{title}</h1>
          </div>
          <div className="dvp-platform-topbar-actions">
            <span className="dvp-platform-status">
              <Activity size={14} />{serviceLabel}
            </span>
            <span className="dvp-platform-runtime"><Activity size={14} />{runtimeLabel}</span>
            <span className="dvp-platform-runtime dvp-platform-auto-refresh" title="Data modul diperbarui otomatis setiap lima menit">Auto 5 menit</span>
            {actions}
            <select className="dvp-palette-control" title="Palet aksen antarmuka" aria-label="Palet aksen antarmuka" value={palette} onChange={e=>setPalette(e.target.value)}>{palettes.map(([k,n])=><option key={k} value={k}>{n}</option>)}</select>
            {Object.entries(appearanceOptions).map(([key,options])=><select key={key} className="dvp-appearance-control" aria-label={key==='density'?'Kepadatan layout':'Intensitas animasi'} title={key==='density'?'Kepadatan layout':'Intensitas animasi'} value={appearance[key]} onChange={e=>{setAppearance(key,e.target.value);setAppearanceState(old=>({...old,[key]:e.target.value}));}}>{options.map(([k,n])=><option key={k} value={k}>{n}</option>)}</select>)}
            <button type="button" className="dvp-platform-icon-button" onClick={() => toggleTheme()} title="Ganti tema" aria-label="Ganti tema">
              <SunMoon size={16} />
            </button>
          </div>
        </header>
        <main className={`dvp-platform-content${contentMode === "full" ? " is-full" : ""}`} aria-label={`${title} workspace`}>
          <div className="dvp-platform-page-frame" data-platform-frame={activePlatform}>
            {children}
          </div>
        </main>
      </div>
    </div>
  );
}
