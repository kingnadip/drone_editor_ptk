import "./menu.css";
import { initTheme } from "../shared/theme.js";

initTheme({ floating: false, defaultTheme: "light" });
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const sidebar = $("app-sidebar");
const frame = $("app-frame");
const scrim = $("mobile-scrim");

function setCollapsed(collapsed) {
  sidebar?.classList.toggle("sidebar-collapsed", collapsed);
  const toggle = $("sidebar-toggle");
  toggle?.setAttribute("aria-expanded", String(!collapsed));
  toggle?.setAttribute("aria-label", collapsed ? "Perluas navigasi" : "Ciutkan navigasi");
  if (toggle) toggle.innerHTML = collapsed
    ? '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="2"/><path d="M9 3v18m5-12 3 3-3 3"/></svg>'
    : '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="2"/><path d="M9 3v18m8-6-3-3 3-3"/></svg>';
  try { localStorage.setItem("dvp-sidebar-collapsed", String(collapsed)); } catch { /* storage disabled */ }
}
function setMobileOpen(open) {
  if (!scrim || !frame || !sidebar) return;
  const toggle = $("mobile-menu");
  const wasOpen = frame.classList.contains("mobile-nav-open");
  if (wasOpen === open) return;
  frame.classList.toggle("mobile-nav-open", open);
  scrim.hidden = !open;
  toggle?.setAttribute("aria-expanded", String(open));
  toggle?.setAttribute("aria-label", open ? "Tutup navigasi" : "Buka navigasi");
  document.body.classList.toggle("dvp-nav-locked", open);
  if (open) {
    const firstLink = sidebar.querySelector("a[href]");
    window.requestAnimationFrame(() => firstLink?.focus({ preventScroll: true }));
  } else {
    toggle?.focus({ preventScroll: true });
  }
}
function toggleTheme() {
  const root = document.documentElement;
  const next = root.dataset.theme === "dark" ? "light" : "dark";
  root.dataset.theme = next;
  root.style.colorScheme = next;
  try { localStorage.setItem("dvp-theme", next); } catch { /* storage disabled */ }
}
function initNavigation() {
  try { setCollapsed(localStorage.getItem("dvp-sidebar-collapsed") === "true"); } catch { /* default expanded */ }
  $("sidebar-toggle")?.addEventListener("click", () => setCollapsed(!sidebar.classList.contains("sidebar-collapsed")));
  $("desktop-menu")?.addEventListener("click", () => setCollapsed(!sidebar.classList.contains("sidebar-collapsed")));
  $("mobile-menu")?.addEventListener("click", () => setMobileOpen(true));
  scrim?.addEventListener("click", () => setMobileOpen(false));
  $("theme-toggle")?.addEventListener("click", toggleTheme);
  window.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "b") {
      event.preventDefault();
      setCollapsed(!sidebar?.classList.contains("sidebar-collapsed"));
    }
    if (event.key === "Escape") setMobileOpen(false);
    if (event.key === "Tab" && frame?.classList.contains("mobile-nav-open")) {
      const items = Array.from(sidebar?.querySelectorAll('a[href], button:not([disabled]), [tabindex]:not([tabindex="-1"])') || [])
        .filter((element) => !element.closest('[aria-hidden="true"]') && getComputedStyle(element).visibility !== "hidden");
      if (!items.length) { event.preventDefault(); return; }
      const first = items[0], last = items[items.length - 1];
      if (event.shiftKey && (document.activeElement === first || !sidebar.contains(document.activeElement))) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && (document.activeElement === last || !sidebar.contains(document.activeElement))) { event.preventDefault(); first.focus(); }
    }
  });
  window.addEventListener("resize", () => { if (window.innerWidth > 900) setMobileOpen(false); }, { passive: true });
  const path = window.location.pathname;
  const active = path.startsWith("/sources") ? "sources" : path.startsWith("/downloader") ? "downloader" : path.startsWith("/analysis") ? "analysis" : path.startsWith("/trimmer") ? "trimmer" : path.startsWith("/compiler") ? "compiler" : "home";
  document.querySelectorAll("[data-nav]").forEach((link) => {
    const selected = link.dataset.nav === active;
    link.classList.toggle("active", selected);
    if (selected) { link.setAttribute("aria-current", "page"); const dot = document.createElement("span"); dot.className = "admin-nav-active-dot"; if (!link.querySelector(".admin-nav-active-dot")) link.append(dot); }
    else { link.removeAttribute("aria-current"); link.querySelector(".admin-nav-active-dot")?.remove(); }
  });
  document.querySelectorAll(".admin-sidebar-nav a").forEach((link) => link.addEventListener("click", () => setMobileOpen(false)));
  document.querySelectorAll(".admin-nav-group-toggle").forEach((button) => button.addEventListener("click", () => {
    const group = button.closest(".admin-nav-group");
    if (!group) return;
    group.classList.toggle("is-open");
    button.setAttribute("aria-expanded", String(group.classList.contains("is-open")));
  }));
}

