import { useEffect, useMemo, useState } from "react";
import { api, fmtBytes, fmtDate } from "../services/api.js";
import { Empty, Field, Loading, Modal, Notice, Segmented, useAction } from "./ui.jsx";

const MAX = 24;

/** Ringkasan informasi video hasil parsing laporan (lokasi · tanggal waktu · lalin). */
export function InfoSummary({ fields }) {
  const f = fields || {};
  if (!f.location_name && !f.event_date && !f.traffic_condition) return <span className="muted small">tidak ada informasi laporan</span>;
  return (
    <span className="small">
      <b>{f.location_name || "?"}</b> · {f.event_date || "?"} {f.event_time || ""}
      {f.traffic_condition && <div className="muted err-clamp" title={f.traffic_condition}>Lalin: {f.traffic_condition}</div>}
    </span>
  );
}

function MediaDetails({ video }) {
  const info = video?.info || {};
  const title = info.title || info.video_title || info.fulltitle || info.playlist_title;
  const channel = info.channel || info.uploader || info.channel_name;
  const url = info.url_original || info.webpage_url || info.original_url || info.url;
  return (
    <div className="small">
      <InfoSummary fields={video?.fields} />
      {(title || channel) && <div className="muted wrap-any">
        {title && <b>{title}</b>}{title && channel ? " · " : ""}{channel || ""}
      </div>}
      {info.is_live && <div className="muted">Live / stream</div>}
      {info.playlist_id && <div className="muted">Playlist: {info.playlist_title || info.playlist_id}</div>}
      {url && <a className="muted wrap-any" href={url} target="_blank" rel="noreferrer" title={url}>Sumber YouTube</a>}
      {video?.info_source === "filename" && <div className="muted">metadata diperkirakan dari nama file</div>}
      {video?.report_date && <div className="muted">Laporan: {video.report_date}</div>}
    </div>
  );
}

/**
 * Satu pustaka media untuk seluruh file unduhan lintas laporan WhatsApp / batch YouTube.
 * File tidak disalin; Trimmer membaca path yang sudah tercatat di pustaka bersama.
 */
