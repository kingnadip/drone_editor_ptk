import { useEffect, useMemo, useState } from "react";
import { Activity, ChevronDown, PanelLeftClose, PanelLeftOpen } from "lucide-react";

const NAV_ICON_SPRITE = "/assets/icons/platform-navigation.svg";
function PlatformNavIcon({ name }) {
  return <span className="admin-nav-icon" aria-hidden="true"><svg className="dvp-navigation-glyph" viewBox="0 0 24 24" width="19" height="19" focusable="false"><use href={`${NAV_ICON_SPRITE}#${name}`} /></svg></span>;
}

const COLLAPSED_KEY = "dvp-sidebar-collapsed";
const GROUPS_KEY = "dvp-sidebar-groups-v1";
const DEFAULT_GROUPS = Object.freeze({ workspace: true, production: true, intelligence: true, system: true });

const GROUPS = [
  {
    id: "workspace",
    label: "Workspace",
    items: [
      { to: "/", key: "", label: "Ringkasan Trimmer", icon: "dashboard", hint: "Ringkasan batch dan aktivitas editing" },
      { to: "/projects", key: "projects", label: "Proyek", icon: "folder", hint: "Kelola proyek video" },
      { to: "/batches", key: "batches", label: "Batch processing", icon: "layers", hint: "Antrean pemrosesan video" },
    ],
  },
  {
    id: "production",
    label: "Produksi video",
    items: [
      { to: "/templates", key: "templates", label: "Template pemantauan", icon: "clapperboard", hint: "Atur template pemantauan" },
      { to: "/review", key: "review", label: "Review & editing", icon: "clipboard-check", hint: "Periksa dan sunting hasil" },
      { to: "/exports", key: "exports", label: "Riwayat ekspor", icon: "file-output", hint: "Hasil ekspor dan unduhan" },
    ],
  },
  {
    id: "intelligence",
    label: "AI & model",
    items: [
      { to: "/models", key: "models", label: "AI Studio", icon: "brain", hint: "OpenCV, YOLO / ONNX, dan Ollama" },
      { to: "/intelligence", key: "intelligence", label: "Transport Intelligence", icon: "traffic-cone", hint: "Metadata pantauan, kalibrasi, dan analisis antrean" },
      { to: "/uaip", key: "uaip", label: "UAIP Control Plane", icon: "brain", hint: "Global jobs, model registry, dataset, dan resource manager Rev133" },
      { to: "/uaip-ops", key: "uaip-ops", label: "Maintenance 24/7", icon: "brain", hint: "Backup, disk guard dan status operasi" },
    ],
  },
  {
    id: "system",
    label: "Sistem",
    items: [
      { to: "/operations", key: "operations", label: "Pusat Operasi", icon: "gauge", hint: "Diagnostik sistem dan antrean pekerjaan" },
      { to: "/settings", key: "settings", label: "Pengaturan", icon: "settings", hint: "Konfigurasi aplikasi" },
    ],
  },
];

const EXTERNAL = [
  { key: "home", href: "/", label: "Dashboard", icon: "dashboard", hint: "Ringkasan Drone Video Platform" },
  { key: "sources", href: "/sources/", label: "Manajemen sumber", icon: "database", hint: "Inventaris video, channel, playlist, dan live" },
  { key: "analysis", href: "/analysis/", label: "AI Analysis", icon: "activity", hint: "Deteksi objek, pola, dan preview analisis otomatis" },
  { key: "trimmer", href: "/trimmer/", label: "AI Trimmer", icon: "scissors", hint: "Workspace editing dan pemotongan video" },
  { key: "downloader", href: "/downloader/", label: "Downloader", icon: "download", hint: "Parse laporan dan unduh video" },
  { key: "compiler", href: "/compiler/", label: "Video compiler", icon: "clapperboard", hint: "Gabungkan dan kompilasi video" },
];

function readCollapsed() {
  try { return localStorage.getItem(COLLAPSED_KEY) === "true"; }
  catch { return false; }
}

function readOpenGroups() {
  try {
    const saved = JSON.parse(localStorage.getItem(GROUPS_KEY) || "null");
    if (!saved || typeof saved !== "object" || Array.isArray(saved)) return { ...DEFAULT_GROUPS };
    return Object.fromEntries(Object.keys(DEFAULT_GROUPS).map((key) => [key, saved[key] !== false]));
  } catch { return { ...DEFAULT_GROUPS }; }
}

function persistPreference(key, value) {
  try { localStorage.setItem(key, value); } catch { /* Storage is optional; navigation remains usable. */ }
  window.dispatchEvent(new Event("dvp-sidebar-preferences-change"));
}

function BrandMark() {
  return (
    <div className="brand-logo" aria-hidden="true">
      <img src="/favicon.svg" alt="" width="32" height="32" />
    </div>
  );
}

function NavLink({ href, label, icon, active = false, collapsed = false, hint, onNavigate, navKey }) {
  const className = `nav-item admin-nav-item${active ? " active" : ""}`;
  return (
    <a
      href={href}
      className={className}
      data-nav-key={navKey}
      title={collapsed ? `${label} — ${hint || label}` : hint || label}
      aria-current={active ? "page" : undefined}
      onClick={onNavigate}
    >
      <PlatformNavIcon name={icon} />
      <span className="admin-nav-label">{label}</span>
    </a>
  );
}