async function getJson(url, options = {}) {
  const { timeoutMs = 8000, ...requestOptions } = options;
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(url, {
      cache: "no-store",
      ...requestOptions,
      signal: controller.signal,
      headers: { Accept: "application/json", ...(requestOptions.headers || {}) },
    });
    const raw = await response.text();
    let payload = null;
    try { payload = raw ? JSON.parse(raw) : null; }
    catch { payload = raw; }
    if (!response.ok) {
      const detail = payload && typeof payload === "object" ? payload.detail || payload.message : payload;
      throw new Error(detail ? String(detail) : `HTTP ${response.status}`);
    }
    if (payload == null || typeof payload !== "object") throw new Error(`Respons ${url} bukan JSON yang valid`);
    return payload;
  } catch (error) {
    if (error?.name === "AbortError") throw new Error(`Timeout saat menghubungi ${url}`);
    throw error;
  } finally {
    window.clearTimeout(timer);
  }
}

let latestSystemStatus = {
  checkedAt: null, core: null, downloader: null, inventory: null,
  analysis: null, intelligence: null, youtube: null, error: null,
};

function statusCard(label, value, detail = "", state = "neutral") {
  const card = document.createElement("div");
  card.className = "system-status-card";
  const caption = document.createElement("small"); caption.textContent = label;
  const heading = document.createElement("b"); heading.textContent = value;
  if (state === "ok") heading.style.color = "#16a36f";
  if (state === "error") heading.style.color = "#dc5260";
  if (state === "warn") heading.style.color = "#c18a28";
  const note = document.createElement("p"); note.textContent = detail;
  card.append(caption, heading);
  if (detail) card.append(note);
  return card;
}

function renderServiceStatus(key, state, value, detail) {
  const card = document.querySelector(`[data-service="${key}"]`);
  if (!card) return;
  const note = card.querySelector(".service-health-copy small");
  const badge = card.querySelector(".service-health-state");
  if (note) note.textContent = detail || "Status tidak tersedia";
  if (badge) {
    badge.className = `service-health-state is-${state}`;
    badge.textContent = value;
  }
  card.dataset.state = state;
}

