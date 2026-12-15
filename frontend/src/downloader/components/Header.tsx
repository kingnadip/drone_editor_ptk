import { Download, Film, Globe, LayoutGrid, Scissors, Settings, TrafficCone } from "lucide-react";
import type { Health } from "../types";

interface Props {
  backendOnline: boolean | null;
  health: Health | null;
  onOpenSettings: () => void;
}

function Dot({ ok }: { ok: boolean | null }) {
  return (
    <span className={`h-2 w-2 rounded-full ${ok !== true ? "bg-slate-400" : "bg-[#34c759]"}`} />
  );
}

export default function Header({ backendOnline, health, onOpenSettings }: Props) {
  const ffmpegOk = backendOnline ? (health?.ffmpeg ?? null) : null;
  const ytOk = backendOnline ? !!health?.yt_dlp_version : null;
  return (
    <header className="sticky top-2 z-30 mx-auto mt-2 max-w-7xl px-2 sm:top-3 sm:mt-3 sm:px-4">
      <div className="glass flex flex-wrap items-center gap-x-3 gap-y-2 rounded-[22px] px-3 py-2.5 text-slate-900 lg:flex-nowrap lg:gap-4 lg:rounded-[26px] sm:px-5 sm:py-3">
        <a href="/" className="flex min-w-0 flex-1 items-center gap-2.5 sm:flex-initial" aria-label="Drone Video Platform - menu utama">
          <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-[12px] bg-gradient-to-br from-[#5ac8fa] to-[#007aff] text-white shadow-[0_4px_12px_rgba(0,122,255,0.35)] sm:h-10 sm:w-10">
            <Download className="h-5 w-5" />
          </div>
          <div className="min-w-0">
            <h1 className="truncate text-[15px] font-semibold leading-tight tracking-tight sm:text-[17px]">Drone Video Downloader</h1>
            <p className="hidden text-xs text-slate-500 2xl:block">Drone Video Platform · metadata pemantauan → file sumber lokal</p>
          </div>
        </a>

        <div className="order-2 ml-auto flex shrink-0 items-center gap-1.5 lg:order-3 lg:ml-0 lg:gap-2">
          <span className="badge whitespace-nowrap bg-[rgba(118,118,128,0.12)] px-2 text-slate-700 sm:px-2.5">
            <Dot ok={backendOnline} />
            {backendOnline === true ? "Layanan lokal aktif" : "Layanan lokal"}
          </span>
          <span className="badge hidden whitespace-nowrap bg-[rgba(118,118,128,0.12)] text-slate-700 lg:inline-flex" title={health?.ffmpeg_path ?? "FFmpeg tidak ditemukan"}>
            <Dot ok={ffmpegOk} /> FFmpeg
          </span>
          <span className="badge hidden whitespace-nowrap bg-[rgba(118,118,128,0.12)] text-slate-700 lg:inline-flex" title={health?.yt_dlp_version ?? "yt-dlp belum terpasang"}>
            <Dot ok={ytOk} /> yt-dlp
          </span>
          <button
            type="button"
            onClick={onOpenSettings}
            className="rounded-full p-2 text-[#007aff] transition-colors hover:bg-[rgba(118,118,128,0.12)] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#007aff]"
            title="Pengaturan & riwayat"
            aria-label="Pengaturan"
          >
            <Settings className="h-5 w-5" />
          </button>
        </div>

        <nav aria-label="Navigasi aplikasi" className="order-3 -mx-1 flex w-[calc(100%+0.5rem)] min-w-0 items-center gap-1 overflow-x-auto rounded-full bg-[rgba(118,118,128,0.12)] p-1 text-xs font-medium [scrollbar-width:none] lg:order-none lg:mx-0 lg:w-auto lg:shrink-0 sm:text-sm [&::-webkit-scrollbar]:hidden">
          <a href="/" className="flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full px-2.5 py-1.5 text-slate-700 transition-colors hover:bg-white/70 focus-visible:outline-2 focus-visible:outline-[#007aff] sm:px-3" aria-label="Menu utama">
            <LayoutGrid className="h-4 w-4 text-[#007aff]" /> Menu utama
          </a>
          <a href="/sources/" className="flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full px-2.5 py-1.5 text-slate-700 transition-colors hover:bg-white/70 focus-visible:outline-2 focus-visible:outline-[#007aff] sm:px-3">
            <Globe className="h-4 w-4 text-[#007aff]" /> Sumber
          </a>
          <span className="flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full bg-white px-2.5 py-1.5 text-slate-900 shadow-[0_3px_8px_rgba(0,0,0,0.12)] sm:px-3" aria-current="page">
            <Download className="h-4 w-4 text-[#007aff]" /> Downloader
          </span>
          <a href="/trimmer/" className="flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full px-2.5 py-1.5 text-slate-700 transition-colors hover:bg-white/70 focus-visible:outline-2 focus-visible:outline-[#007aff] sm:px-3">
            <Scissors className="h-4 w-4 text-[#007aff]" /> Trimmer
          </a>
          <a href="/trimmer/#/intelligence" className="flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full px-2.5 py-1.5 text-slate-700 transition-colors hover:bg-white/70 focus-visible:outline-2 focus-visible:outline-[#007aff] sm:px-3">
            <TrafficCone className="h-4 w-4 text-[#007aff]" /> Transport AI
          </a>
          <a href="/compiler/" className="flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full px-2.5 py-1.5 text-slate-700 transition-colors hover:bg-white/70 focus-visible:outline-2 focus-visible:outline-[#007aff] sm:px-3">
            <Film className="h-4 w-4 text-[#007aff]" /> Compiler
          </a>
        </nav>
      </div>
    </header>
  );
}
