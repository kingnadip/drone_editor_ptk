import { useCallback, useEffect, useMemo, useState } from "react";
import { CalendarDays, RefreshCw, Search, ShieldAlert, Trash2 } from "lucide-react";
import PlatformDialog from "../../shared/PlatformDialog";
import { api, type DownloadedFile } from "../services/api";

const localDate = (d: Date) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const today = localDate(new Date());
const monthAgo = (() => { const d = new Date(); d.setDate(d.getDate() - 30); return localDate(d); })();

export default function DownloadHistory() {
  const [from, setFrom] = useState(monthAgo);
  const [to, setTo] = useState(today);
  const [basis, setBasis] = useState<"report" | "downloaded">("report");
  const [query, setQuery] = useState("");
  const [rows, setRows] = useState<DownloadedFile[]>([]);
  const [selected, setSelected] = useState<string[]>([]);
  const [loading, setLoading] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [showDeleted, setShowDeleted] = useState(false);
  const [confirmation, setConfirmation] = useState("");
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);

  const load = useCallback(async () => {
    setLoading(true); setError(null); setMessage(null);
    try {
      const r = await api.downloadFiles({ dateFrom: from, dateTo: to, dateBasis: basis, q: query, includeDeleted: showDeleted });
      setRows(r.files); setSelected([]);
    } catch (e) { setError(e instanceof Error ? e.message : String(e)); }
    finally { setLoading(false); }
  }, [from, to, basis, query, showDeleted]);

  useEffect(() => {
    void load();
    let lastForegroundAt = 0;
    const onRestore = () => {
      if (Date.now() - lastForegroundAt < 1500) return;
      lastForegroundAt = Date.now();
      void load();
    };
    const timer = window.setInterval(async () => {
      try {
        const r = await api.downloadFiles({ dateFrom: from, dateTo: to, dateBasis: basis, q: query, includeDeleted: showDeleted });
        setRows(r.files);
        // Keep selection only for rows that are still deletable and present.
        const available = new Set(r.files.filter(x => x.can_delete && x.exists && !x.file_deleted).map(x => x.job_id));
        setSelected(cur => cur.filter(id => available.has(id)));
      } catch { /* Silent background refresh; manual refresh surfaces errors. */ }
    }, 60000);
    document.addEventListener("visibilitychange", onRestore);
    window.addEventListener("focus", onRestore);
    window.addEventListener("pageshow", onRestore);
    window.addEventListener("online", onRestore);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onRestore);
      window.removeEventListener("focus", onRestore);
      window.removeEventListener("pageshow", onRestore);
      window.removeEventListener("online", onRestore);
    };
  }, [load, from, to, basis, query, showDeleted]);

  const selectable = useMemo(() => rows.filter(x => x.can_delete && x.exists && !x.file_deleted).map(x => x.job_id), [rows]);
  const allSelected = selectable.length > 0 && selectable.every(id => selected.includes(id));
  const totalBytes = rows.filter(x => x.exists).reduce((sum, x) => sum + (x.size_bytes || 0), 0);

  function toggle(id: string) {
    setSelected(cur => cur.includes(id) ? cur.filter(x => x !== id) : [...cur, id]);
  }

  async function deleteSelected() {
    if (!selected.length) return;
    if (confirmation !== "HAPUS PERMANEN") {
      setError('Ketik persis "HAPUS PERMANEN" untuk mengonfirmasi.'); return;
    }
    setConfirmDeleteOpen(true);
  }

  async function performDeleteSelected() {
    if (!selected.length || confirmation !== "HAPUS PERMANEN") return;
    setDeleting(true); setError(null); setMessage(null);
    try {
      let deletedCount = 0; let freedBytes = 0;
      // Endpoint membatasi 500 ID per permintaan; proses pilihan besar dalam beberapa bagian.
      for (let i = 0; i < selected.length; i += 500) {
        const r = await api.deleteDownloadFiles(selected.slice(i, i + 500), confirmation);
        deletedCount += r.deleted_count; freedBytes += r.freed_bytes;
      }
      setMessage(`${deletedCount} file dihapus permanen. Ruang dibebaskan: ${(freedBytes / (1024 * 1024)).toFixed(1)} MB.`);
      setConfirmation("");
      await load();
    } catch (e) { setError(e instanceof Error ? e.message : String(e)); }
    finally { setDeleting(false); }
  }

  const setQuickRange = (days: number | null) => {
    const end = new Date();
    const start = days == null ? "" : (() => { const d = new Date(); d.setDate(d.getDate() - days + 1); return localDate(d); })();
    const endValue = localDate(end);
    setFrom(start); setTo(endValue); setSelected([]);
  };

  return (
    <section id="download-history" className="downloader-history scroll-mt-5">
      <div className="rounded-2xl border border-slate-200 bg-white/85 p-5 shadow-sm">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 className="flex items-center gap-2 text-lg font-semibold text-slate-900"><CalendarDays className="h-5 w-5 text-blue-600"/> Riwayat Unduhan & Penghapusan</h2>
            <p className="mt-1 text-sm text-slate-500">Filter file berdasarkan periode laporan atau tanggal unduhan. Penghapusan di sini menghapus file video dari disk secara permanen.</p>
          </div>
          <button className="btn-secondary" type="button" onClick={() => void load()} disabled={loading}><RefreshCw className={`h-4 w-4 ${loading ? "animate-spin" : ""}`}/> Perbarui</button>
        </div>
        <div className="mt-4 grid grid-cols-1 gap-3 md:grid-cols-5">
          <label className="text-xs font-medium text-slate-600">Dari tanggal<input className="input mt-1" type="date" min="2000-01-01" max={to || "2050-12-31"} value={from} onChange={e => setFrom(e.target.value)}/></label>
          <label className="text-xs font-medium text-slate-600">Sampai tanggal<input className="input mt-1" type="date" min={from || "2000-01-01"} max="2050-12-31" value={to} onChange={e => setTo(e.target.value)}/></label>
          <label className="text-xs font-medium text-slate-600">Dasar periode<select className="input mt-1" value={basis} onChange={e => setBasis(e.target.value as "report" | "downloaded")}><option value="report">Tanggal laporan / kejadian</option><option value="downloaded">Tanggal selesai diunduh</option></select></label>
          <label className="text-xs font-medium text-slate-600 md:col-span-2">Cari nama file / lokasi / lalin<input className="input mt-1" value={query} onChange={e => setQuery(e.target.value)} placeholder="Mis. Pelabuhan Merak, Padat…"/></label>
        </div>
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <span className="text-xs font-medium text-slate-500">Rentang cepat:</span>
          {[{label:"7 hari",days:7},{label:"30 hari",days:30},{label:"90 hari",days:90},{label:"Semua tanggal",days:null}].map((x) => <button key={x.label} className="btn-secondary" type="button" onClick={() => setQuickRange(x.days)}>{x.label}</button>)}
        </div>
        <div className="mt-3 flex flex-wrap items-center gap-3">
          <button className="btn-primary" type="button" onClick={() => void load()} disabled={loading}><Search className="h-4 w-4"/> Terapkan periode</button>
          <label className="flex items-center gap-2 text-sm text-slate-600"><input type="checkbox" checked={showDeleted} onChange={e => setShowDeleted(e.target.checked)}/> Tampilkan item yang sudah dihapus</label>
          <span className="text-xs text-slate-500">{rows.length} file · { (totalBytes / (1024 * 1024)).toFixed(1) } MB terdeteksi</span>
        </div>
      </div>

      {error && <div className="rounded-xl border border-red-200 bg-red-50 p-3 text-sm text-red-700">{error}</div>}
      {message && <div className="rounded-xl border border-emerald-200 bg-emerald-50 p-3 text-sm text-emerald-800">{message}</div>}

      <div className="overflow-hidden rounded-2xl border border-slate-200 bg-white/90 shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 p-4">
          <div className="text-sm font-semibold">File pada periode terpilih</div>
          <div className="flex flex-wrap items-center gap-2">
            <button className="btn-secondary" type="button" onClick={() => setSelected(allSelected ? [] : selectable)} disabled={!selectable.length}>{allSelected ? "Batal pilih semua" : "Pilih semua file"}</button>
            <span className="text-xs text-slate-500">{selected.length} dipilih</span>
          </div>
        </div>
        {loading ? <div className="p-8 text-center text-sm text-slate-500">Memuat riwayat…</div> : rows.length === 0 ? <div className="p-8 text-center text-sm text-slate-500">Tidak ada file pada periode ini.</div> : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[850px] text-left text-sm">
              <thead className="bg-slate-50 text-xs uppercase text-slate-500"><tr><th className="p-3">Pilih</th><th className="p-3">File</th><th className="p-3">Tanggal</th><th className="p-3">Lokasi</th><th className="p-3">Lalu lintas</th><th className="p-3">Ukuran</th><th className="p-3">Status</th></tr></thead>
              <tbody>{rows.map(row => <tr key={row.job_id} className="border-t border-slate-100 hover:bg-slate-50/70">
                <td className="p-3"><input type="checkbox" checked={selected.includes(row.job_id)} disabled={!row.can_delete || !row.exists || row.file_deleted} onChange={() => toggle(row.job_id)}/></td>
                <td className="max-w-[360px] p-3"><div className="truncate font-medium text-slate-800" title={row.path || row.filename}>{row.filename}</div><div className="truncate text-xs text-slate-400">{row.path || row.url || ""}</div></td>
                <td className="p-3 whitespace-nowrap">{row.date || "Tidak diketahui"}</td><td className="p-3">{row.location || "–"}</td><td className="p-3">{row.traffic || "–"}</td>
                <td className="p-3 whitespace-nowrap">{(row.size_bytes / (1024 * 1024)).toFixed(1)} MB</td>
                <td className="p-3">{row.file_deleted ? <span className="badge badge-muted">Dihapus permanen</span> : row.exists ? <span className="badge badge-ok">{row.can_delete ? "Tersedia · dapat dihapus" : "Tersedia · bukan unduhan batch ini"}</span> : <span className="badge badge-warn">File tidak ditemukan</span>}</td>
              </tr>)}</tbody>
            </table>
          </div>
        )}
      </div>

      <div className="rounded-2xl border border-red-200 bg-red-50/80 p-4">
        <div className="flex items-start gap-3"><ShieldAlert className="mt-0.5 h-5 w-5 shrink-0 text-red-600"/><div><h3 className="font-semibold text-red-900">Penghapusan permanen</h3><p className="mt-1 text-sm text-red-800">Hanya file video hasil unduhan yang tercatat di riwayat Downloader dan berada dalam folder batch yang dapat dihapus. File sumber di luar folder batch, project, master template Adobe, serta hasil Trimmer tidak ikut dihapus.</p></div></div>
        <div className="mt-3 grid gap-2 md:grid-cols-[1fr_auto]">
          <input className="input border-red-200 bg-white" value={confirmation} onChange={e => setConfirmation(e.target.value)} placeholder='Ketik HAPUS PERMANEN'/>
          <button className="btn-danger" type="button" disabled={!selected.length || deleting || confirmation !== "HAPUS PERMANEN"} onClick={() => void deleteSelected()}><Trash2 className="h-4 w-4"/>{deleting ? "Menghapus…" : `Hapus ${selected.length} file permanen`}</button>
        </div>
      </div>
      <PlatformDialog
        open={confirmDeleteOpen}
        title="Konfirmasi penghapusan permanen"
        onClose={() => setConfirmDeleteOpen(false)}
        onConfirm={() => { setConfirmDeleteOpen(false); void performDeleteSelected(); }}
        confirmText={`Hapus ${selected.length} file permanen`}
        tone="danger"
        busy={deleting}
        canClose={!deleting}
      >
        <p>{selected.length} file unduhan akan dihapus dari disk. Tindakan ini tidak dapat dibatalkan.</p>
        <p className="mt-2 text-sm">Ketik <strong>HAPUS PERMANEN</strong> telah diverifikasi. File sumber di luar folder batch dan hasil Trimmer tidak ikut dihapus.</p>
      </PlatformDialog>
    </section>
  );
}