function openSystemStatusDialog() {
  const status = latestSystemStatus;
  const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const backdrop = document.createElement("div");
  backdrop.className = "modal-backdrop";
  backdrop.dataset.dvpDialogBackdrop = "";
  const dialog = document.createElement("section");
  dialog.className = "modal modal-wide";
  dialog.id = "system-status-dialog";
  dialog.setAttribute("role", "dialog");
  dialog.setAttribute("aria-modal", "true");
  dialog.setAttribute("aria-labelledby", "system-status-title");
  dialog.tabIndex = -1;

  const head = document.createElement("header"); head.className = "modal-head";
  const title = document.createElement("h3"); title.id = "system-status-title"; title.textContent = "Status & Kesehatan Sistem";
  const close = document.createElement("button"); close.type = "button"; close.className = "btn-icon"; close.textContent = "×";
  close.setAttribute("aria-label", "Tutup dialog status");
  head.append(title, close);

  const body = document.createElement("div"); body.className = "modal-body";
  const grid = document.createElement("div"); grid.className = "system-status-grid";
  const core = status.core || {};
  const dl = status.downloader || {};
  const inventory = status.inventory || {};
  const analysis = status.analysis || {};
  const intel = status.intelligence || {};
  const youtube = status.youtube || {};
  const backendOnline = core.status === "ok";
  const ffmpegOk = !!(core.ffmpeg ?? dl.ffmpeg);
  const ytdlpOk = !!dl.yt_dlp_version;
  const startup = core.startup || {};
  const startupTasks = Object.values(startup.tasks || {});
  const startupDegraded = startupTasks.filter((task) => task?.state === "degraded").length;
  grid.append(
    statusCard("Platform API", backendOnline ? "Siap" : "Status tertunda", core.version ? `Versi ${core.version} · ${core.mode || "runtime belum diketahui"}` : "Menunggu pembaruan status layanan", backendOnline ? "ok" : "warn"),
    statusCard("Startup backend", startup.state || "Belum diketahui", `${startupTasks.filter((task) => task?.state === "ready").length} siap · ${startupDegraded} degraded`, startupDegraded ? "warn" : "ok"),
    statusCard("Downloader", dl.status === "ok" ? "API aktif" : "Tidak tersedia", `FFmpeg ${ffmpegOk ? "siap" : "belum terdeteksi"} · yt-dlp ${dl.yt_dlp_version || "belum terdeteksi"}`, dl.status === "ok" && ffmpegOk && ytdlpOk ? "ok" : dl.status === "ok" ? "warn" : "error"),
    statusCard("AI Analysis", analysis.module || "Tidak tersedia", analysis.worker?.running ? "Worker berjalan" : "API aktif · worker belum aktif", analysis.module ? "ok" : "error"),
    statusCard("Transport Intelligence", intel.api_ready ? "API aktif" : "Tidak tersedia", intel.detector_ready ? "Detektor neural siap" : (intel.message || "Fallback kualitas visual tersedia; detektor objek belum siap"), intel.api_ready && intel.detector_ready ? "ok" : intel.api_ready ? "warn" : "error"),
    statusCard("YouTube Source Connector", youtube.yt_dlp_version || "Connector merespons", `${(youtube.javascript_runtimes || []).join(", ") || "JavaScript runtime belum terdeteksi"} · bridge ${youtube.youtubei_bridge_ready ? "siap" : "tidak tersedia"}`, youtube.yt_dlp_version ? "ok" : "warn"),
    statusCard("Inventaris YouTube", inventory.video_count == null ? "Tidak tersedia" : Number(inventory.video_count).toLocaleString("id-ID"), `${(inventory.sources || []).length.toLocaleString("id-ID")} sumber tersimpan`, inventory.video_count == null ? "warn" : "ok"),
    statusCard("Pemeriksaan terakhir", status.checkedAt ? new Date(status.checkedAt).toLocaleString("id-ID") : "Belum diperiksa", "Status diperbarui otomatis."),
  );
  body.append(grid);
  const note = document.createElement("p"); note.className = "system-status-note";
  note.textContent = "Status API menunjukkan keterhubungan modul, bukan jaminan semua model telah selesai dimuat. Transport Intelligence tetap menyediakan fallback analisis gerak dan kualitas visual ketika detektor neural belum siap. Konektor YouTube dan layanan eksternal bisnis mengikuti ketersediaan jaringan masing-masing.";
  body.append(note);

  const foot = document.createElement("footer"); foot.className = "modal-foot";
  const refresh = document.createElement("button"); refresh.type = "button"; refresh.className = "modal-action secondary"; refresh.textContent = "Perbarui status";
  const done = document.createElement("button"); done.type = "button"; done.className = "modal-action primary"; done.textContent = "Tutup";
  foot.append(refresh, done);
  dialog.append(head, body, foot); backdrop.append(dialog); document.body.append(backdrop);

  let settled = false;
  const priorOverflow = document.body.style.overflow;
  const finish = () => {
    if (settled) return;
    settled = true;
    document.removeEventListener("keydown", onKeyDown, true);
    backdrop.remove();
    document.body.style.overflow = priorOverflow;
    if (previous?.isConnected) previous.focus({ preventScroll: true });
  };
  document.body.style.overflow = "hidden";
  const onKeyDown = (event) => {
    if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); finish(); return; }
    if (event.key !== "Tab") return;
    const focusable = Array.from(dialog.querySelectorAll("button:not(:disabled), a[href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex='-1'])"))
      .filter((node) => !node.closest("[hidden], [aria-hidden='true']") && node.getClientRects().length > 0);
    if (!focusable.length) { event.preventDefault(); dialog.focus(); return; }
    const first = focusable[0], last = focusable[focusable.length - 1];
    if (event.shiftKey && (document.activeElement === first || !dialog.contains(document.activeElement))) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && (document.activeElement === last || !dialog.contains(document.activeElement))) { event.preventDefault(); first.focus(); }
  };
  close.addEventListener("click", finish);
  done.addEventListener("click", finish);
  backdrop.addEventListener("pointerdown", (event) => { if (event.target === backdrop) finish(); });
  refresh.addEventListener("click", async () => {
    refresh.disabled = true; refresh.textContent = "Memeriksa…";
    await refreshStatus();
    finish();
    openSystemStatusDialog();
  });
  document.addEventListener("keydown", onKeyDown, true);
  close.focus({ preventScroll: true });
}

$("status")?.addEventListener("click", openSystemStatusDialog);

