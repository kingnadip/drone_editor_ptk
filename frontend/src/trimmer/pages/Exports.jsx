import { useEffect, useMemo, useState } from "react";
import {
  ArrowDownToLine, ArrowLeft, ArrowRight, CheckCircle2, Clock3,
  FileOutput, FolderOpen, History, RefreshCw, Search, SlidersHorizontal,
  X, XCircle,
} from "lucide-react";
import { ErrorBox, Loading, ProgressBar, StatusBadge, useAction } from "../components/ui.jsx";
import { useLoad, usePolling } from "../hooks/useApi.js";
import { api, fmtDate, fmtSec } from "../services/api.js";
import "./exports.css";

const PAGE_SIZE_OPTIONS = [10, 20, 50];
const STATUS_OPTIONS = [
  { value: "all", label: "Semua status" },
  { value: "done", label: "Berhasil" },
  { value: "running", label: "Sedang diproses" },
  { value: "queued", label: "Dalam antrean" },
  { value: "failed", label: "Gagal" },
];

function fileName(path, id) {
  if (!path) return `Ekspor #${id}`;
  const name = String(path).split(/[\\/]/).filter(Boolean).pop();
  return name || `Ekspor #${id}`;
}

function ExportStatus({ item }) {
  if (["queued", "running"].includes(item.status)) {
    return <div className="export-progress"><ProgressBar small value={item.progress} /><span>{item.status === "queued" ? "Menunggu" : "Memproses"}</span></div>;
  }
  return <StatusBadge status={item.status === "done" ? "done" : "failed"} label={item.status === "done" ? "Berhasil" : "Gagal"} />;
}

function ExportActions({ item, run, busy }) {
  return (
    <div className="export-row-actions">
      {item.status === "done" && item.kind === "final" && (
        <a className="btn btn-sm btn-primary export-download" href={api.downloadUrl(item.id)}>
          <ArrowDownToLine size={14} /> Unduh
        </a>
      )}
      {item.status === "done" && (
        <button type="button" className="btn btn-sm btn-ghost" disabled={busy}
          onClick={() => run(() => api.openFolder(item.output_path))}>
          <FolderOpen size={14} /> Folder
        </button>
      )}
      <button type="button" className="btn btn-sm btn-ghost" disabled={busy}
        onClick={() => run(() => api.final(item.final_video_id)).then((finalVideo) => {
          if (finalVideo) window.location.hash = `/review/${finalVideo.batch_id}?final=${finalVideo.id}&tab=final`;
        })}>
        Buka
      </button>
    </div>
  );
}

function EmptyExports({ filtered, onClear }) {
  return (
    <div className={`export-empty${filtered ? " is-filtered" : ""}`}>
      <div className="export-empty-icon" aria-hidden="true"><FileOutput size={26} strokeWidth={1.7} /></div>
      <div className="export-empty-copy">
        <h3>{filtered ? "Tidak ada hasil yang cocok" : "Belum ada hasil ekspor"}</h3>
        <p>{filtered
          ? "Coba ubah kata kunci atau filter status untuk melihat hasil lainnya."
          : "Hasil ekspor video final dan potongan individual akan tersimpan di sini setelah proses ekspor dijalankan dari workspace Review & Editing."}</p>
      </div>
      {filtered ? (
        <button type="button" className="btn btn-secondary" onClick={onClear}><X size={14} /> Hapus filter</button>
      ) : (
        <a className="btn btn-primary" href="#/review">Buka Review &amp; Editing <ArrowRight size={14} /></a>
      )}
    </div>
  );
}