export default function Sidebar({ current, health, activePlatform = "trimmer", onNavigate }) {
  const [collapsed, setCollapsed] = useState(readCollapsed);
  const activeGroup = useMemo(
    () => GROUPS.find((group) => group.items.some((item) => item.key === current))?.id || "workspace",
    [current],
  );
  const [openGroups, setOpenGroups] = useState(readOpenGroups);

  useEffect(() => {
    const syncPreferences = () => {
      setCollapsed(readCollapsed());
      setOpenGroups(readOpenGroups());
    };
    window.addEventListener("storage", syncPreferences);
    window.addEventListener("dvp-sidebar-preferences-change", syncPreferences);
    return () => {
      window.removeEventListener("storage", syncPreferences);
      window.removeEventListener("dvp-sidebar-preferences-change", syncPreferences);
    };
  }, []);

  useEffect(() => {
    setOpenGroups((old) => {
      if (old[activeGroup]) return old;
      const next = { ...old, [activeGroup]: true };
      persistPreference(GROUPS_KEY, JSON.stringify(next));
      return next;
    });
  }, [activeGroup]);

  function changeCollapsed(next) {
    setCollapsed(next);
    persistPreference(COLLAPSED_KEY, String(next));
  }

  function toggleGroup(id) {
    if (collapsed) {
      changeCollapsed(false);
      return;
    }
    setOpenGroups((old) => {
      const next = { ...old, [id]: !old[id] };
      persistPreference(GROUPS_KEY, JSON.stringify(next));
      return next;
    });
  }

  return (
    <aside id="platform-sidebar" className={`sidebar admin-sidebar${collapsed ? " sidebar-collapsed" : ""}`} aria-label="Navigasi utama">
      <div className="brand admin-brand">
        <BrandMark />
        <div className="brand-copy">
          <div className="brand-name">Drone Video Platform</div>
          <div className="brand-sub">Monitoring workspace</div>
        </div>
        <button
          type="button"
          className="sidebar-toggle admin-collapse-toggle"
          aria-label={collapsed ? "Perluas navigasi" : "Ciutkan navigasi"}
          aria-expanded={!collapsed}
          title={collapsed ? "Perluas navigasi" : "Ciutkan navigasi"}
          onClick={() => changeCollapsed(!collapsed)}
        >
          {collapsed ? <PanelLeftOpen size={17} /> : <PanelLeftClose size={17} />}
        </button>
      </div>

      <nav className="admin-sidebar-nav" aria-label="Menu platform">
        <div className="admin-nav-cluster">
          <div className="admin-nav-caption">Platform</div>
          {EXTERNAL.map((item) => (
            <NavLink key={item.href} {...item} navKey={item.key} collapsed={collapsed}
              active={activePlatform === item.key} onNavigate={onNavigate} />
          ))}
        </div>

        <div className="admin-nav-divider" />

        {GROUPS.map((group) => {
          const expanded = Boolean(openGroups[group.id]);
          const hasActive = activePlatform === "trimmer" && group.items.some((item) => item.key === current);
          return (
            <section className={`admin-nav-group${hasActive ? " has-active" : ""}${expanded ? " is-open" : ""}`} key={group.id}>
              <button
                type="button"
                className="admin-nav-group-toggle"
                onClick={() => toggleGroup(group.id)}
                aria-expanded={collapsed ? false : expanded}
                title={collapsed ? `${group.label} — perluas navigasi` : `Buka/tutup ${group.label}`}
              >
                <span className="admin-nav-group-label">{group.label}</span>
                <ChevronDown className="admin-group-chevron" size={14} aria-hidden="true" />
              </button>
              <div className="admin-nav-group-body" aria-hidden={!expanded && !collapsed}>
                <div className="admin-nav-group-inner">
                  {group.items.map((item) => (
                    <NavLink
                      key={item.to}
                      href={activePlatform === "trimmer" ? `#${item.to}` : `/trimmer/#${item.to}`}
                      {...item}
                      navKey={`trimmer-${item.key || "overview"}`}
                      collapsed={collapsed}
                      active={activePlatform === "trimmer" && current === item.key}
                      onNavigate={onNavigate}
                    />
                  ))}
                </div>
              </div>
            </section>
          );
        })}
      </nav>

      <div className="sidebar-foot admin-sidebar-foot">
        <div className="admin-health-line">
          <span className={`dot ${health ? (health.mode === "cuda" ? "dot-ok" : "dot-warn") : "dot-warn"}`} />
          <span className="admin-health-label">{health ? (health.mode === "cuda" ? "GPU aktif · CUDA" : health.mode === "initializing" ? "Runtime disiapkan" : "CPU aktif") : "Runtime lokal"}</span>
        </div>
        <div className="muted small admin-health-detail">
          <Activity size={12} />
          <span>{health ? `FFmpeg ${health.ffmpeg ? "tersedia" : health.ffmpeg === false ? "belum tersedia" : "sedang diperiksa"} · proses lokal` : "Layanan berjalan di localhost"}</span>
        </div>
      </div>
    </aside>
  );
}