async function refreshStatus() {
  const el = $("status");
  const endpoints = [
    ["core", "/api/health"],
    ["downloader", "/api/downloader/health"],
    ["analysis", "/api/analysis/health"],
    ["intelligence", "/api/intelligence/health"],
    ["youtube", "/api/sources/youtube/health"],
    ["inventory", "/api/sources/youtube/sources?limit=1&offset=0"],
  ];
  const results = await Promise.allSettled(endpoints.map(([, url]) => getJson(url)));
  const values = Object.fromEntries(endpoints.map(([key], index) => [key, results[index].status === "fulfilled" ? results[index].value : null]));
  const coreError = results[0].status === "rejected" ? results[0].reason?.message || "Status layanan belum diperbarui" : null;
  latestSystemStatus = { checkedAt: new Date().toISOString(), ...values, error: coreError };

  const core = values.core || {};
  const dl = values.downloader || {};
  const analysis = values.analysis || {};
  const intel = values.intelligence || {};
  const youtube = values.youtube || {};
  const inventory = values.inventory || {};
  const backendOnline = core.status === "ok";
  const ffmpegOk = !!(core.ffmpeg ?? dl.ffmpeg);
  const ytdlpOk = !!dl.yt_dlp_version;

  renderServiceStatus("platform", backendOnline ? "ok" : "warn", backendOnline ? "Siap" : "Status tertunda", backendOnline ? `API v${core.version || "aktif"} · ${core.mode || "runtime memuat"}` : (coreError || "Pembaruan status lokal belum tersedia"));
  renderServiceStatus("downloader", dl.status === "ok" ? (ffmpegOk && ytdlpOk ? "ok" : "warn") : "error", dl.status === "ok" ? "API aktif" : "Gagal", dl.status === "ok" ? `FFmpeg ${ffmpegOk ? "siap" : "cek"} · yt-dlp ${dl.yt_dlp_version || "cek"}` : (results[1].reason?.message || "Endpoint downloader gagal"));
  renderServiceStatus("analysis", analysis.module ? "ok" : "error", analysis.module ? (analysis.worker?.running ? "Worker aktif" : "API aktif") : "Gagal", analysis.module ? (analysis.worker?.running ? "Antrean AI sedang diproses" : "API siap · worker dapat dijalankan") : (results[2].reason?.message || "Endpoint AI Analysis gagal"));
  renderServiceStatus("intelligence", intel.api_ready ? (intel.detector_ready ? "ok" : "warn") : "error", intel.api_ready ? (intel.detector_ready ? "Detektor siap" : "API + fallback") : "Gagal", intel.api_ready ? (intel.message || "Endpoint Transport Intelligence aktif") : (results[3].reason?.message || "Endpoint Transport Intelligence gagal"));
  const youtubeReady = !!youtube.yt_dlp_version || !!youtube.javascript_runtime_ready || !!youtube.youtubei_bridge_ready;
  renderServiceStatus("sources", youtubeReady ? "ok" : values.youtube ? "warn" : "error", values.youtube ? (youtubeReady ? "Komponen siap" : "API merespons") : "Gagal", values.youtube ? `yt-dlp ${youtube.yt_dlp_version || "belum ada"} · JS ${youtube.javascript_runtime_ready ? "siap" : "belum ada"} · bridge ${youtube.youtubei_bridge_ready ? "siap" : "opsional"}` : (results[4].reason?.message || "Endpoint YouTube connector gagal"));

  const serviceCount = [values.downloader, values.analysis, values.intelligence, values.youtube].filter(Boolean).length;
  const allCoreServices = serviceCount === 4;
  const connection = $("workspace-connection");
  if (connection) {
    const dot = connection.querySelector(".local-dot");
    if (dot) dot.className = `local-dot ${backendOnline ? (allCoreServices ? "ok" : "warn") : "warn"}`;
    connection.lastChild.textContent = backendOnline ? ` Layanan lokal siap · ${serviceCount}/4 modul` : " Status layanan belum diperbarui";
  }
  if (el) {
    el.innerHTML = `<span class="status-dot ${backendOnline ? (allCoreServices ? "ok" : "warn") : "warn"}"></span><span>${backendOnline ? (allCoreServices ? "Layanan lokal & modul aktif" : `Layanan lokal · ${serviceCount}/4 modul merespons`) : "Status layanan belum diperbarui"}</span>`;
  }
  $("stat-backend").textContent = backendOnline ? "Siap" : "Tertunda";
  $("stat-backend-meta").textContent = backendOnline ? `API ${core.version || "aktif"} · ${core.mode === "cuda" ? "GPU" : core.mode === "cpu" ? "CPU" : "runtime memuat"}` : "Status lokal belum diperbarui; data sebelumnya tetap dipertahankan";
  $("stat-ffmpeg").textContent = values.downloader ? (ffmpegOk && ytdlpOk ? "Siap" : "Periksa") : "—";
  $("stat-ffmpeg-meta").textContent = values.downloader ? `${ffmpegOk ? "FFmpeg OK" : "FFmpeg belum terdeteksi"} · ${ytdlpOk ? `yt-dlp ${dl.yt_dlp_version}` : "yt-dlp belum terdeteksi"}` : (results[1].reason?.message || "API Downloader tidak merespons");
  $("stat-metadata").textContent = values.inventory ? Number(inventory.video_count || 0).toLocaleString("id-ID") : "—";
  $("stat-metadata-meta").textContent = values.inventory ? `${(inventory.sources || []).length.toLocaleString("id-ID")} sumber tersimpan` : (results[5].reason?.message || "Inventaris belum dapat dimuat");
  const time = $("service-check-time");
  if (time) time.textContent = `Diperiksa ${new Date(latestSystemStatus.checkedAt).toLocaleTimeString("id-ID")}`;
}

