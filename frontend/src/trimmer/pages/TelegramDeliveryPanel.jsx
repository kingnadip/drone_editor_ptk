import { useCallback, useEffect, useState } from "react";
import { AlertTriangle, CheckCircle2, RefreshCw, Send, Video } from "lucide-react";
import "./telegram-delivery.css";

const API = "/api/v2/social/telegram";
async function request(path, options = {}) {
  const response = await fetch(`${API}${path}`, { headers: { "Content-Type": "application/json" }, cache: "no-store", ...options });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.detail || `HTTP ${response.status}`);
  return body;
}
const fmt = (bytes) => bytes >= 1024 ** 3 ? `${(bytes / 1024 ** 3).toFixed(2)} GB` : `${(bytes / 1024 ** 2).toFixed(1)} MB`;
const when = (value) => value ? new Date(value * 1000).toLocaleString("id-ID") : "—";
function State({ value }) {
  const text = String(value || "unknown").replaceAll("_", " ");
  const tone = ["sent", "ready"].includes(String(value)) ? "ok" : ["failed", "not_configured"].includes(String(value)) ? "bad" : "busy";
  return <span className={`tg-state tg-state-${tone}`}>{text}</span>;
}

export default function TelegramDeliveryPanel() {
  const [status, setStatus] = useState(null);
  const [files, setFiles] = useState([]);
  const [jobs, setJobs] = useState([]);
  const [selected, setSelected] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const refresh = useCallback(async () => {
    const [s, f, j] = await Promise.all([request("/status"), request("/files"), request("/jobs")]);
    setStatus(s); setFiles(f.files || []); setJobs(j.jobs || []);
    if (!selected && f.files?.length) setSelected(f.files[0].path);
    else if (selected && !(f.files || []).some((row) => row.path === selected)) setSelected(f.files?.[0]?.path || "");
  }, [selected]);
  useEffect(() => {
    let active = true;
    const load = async () => { try { if (active) { await refresh(); setError(""); } } catch (e) { if (active) setError(e.message || String(e)); } };
    void load();
    const timer = window.setInterval(() => { if (document.visibilityState === "visible") void load(); }, 15000);
    return () => { active = false; window.clearInterval(timer); };
  }, [refresh]);
  async function send() {
    if (!selected) { setError("Pilih video hasil ekspor terlebih dahulu."); return; }
    if (!status?.enabled || !status?.group_target_configured) { setError("Bot Telegram dan tujuan grup belum aktif."); return; }
    if (!window.confirm("Kirim file video ini ke grup Telegram yang dikonfigurasi? File di atas 48 MiB akan dipecah menjadi bagian 40 MiB.")) return;
    setBusy(true); setError(""); setNotice("");
    try {
      const result = await request("/send", { method: "POST", body: JSON.stringify({ file_path: selected, confirm_send: true }) });
      setNotice(`Telegram: ${result.status}. ${result.filename} · ${result.parts} bagian · Job ${result.job_id}`);
      await refresh();
    } catch (e) { setError(e.message || String(e)); }
    finally { setBusy(false); }
  }
  return <section className="uaip-panel tg-delivery">
    <div className="uaip-panel-title"><div><h2><Send size={17} /> Pengiriman hasil ke Telegram Group</h2>
      <p>Kirim video hasil ekspor Trimmer, Compiler, atau Editing langsung dari backend ke grup Telegram.</p></div>
      <button className="btn btn-sm" type="button" disabled={busy} onClick={() => void refresh()}><RefreshCw size={13} /> Refresh</button>
    </div>
    {error && <div className="tg-notice tg-error"><AlertTriangle size={15} />{error}</div>}
    {notice && <div className="tg-notice tg-ok"><CheckCircle2 size={15} />{notice}</div>}
    <div className="tg-status-grid">
      <div><span>Bot Telegram</span><b><State value={status?.enabled && status?.configured ? "ready" : "not_configured"} /></b></div>
      <div><span>Grup tujuan</span><b><State value={status?.group_target_configured ? "ready" : "not_configured"} /></b></div>
      <div><span>Batas per file</span><b>1 GiB</b></div>
      <div><span>Pengiriman besar</span><b>Bagian 40 MiB</b></div>
    </div>
    {!status?.group_target_configured && <div className="tg-notice tg-error"><AlertTriangle size={15} />Konfigurasikan bot dan Telegram Group Chat ID melalui menu 8 sebelum mengirim file.</div>}
    <div className="tg-compose">
      <div className="tg-compose-title"><Video size={16} /><b>Pilih video hasil ekspor</b><span>{files.length} file tersedia</span></div>
      <label>File MP4/MOV<select value={selected} onChange={(e) => setSelected(e.target.value)}>
        <option value="">Pilih file ekspor…</option>{files.map((file) => <option key={file.path} value={file.path}>{file.filename} · {fmt(file.size_bytes)} · {file.folder}</option>)}
      </select></label>
      {selected && <small className="tg-file-detail">{files.find((file) => file.path === selected)?.path}</small>}
      <button type="button" className="btn btn-primary" disabled={busy || !status?.group_target_configured || !selected} onClick={() => void send()}><Send size={14} /> {busy ? "Mengirim…" : "Kirim ke Telegram Group"}</button>
      {!files.length && <p className="tg-empty">Belum ada MP4/MOV pada folder hasil ekspor. Selesaikan ekspor Trimmer/Compiler terlebih dahulu.</p>}
    </div>
    <div className="tg-jobs"><h3>Riwayat pengiriman Telegram</h3><div className="uaip-table-wrap"><table><thead><tr><th>File / Job</th><th>Status</th><th>Ukuran</th><th>Bagian</th><th>Waktu</th><th>Catatan</th></tr></thead><tbody>
      {jobs.map((job) => <tr key={job.job_id}><td><b>{job.filename}</b><small>{job.job_id}</small></td><td><State value={job.status} /></td><td>{fmt(job.size_bytes || 0)}</td><td>{job.parts || 1}</td><td>{when(job.sent_at || job.created_at)}</td><td>{job.reason || "—"}</td></tr>)}
      {!jobs.length && <tr><td colSpan="6" className="uaip-empty">Belum ada riwayat pengiriman.</td></tr>}
    </tbody></table></div></div>
  </section>;
}