export default function ImportDownloadsModal({ open, onClose, onSubmit, existing = 0, initialBatchId = null,
  title = "Pilih dari Pustaka Unduhan", submitLabel = "Impor", extra = null, submitDisabled = false }) {
  const [mode, setMode] = useState("library");
  const [library, setLibrary] = useState(null);
  const [folder, setFolder] = useState("");
  const [scan, setScan] = useState(null);
  const [sel, setSel] = useState({});
  const [run, busy] = useAction();

  useEffect(() => {
    if (!open) return;
    setSel({});
    setLibrary(null);
    api.mediaLibrary().then((items) => {
      const all = Array.isArray(items) ? items : [];
      setLibrary(all);
      if (initialBatchId) {
        const scoped = all.filter((v) => v.downloader_batch_id === initialBatchId);
        if (scoped.length) setSel(Object.fromEntries(scoped.filter((v) => v.exists).map((v) => [v.path, true])));
      }
    }).catch(() => {
      // Compatibility fallback for pre-migration installs: flatten old batch history.
      api.downloads().then((batches) => {
        const flattened = (batches || []).flatMap((b) => (b.videos || []).map((v) => ({
          ...v, downloader_batch_id: b.id, report_date: b.report_date, source: "Drone Video Downloader",
        })));
        setLibrary(flattened);
      }).catch(() => setLibrary([]));
    });
  }, [open, initialBatchId]);

  const videos = useMemo(() => mode === "library" ? (library || []) : (scan?.videos || []), [mode, library, scan]);
  const keyOf = (v) => v.path;

  useEffect(() => {
    const next = {};
    const scoped = mode === "library" && initialBatchId
      ? videos.filter((v) => v.downloader_batch_id === initialBatchId && v.exists)
      : [];
    const defaults = scoped.length ? scoped : videos.filter((v) => v.exists);
    defaults.forEach((v) => { next[keyOf(v)] = true; });
    setSel(next);
  }, [videos, mode, initialBatchId]);

  const chosen = videos.filter((v) => sel[keyOf(v)] && v.exists);
  const total = existing + chosen.length;
  const over = total > MAX;

  const doScan = async () => {
    const r = await run(() => api.scanFolder(folder));
    if (r) setScan(r);
  };
  const pick = async () => {
    const r = await run(() => api.pickFolder(folder));
    if (r && r.path) { setFolder(r.path); const s = await run(() => api.scanFolder(r.path)); if (s) setScan(s); }
  };
  const submit = () => onSubmit({
    items: chosen.map((v) => ({ path: v.path, info: v.info && Object.keys(v.info).length ? v.info : null })),
  });

  return (
    <Modal open={open} wide title={title} onClose={onClose} footer={<>
      <span className="small muted" style={{ marginRight: "auto" }}>{chosen.length} video dipilih · batch akan berisi {total} / {MAX}</span>
      <button className="btn" onClick={onClose}>Batal</button>
      <button className="btn btn-primary" disabled={busy || submitDisabled || !chosen.length || over} onClick={submit}>{submitLabel}</button>
    </>}>
      <Notice tone="info">Setiap video otomatis masuk antrean Trimmer segera setelah unduhan file individual selesai dan dipublikasikan; tidak perlu menunggu seluruh batch Downloader selesai. Pustaka ini menyatukan hasil unduhan YouTube dari semua batch dan laporan WhatsApp. Metadata laporan, judul/channel YouTube, dan sumber ikut dibawa. File tidak disalin: sistem memakai path unduhan aslinya.</Notice>
      {extra}
      <Field label="Sumber media">
        <Segmented value={mode} onChange={(v) => { setMode(v); setScan(null); }} options={[
          { value: "library", label: "Pustaka unduhan terpadu" },
          { value: "folder", label: "Pilih folder lain" },
        ]} />
      </Field>
      {mode === "library" ? (
        library == null ? <Loading /> : !library.length ? <Empty>Belum ada file yang selesai dipublikasikan. Setiap video masuk otomatis ke pustaka dan antrean Trimmer setelah unduhan individualnya selesai; unduhan lain boleh tetap berjalan.</Empty> : (
          <div className="small muted" style={{ marginBottom: 8 }}>{library.length} file tercatat dari seluruh riwayat unduhan.</div>
        )
      ) : (
        <Field label="Folder video" hint="Folder video lokal tambahan. Metadata dapat dibaca dari _info_video_drone.json atau nama file.">
          <div className="row">
            <input value={folder} placeholder="mis. D:\Arsip Video\Maret 2026" onChange={(e) => setFolder(e.target.value)} style={{ flex: 1 }} />
            <button className="btn" onClick={pick} disabled={busy}>Pilih folder…</button>
            <button className="btn" onClick={doScan} disabled={busy || !folder.trim()}>Baca folder</button>
          </div>
        </Field>
      )}
      {over && <Notice tone="err" title="Melebihi batas batch">Maksimal {MAX} video per batch. Kurangi pilihan atau buat batch lain.</Notice>}
      {videos.length > 0 ? (
        <div className="table-wrap">
          <table className="table table-compact">
            <thead><tr>
              <th><input type="checkbox" checked={chosen.length > 0 && chosen.length === videos.filter((v) => v.exists).length}
                onChange={(e) => { const n = {}; if (e.target.checked) videos.forEach((v) => { if (v.exists) n[keyOf(v)] = true; }); setSel(n); }} /></th>
              <th>Nama file</th><th>Informasi sumber / laporan</th><th>Ukuran</th><th>Status</th></tr></thead>
            <tbody>{videos.map((v) => (
              <tr key={keyOf(v)}>
                <td><input type="checkbox" disabled={!v.exists} checked={!!sel[keyOf(v)]} onChange={(e) => setSel({ ...sel, [keyOf(v)]: e.target.checked })} /></td>
                <td className="wrap-any small">{v.filename}</td>
                <td><MediaDetails video={v} /></td>
                <td className="nowrap small">{fmtBytes(v.size_bytes)}</td>
                <td className="small">{v.exists ? "tersedia" : <span className="text-err">file tidak ditemukan</span>}</td>
              </tr>))}</tbody>
          </table>
        </div>
      ) : (mode === "folder" && scan ? <Empty>Tidak ada file video di folder ini.</Empty> : null)}
      {mode === "library" && videos.length > 0 && <div className="small muted" style={{ marginTop: 8 }}>File dapat berasal dari tanggal laporan berbeda dan batch YouTube yang berbeda; semuanya akan diimpor ke batch editing aktif.</div>}
    </Modal>
  );
}