async function refreshRecent() {
  const el = $("recent");
  try {
    const items = await getJson("/api/integration/downloads");
    if (!Array.isArray(items)) throw new Error("Format riwayat unduhan dari backend tidak sesuai");
    const list = items.slice(0, 5);
    const totalAvailable = items.reduce((sum, batch) => sum + Number(batch?.available || 0), 0);
    $("stat-videos").textContent = totalAvailable.toLocaleString("id-ID");
    $("stat-videos-meta").textContent = `${list.length} batch terbaru diperiksa`;
    if (!list.length) {
      el.innerHTML = `<p class="empty-state">Belum ada unduhan. <a href="/downloader/">Buka Downloader</a> untuk memulai.</p>`;
      return;
    }
    el.innerHTML = list.map((batch) => {
      const when = batch?.created_at ? new Date(batch.created_at).toLocaleString("id-ID") : "—";
      const videos = Array.isArray(batch?.videos) ? batch.videos : [];
      const locations = [...new Set(videos.map((v) => v?.fields?.location_name || v?.fields?.location).filter(Boolean))].slice(0, 3).join(", ");
      const action = Number(batch?.available || 0) > 0 ? `<a href="/trimmer/#/batches?import=${encodeURIComponent(batch.id)}">Proses ${Number(batch.available)} video →</a>` : `<span class="recent-muted">Belum ada file siap</span>`;
      return `<div class="recent-row"><span class="recent-file"><b>${esc(when)}</b><small>${esc(locations || batch.report_date || "Laporan tanpa lokasi")} · ${esc(batch.output_dir || "")}</small></span>${action}</div>`;
    }).join("");
  } catch {
    el.innerHTML = `<p class="empty-state">Aktivitas belum dapat dimuat. Periksa <a href="/trimmer/#/operations">Pusat Operasi</a>.</p>`;
  }
}
initNavigation();
let lastMenuStatusAt = 0, lastMenuRecentAt = 0, lastForegroundRefreshAt = 0;
let menuStatusInFlight = false, menuRecentInFlight = false;
const refreshMenuStatus = (force = false) => {
  if (menuStatusInFlight || (!force && Date.now() - lastMenuStatusAt < 30000)) return;
  lastMenuStatusAt = Date.now(); menuStatusInFlight = true;
  void refreshStatus().finally(() => { menuStatusInFlight = false; });
};
const refreshMenuRecent = (force = false) => {
  if (menuRecentInFlight || (!force && Date.now() - lastMenuRecentAt < 60000)) return;
  lastMenuRecentAt = Date.now(); menuRecentInFlight = true;
  void refreshRecent().finally(() => { menuRecentInFlight = false; });
};
const restoreMenuForeground = () => {
  if (document.hidden || Date.now() - lastForegroundRefreshAt < 1500) return;
  lastForegroundRefreshAt = Date.now();
  refreshMenuStatus(true); refreshMenuRecent(true);
};
restoreMenuForeground();
window.setInterval(() => refreshMenuStatus(false), 30000);
window.setInterval(() => refreshMenuRecent(false), 60000);
document.addEventListener("visibilitychange", restoreMenuForeground);
window.addEventListener("focus", restoreMenuForeground);
window.addEventListener("pageshow", restoreMenuForeground);
window.addEventListener("online", restoreMenuForeground);
