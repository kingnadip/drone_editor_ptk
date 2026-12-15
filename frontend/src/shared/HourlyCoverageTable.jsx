import { useEffect, useMemo, useState } from 'react';
import './hourly-coverage.css';

const HOURS = Array.from({ length: 24 }, (_, hour) => hour);
const MASTER_NODE_COUNT = 92;
const AUTO_REFRESH_MS = 60_000;
const REGISTRY_REFRESH_MS = 30_000;
const jakartaDate = () => new Intl.DateTimeFormat('en-CA', {
  timeZone: 'Asia/Jakarta', year: 'numeric', month: '2-digit', day: '2-digit',
}).format(new Date());
const fmt = value => new Date(`${value}T00:00:00+07:00`).toLocaleDateString('id-ID', {
  timeZone: 'Asia/Jakarta', day: '2-digit', month: 'long', year: 'numeric',
});

async function loadCoverage(date, signal) {
  const query = date ? `?date=${encodeURIComponent(date)}` : '';
  const response = await fetch(`/api/v2/monitoring/hourly-ui${query}`, { cache: 'no-store', signal });
  const payload = await response.json();
  if (!response.ok) throw new Error(typeof payload.detail === 'string' ? payload.detail : `HTTP ${response.status}`);
  return payload;
}

export default function HourlyCoverageTable() {
  const [date, setDate] = useState(jakartaDate);
  const [payload, setPayload] = useState(null);
  const [registry, setRegistry] = useState(null);
  const [registryError, setRegistryError] = useState('');
  const [registryToken, setRegistryToken] = useState(0);
  const [newNode, setNewNode] = useState('');
  const [adding, setAdding] = useState(false);
  const [addError, setAddError] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [refreshToken, setRefreshToken] = useState(0);
  const [lastUpdatedAt, setLastUpdatedAt] = useState(null);

  useEffect(() => {
    let active = true, controller = null;
    const refreshRegistry = async () => {
      if (!active || controller) return;
      controller = new AbortController();
      const current = controller;
      const timeout = window.setTimeout(() => current.abort(), 10000);
      try {
        const response = await fetch('/api/v2/monitoring/registry', { cache: 'no-store', signal: current.signal });
        if (!response.ok) throw new Error(`Registry HTTP ${response.status}`);
        const result = await response.json();
        if (!Array.isArray(result.nodes)) throw new Error('Registry tidak valid');
        if (active) { setRegistry(result); setRegistryError(''); }
      } catch (err) { if (active) setRegistryError(err.name === 'AbortError' ? 'Registry melewati batas waktu.' : err.message); }
      finally { window.clearTimeout(timeout); controller = null; }
    };
    const restore = () => { if (!document.hidden) void refreshRegistry(); };
    void refreshRegistry();
    const timer = window.setInterval(refreshRegistry, REGISTRY_REFRESH_MS);
    document.addEventListener('visibilitychange', restore);
    window.addEventListener('online', restore); window.addEventListener('focus', restore);
    return () => { active = false; window.clearInterval(timer); controller?.abort(); document.removeEventListener('visibilitychange', restore); window.removeEventListener('online', restore); window.removeEventListener('focus', restore); };
  }, [registryToken]);

  const addNode = async event => {
    event.preventDefault(); if (!newNode.trim() || adding) return;
    setAdding(true); setAddError('');
    try {
      const response = await fetch('/api/v2/multipc/nodes/add', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name: newNode.trim(), priority: false }), signal: AbortSignal.timeout(15000) });
      const result = await response.json();
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : `HTTP ${response.status}`);
      setNewNode(''); setRegistryToken(v => v + 1); setRefreshToken(v => v + 1);
    } catch (err) { setAddError(err.message || 'Penambahan simpul gagal; periksa registry sebelum mengulang.'); }
    finally { setAdding(false); }
  };

  useEffect(() => {
    let active = true;
    let controller;
    let lastRefreshAt = 0;
    const refresh = async (force = false) => {
      if (controller || (!force && Date.now() - lastRefreshAt < AUTO_REFRESH_MS)) return;
      lastRefreshAt = Date.now();
      controller = new AbortController();
      const current = controller;
      const timeout = window.setTimeout(() => current.abort(), 25000);
      setBusy(true);
      try {
        const data = await loadCoverage(date, controller.signal);
        if (active) {
          if (['ready', 'stale'].includes(data.snapshot_status)) {
            setPayload(data); setError(data.snapshot_status === 'stale' ? 'Snapshot terakhir, pembaruan berjalan.' : '');
            if (data.snapshot_status === 'ready') setLastUpdatedAt(new Date());
          } else {
            setError(data.snapshot_status === 'error' ? 'Proyeksi laporan gagal; retry otomatis.' : 'Proyeksi laporan sedang disiapkan.');
            lastRefreshAt = 0;
          }
        }
      } catch (err) {
        if (active) setError(err.name === 'AbortError' ? 'Pembaruan laporan melewati batas 25 detik.' : err.message || 'Gagal memuat pemantauan per jam.');
      } finally {
        window.clearTimeout(timeout);
        controller = null;
        if (active) setBusy(false);
      }
    };
    void refresh(true);
    let lastForegroundAt = 0;
    const onRestore = () => { if (!document.hidden && Date.now() - lastForegroundAt >= 1500) { lastForegroundAt = Date.now(); void refresh(true); } };
    const timer = window.setInterval(() => { void refresh(); }, 15000);
    document.addEventListener('visibilitychange', onRestore);
    window.addEventListener('focus', onRestore);
    window.addEventListener('pageshow', onRestore);
    window.addEventListener('online', onRestore);
    return () => { active = false; window.clearInterval(timer); document.removeEventListener('visibilitychange', onRestore); window.removeEventListener('focus', onRestore); window.removeEventListener('pageshow', onRestore); window.removeEventListener('online', onRestore); controller?.abort(); };
  }, [date, refreshToken]);

  const coverage = payload?.date === date ? payload : null;
  const rows = useMemo(() => {
    const actual = new Map((coverage?.rows || []).map(row => [row.name, row]));
    if (!registry?.nodes) return coverage?.rows || [];
    return registry.nodes.map(node => ({ ...node, ...(actual.get(node.name) || {}), coverage_pending: !actual.has(node.name) }));
  }, [registry, coverage]);
  const dates = useMemo(() => {
    const values = new Set([jakartaDate(), ...(payload?.available_dates || [])]);
    return [...values].sort((a, b) => b.localeCompare(a));
  }, [payload]);
  const uniqueRowCount = new Set(rows.map(row => String(row.name || '').normalize('NFKC').toLocaleLowerCase('id-ID').replace(/[^a-z0-9]+/g, ''))).size;
  const registryMismatch = Boolean(registry) && (Number(registry.master_node_count) !== MASTER_NODE_COUNT || uniqueRowCount !== rows.length);
  const lastUpdatedLabel = lastUpdatedAt ? new Intl.DateTimeFormat('id-ID', { timeZone: 'Asia/Jakarta', hour: '2-digit', minute: '2-digit', second: '2-digit' }).format(lastUpdatedAt) : 'belum ada';
  const totals = useMemo(() => {
    const hours = Array(24).fill(0);
    let total = 0;
    for (const row of rows) {
      const values = row.reported_hours || Array(24).fill(0);
      values.forEach((value, index) => { hours[index] += Number(value) || 0; });
      total += Number(row.reported_total) || 0;
    }
    return { hours, total };
  }, [rows]);

  return <section className="hct-panel" aria-label="Pemantauan penerimaan video per simpul dan jam">
    <header className="hct-head">
      <div><h3>Pemantauan Video per Simpul dan Jam</h3>
        <p>Target pencatatan: satu video untuk satu simpul unik pada setiap slot jam. Laporan yang diterima, video sumber, analisis, dan ekspor tetap dibedakan.</p></div>
      <span className={`hct-state ${error || registryMismatch ? 'is-error' : ''}`} role="status">{error ? 'Gangguan koneksi API' : busy ? 'Memperbarui…' : `Auto-refresh 60 detik · update ${lastUpdatedLabel} WIB`}</span>
    </header>
    <div className="hct-controls">
      <label>Tanggal pemantauan
        <input type="date" min="2000-01-01" max="2050-12-31" value={date} list="hct-available-dates" onChange={event => setDate(event.target.value)} aria-label="Pilih tanggal kalender pemantauan" />
        <datalist id="hct-available-dates">
          {dates.map(value => <option key={value} value={value}>{fmt(value)}</option>)}
        </datalist>
      </label>
      <span>{payload?.timezone || 'Asia/Jakarta'} · {rows.length} simpul aktif · {registry?.master_node_count ?? MASTER_NODE_COUNT} bawaan · {registry?.custom_node_count ?? "—"} tambahan · {coverage ? totals.total : "—"} slot simpul-jam terlapor</span>
      <button type="button" onClick={() => setRefreshToken(value => value + 1)} disabled={busy}>Muat ulang</button>
      <a href={`/api/v2/monitoring/hourly.csv?date=${encodeURIComponent(date)}&mode=received`}>Unduh CSV</a>
    </div>
    {registry?.can_edit && <form className="hct-controls" onSubmit={addNode}><label>Nama simpul tambahan<input value={newNode} onChange={e=>setNewNode(e.target.value)} maxLength={200} required /></label><button type="submit" disabled={adding || !newNode.trim()}>{adding ? 'Menyimpan…' : 'Tambah simpul'}</button></form>}
    {addError && <p className="hct-error" role="alert">{addError}</p>}
    {registryError && <p className="hct-error" role="alert">{registryError}. Registry terakhir tetap ditampilkan.</p>}
    {!coverage && <p role="status">Daftar simpul tidak menunggu data laporan. Tanda — berarti data belum tersedia, bukan nol laporan.</p>}
    {error && <p className="hct-error" role="alert">{error}. Data terakhir yang berhasil dimuat tetap ditampilkan.</p>}
    {registryMismatch && <p className="hct-error" role="alert">Registry tidak konsisten: master bawaan harus 92 dan seluruh nama aktif harus unik. Simpul tambahan diperbolehkan.</p>}
    <div className="hct-table-wrap" role="region" aria-label="Tabel cakupan per jam; geser horizontal untuk melihat semua jam" tabIndex={0}>
      <table className="hct-table">
        <thead><tr><th scope="col">Lokasi Pantau Drone</th><th scope="col">Total</th>{HOURS.map(hour => <th scope="col" key={hour}>{String(hour).padStart(2, '0')}–{String(hour + 1).padStart(2, '0')}</th>)}</tr></thead>
        <tbody>
          {rows.map(row => <tr key={row.name} className={row.priority || row.critical ? 'is-priority' : ''}>
            <th scope="row"><span>{row.name}</span>{row.priority && <small>Prioritas</small>}{row.critical && <small>Kritis</small>}{row.legacy_retained && <small>Historis</small>}</th>
            <td className="hct-total">{row.coverage_pending ? "—" : Number(row.reported_total) || 0}</td>
            {(row.reported_hours || Array(24).fill(0)).map((value, index) => {
              const links = row.links_by_hour?.[index] || [];
              const primary = links[0];
              const label = primary?.label || `Video ${row.name} pukul ${String(index).padStart(2, '0')}.00`;
              return <td key={index} className={Number(value) ? 'has-report' : ''}>
                {Number(value) && links.length
                  ? <span className="hct-cell-links">{links.map((link, linkIndex) => link?.url
                    ? <a className="hct-source-link" key={`${link.url}-${linkIndex}`} href={link.url} target="_blank" rel="noopener noreferrer"
                        title={link.label || label}>{linkIndex === 0 ? Number(value) : `+${linkIndex}`}</a>
                    : null)}</span>
                  : (row.coverage_pending ? "—" : Number(value) || 0)}
              </td>;
            })}
          </tr>)}
          {!rows.length && <tr><td colSpan={26}>Menunggu registry lokal atau data laporan.</td></tr>}
        </tbody>
        <tfoot><tr><th scope="row">Total seluruh simpul</th><td className="hct-total">{coverage && !rows.some(row => row.coverage_pending) ? totals.total : "—"}</td>{totals.hours.map((value, index) => <td key={index}>{coverage && !rows.some(row => row.coverage_pending) ? value : "—"}</td>)}</tr></tfoot>
      </table>
    </div>
    <p className="hct-footnote">Registry lokal diperbarui setiap 30 detik, laporan setiap 60 detik jika Chrome mengizinkan timer; kembali ke tab atau fokus jendela memicu pemuatan segera. Setiap angka pada sel yang memiliki tautan membuka URL sumber terkait; tautan tambahan ditampilkan sebagai +1, +2, dan seterusnya. Angka per jam menunjukkan ada/tidaknya satu laporan atau rekaman untuk simpul tersebut pada jam terkait (maksimum 1 per simpul-jam). Status <b>live</b> dihitung sebagai laporan, tetapi tidak diunduh sampai arsip/replay tersedia. Kolom ini bukan jumlah ekspor maupun jumlah analisis selesai.</p>
  </section>;
}