export default function Exports() {
  const { data, error, loading, reload } = useLoad(api.exports, [], { persist: true });
  const [run, actionBusy] = useAction();
  const [search, setSearch] = useState("");
  const [status, setStatus] = useState("all");
  const [pageSize, setPageSize] = useState(10);
  const [page, setPage] = useState(1);
  const records = Array.isArray(data) ? data : [];
  const summary = useMemo(() => ({
    total: records.length,
    done: records.filter((item) => item.status === "done").length,
    active: records.filter((item) => ["queued", "running"].includes(item.status)).length,
    failed: records.filter((item) => item.status === "failed").length,
  }), [records]);
  usePolling(reload, summary.active > 0 ? 5000 : 60000);

  const filtered = useMemo(() => {
    const needle = search.trim().toLocaleLowerCase("id");
    return records.filter((item) => {
      if (status !== "all" && item.status !== status) return false;
      if (!needle) return true;
      const searchable = [
        item.id, item.output_path, item.project_name, item.location_name,
        item.traffic_condition, item.kind, item.mode, item.encoder, item.status,
      ].filter((value) => value !== null && value !== undefined).join(" ").toLocaleLowerCase("id");
      return searchable.includes(needle);
    });
  }, [records, search, status]);

  const totalPages = Math.max(1, Math.ceil(filtered.length / pageSize));
  const currentPage = Math.min(page, totalPages);
  const pageItems = useMemo(() => {
    const start = (currentPage - 1) * pageSize;
    return filtered.slice(start, start + pageSize);
  }, [filtered, currentPage, pageSize]);

  useEffect(() => { setPage(1); }, [search, status, pageSize]);
  useEffect(() => { if (page > totalPages) setPage(totalPages); }, [page, totalPages]);

  const clearFilters = () => { setSearch(""); setStatus("all"); setPage(1); };
  const hasFilters = Boolean(search.trim()) || status !== "all";
  const firstResult = filtered.length ? (currentPage - 1) * pageSize + 1 : 0;
  const lastResult = Math.min(currentPage * pageSize, filtered.length);

  return (
    <div className="page page--exports">
      <header className="page-head export-page-head">
        <div className="export-page-title">
          <div className="export-kicker"><History size={13} /> PRODUKSI VIDEO <span>/</span> RIWAYAT</div>
          <h1>Riwayat Ekspor</h1>
          <p className="muted">Pantau hasil ekspor video final, potongan individual, dan status prosesnya.</p>
        </div>
        <div className="export-head-actions">
          <button type="button" className="btn btn-secondary" disabled={actionBusy}
            onClick={() => run(() => api.openFolder(null))}>
            <FolderOpen size={15} /> Buka folder output
          </button>
          <button type="button" className="btn btn-icon export-refresh" title="Muat ulang riwayat" aria-label="Muat ulang riwayat" disabled={loading}
            onClick={() => void reload()}>
            <RefreshCw size={15} className={loading ? "is-spinning" : ""} />
          </button>
        </div>
      </header>

      <ErrorBox error={error} onRetry={reload} />

      <section className="export-stats" aria-label="Ringkasan status ekspor">
        <article className="export-stat">
          <span className="export-stat-icon is-total"><History size={17} /></span>
          <span className="export-stat-copy"><small>Total ekspor</small><strong>{summary.total.toLocaleString("id-ID")}</strong></span>
        </article>
        <article className="export-stat">
          <span className="export-stat-icon is-success"><CheckCircle2 size={17} /></span>
          <span className="export-stat-copy"><small>Berhasil</small><strong>{summary.done.toLocaleString("id-ID")}</strong></span>
        </article>
        <article className="export-stat">
          <span className="export-stat-icon is-progress"><Clock3 size={17} /></span>
          <span className="export-stat-copy"><small>Dalam proses</small><strong>{summary.active.toLocaleString("id-ID")}</strong></span>
        </article>
        <article className="export-stat">
          <span className="export-stat-icon is-failed"><XCircle size={17} /></span>
          <span className="export-stat-copy"><small>Gagal</small><strong>{summary.failed.toLocaleString("id-ID")}</strong></span>
        </article>
      </section>

      <section className="exports-panel" aria-labelledby="exports-list-title">
        <div className="exports-panel-head">
          <div>
            <h2 id="exports-list-title">Daftar hasil ekspor</h2>
            <p>Data diperbarui otomatis setiap beberapa detik.</p>
          </div>
          <span className="export-total-pill">{filtered.length.toLocaleString("id-ID")} hasil</span>
        </div>

        <div className="export-toolbar">
          <label className="export-search">
            <Search size={16} aria-hidden="true" />
            <input type="search" value={search} onChange={(event) => setSearch(event.target.value)}
              placeholder="Cari nama file, proyek, lokasi…" aria-label="Cari riwayat ekspor" />
            {search && <button type="button" aria-label="Hapus pencarian" onClick={() => setSearch("")}><X size={14} /></button>}
          </label>
          <div className="export-toolbar-controls">
            <label className="export-filter">
              <SlidersHorizontal size={14} aria-hidden="true" />
              <select aria-label="Filter status ekspor" value={status} onChange={(event) => setStatus(event.target.value)}>
                {STATUS_OPTIONS.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
              </select>
            </label>
            <label className="export-page-size">
              <span>Baris</span>
              <select aria-label="Jumlah baris per halaman" value={pageSize} onChange={(event) => setPageSize(Number(event.target.value))}>
                {PAGE_SIZE_OPTIONS.map((size) => <option key={size} value={size}>{size}</option>)}
              </select>
            </label>
            {hasFilters && <button type="button" className="export-clear-filter" onClick={clearFilters}>Reset</button>}
          </div>
        </div>

        {loading && !data ? (
          <div className="export-loading"><Loading text="Memuat riwayat ekspor…" /></div>
        ) : error && !data ? (
          <div className="export-load-error" role="status">
            <p>Riwayat ekspor belum dapat ditampilkan. Periksa koneksi layanan lalu coba muat ulang.</p>
            <button type="button" className="btn btn-secondary" onClick={() => void reload()}><RefreshCw size={14} /> Coba lagi</button>
          </div>
        ) : filtered.length ? (
          <>
            <div className="export-table-wrap">
              <table className="table export-table">
                <thead><tr>
                  <th scope="col">ID</th><th scope="col">File keluaran</th><th scope="col">Proyek</th>
                  <th scope="col">Jenis</th><th scope="col">Lokasi</th><th scope="col">Durasi</th>
                  <th scope="col">Mode</th><th scope="col">Status</th><th scope="col">Waktu</th><th scope="col">Aksi</th>
                </tr></thead>
                <tbody>{pageItems.map((item) => (
                  <tr key={item.id}>
                    <td className="export-id">#{item.id}</td>
                    <td className="export-file-cell"><strong title={item.output_path || ""}>{fileName(item.output_path, item.id)}</strong>
                      {item.error && <small className="text-err" title={item.error}>{item.error}</small>}
                    </td>
                    <td>{item.project_name || "–"}</td>
                    <td>{item.kind === "final" ? "Video final" : "Potongan individual"}</td>
                    <td>{item.location_name || "–"}</td>
                    <td className="mono">{item.duration ? fmtSec(item.duration) : "–"}</td>
                    <td>{item.mode || "–"}{item.encoder ? <small className="export-subcell">{item.encoder}</small> : null}</td>
                    <td><ExportStatus item={item} /></td>
                    <td className="export-date">{fmtDate(item.created_at)}</td>
                    <td><ExportActions item={item} run={run} busy={actionBusy} /></td>
                  </tr>
                ))}</tbody>
              </table>
            </div>

            <div className="export-mobile-list">
              {pageItems.map((item) => (
                <article className="export-mobile-card" key={item.id}>
                  <div className="export-mobile-card-head">
                    <div className="export-mobile-file"><FileOutput size={17} /><strong>{fileName(item.output_path, item.id)}</strong></div>
                    <ExportStatus item={item} />
                  </div>
                  <dl className="export-mobile-meta">
                    <div><dt>Proyek</dt><dd>{item.project_name || "–"}</dd></div>
                    <div><dt>Lokasi</dt><dd>{item.location_name || "–"}</dd></div>
                    <div><dt>Jenis</dt><dd>{item.kind === "final" ? "Video final" : "Potongan individual"}</dd></div>
                    <div><dt>Durasi</dt><dd>{item.duration ? fmtSec(item.duration) : "–"}</dd></div>
                    <div><dt>Waktu</dt><dd>{fmtDate(item.created_at)}</dd></div>
                  </dl>
                  {item.error && <p className="export-mobile-error">{item.error}</p>}
                  <ExportActions item={item} run={run} busy={actionBusy} />
                </article>
              ))}
            </div>

            <footer className="export-pagination-footer">
              <span className="export-result-range">Menampilkan <strong>{firstResult}–{lastResult}</strong> dari <strong>{filtered.length}</strong> hasil</span>
              {totalPages > 1 && (
                <nav className="export-pagination" aria-label="Navigasi halaman riwayat ekspor">
                  <button type="button" className="export-page-button" onClick={() => setPage((value) => Math.max(1, value - 1))} disabled={currentPage <= 1} aria-label="Halaman sebelumnya">
                    <ArrowLeft size={14} /> <span>Sebelumnya</span>
                  </button>
                  <span className="export-page-indicator">Halaman <strong>{currentPage}</strong> dari <strong>{totalPages}</strong></span>
                  <button type="button" className="export-page-button" onClick={() => setPage((value) => Math.min(totalPages, value + 1))} disabled={currentPage >= totalPages} aria-label="Halaman berikutnya">
                    <span>Berikutnya</span> <ArrowRight size={14} />
                  </button>
                </nav>
              )}
            </footer>
          </>
        ) : (
          <EmptyExports filtered={hasFilters} onClear={clearFilters} />
        )}
      </section>
    </div>
  );
}
