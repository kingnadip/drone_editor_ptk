import {useEffect,useState} from 'react';
import './uaip-control-plane.css';

async function api(path,body){
  const response=await fetch('/api/v2'+path,body===undefined?{}:{
    method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)
  });
  const payload=await response.json();
  if(!response.ok)throw Error(typeof payload.detail==='string'?payload.detail:JSON.stringify(payload.detail));
  return payload;
}

const FIELDS=[['interval_minutes','Interval maintenance (menit)',5,120],['backup_hour','Mulai backup (jam WIB)',0,23],['disk_free_gib','Minimum ruang disk backup (GiB)',2,500],['backup_budget_seconds','Batas waktu per DB (detik)',15,300],['report_hour','Laporan harian (jam WIB)',0,23],['alert_cooldown_minutes','Jeda alert ulang (menit)',15,1440],['watchdog_seconds','Interval health check (detik)',15,300],['watchdog_misses','Gagal berturut-turut sebelum restart',2,10],['watchdog_alert_after','Jumlah kegagalan sebelum lapor',2,10],['scratch_retention_days','Umur scratch backup terhenti (hari)',2,30],['planning_days','Horizon perencanaan storage (hari)',7,3650]];
async function put(path,body){const r=await fetch('/api/v2'+path,{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});const d=await r.json();if(!r.ok)throw Error(typeof d.detail==='string'?d.detail:'Gagal menyimpan');return d;}
function MaintenanceSettings(){
  const [policy,setPolicy]=useState(null),[note,setNote]=useState(''),[busy,setBusy]=useState(false);
  useEffect(()=>{api('/operations/maintenance/policy').then(setPolicy).catch(e=>setNote(e.message));},[]);
  async function act(fn){setBusy(true);setNote('');try{await fn();}catch(e){setNote(e.message);}finally{setBusy(false);}}
  if(!policy)return <section className="uaip-panel"><p role="status">{note||'Memuat kebijakan maintenance…'}</p></section>;
  return <section className="uaip-panel ops-settings"><h2>Kebijakan maintenance 24/7</h2><p>Backup online satu database per siklus. Tidak ada penghapusan file pengguna atau reboot paksa.</p><div className="ops-fields">{FIELDS.map(([key,label,min,max])=><label key={key}>{label}<input type="number" min={min} max={max} step="1" value={policy[key]} onChange={e=>setPolicy(p=>({...p,[key]:e.target.value===''?'':Number(e.target.value)}))}/></label>)}</div><label className="ops-check"><input type="checkbox" checked={policy.report_enabled} onChange={e=>setPolicy(p=>({...p,report_enabled:e.target.checked}))}/> Kirim ringkasan Telegram harian</label><div className="ops-actions"><button className="btn btn-primary" disabled={busy} onClick={()=>act(async()=>{setPolicy(await put('/operations/maintenance/policy',policy));setNote('Kebijakan tersimpan. Berlaku pada siklus berikutnya.');})}>Simpan kebijakan</button><button className="btn" disabled={busy} onClick={()=>act(async()=>{const r=await api('/operations/maintenance/cleanup',{});setNote(r.status==='already_running'?'Maintenance sedang berjalan.':`Dry run: ${r.eligible} kandidat; tidak ada file dihapus.`);})}>Dry run cleaner</button></div><p>File sumber, aset, model, proyek dan backup historis dipertahankan.</p><p role="status">{note}</p></section>;
}

function TelegramSettings(){
  const [tele,setTele]=useState(null),[token,setToken]=useState(''),[note,setNote]=useState(''),[busy,setBusy]=useState(false),[probe,setProbe]=useState(null),[dirty,setDirty]=useState(false),[show,setShow]=useState(false),[confirmDisconnect,setConfirmDisconnect]=useState(false),[reporting,setReporting]=useState(null);
  async function load(){try{const [t,r]=await Promise.all([api('/operations/telegram'),api('/operations/reporting/status')]);setTele(t);setReporting(r);setDirty(false);setNote('');}catch(e){setNote(e.message);}}
  useEffect(()=>{void load();},[]);
  async function act(fn){setBusy(true);setNote('');try{await fn();}catch(e){setNote(e.message);}finally{setBusy(false);}}
  if(!tele)return <section className="uaip-panel ops-settings"><p role="status">{note||'Memuat Telegram…'}</p><button className="btn" onClick={load}>Muat ulang</button></section>;
  const draft=()=>({token:token.trim(),chat_id:(tele.chat_id||'').trim(),group_chat_id:(tele.group_chat_id||'').trim(),topic_id:(tele.topic_id||'').trim()});
  return <section className="uaip-panel ops-settings ops-telegram"><div><h2>Koneksi Telegram Bot</h2><p>Pengiriman laporan keluar saja. Token dilindungi Windows DPAPI CurrentUser; tidak disimpan di browser.</p></div>
    <div className="uaip-panel ops-settings"><h3>Telegram Reporting Engine</h3><p>Outbox persisten di SQLite. Paket Downloader, Trimmer, dan Editing dijadwalkan setiap jam; notifikasi kejadian dikirim melalui antrean dengan retry.</p><div className="uaip-hardware-grid"><div><span>Pending</span><b>{reporting?.outbox?.pending||0}</b></div><div><span>Retry</span><b>{reporting?.outbox?.retry||0}</b></div><div><span>Terkirim</span><b>{reporting?.outbox?.sent||0}</b></div><div><span>Jadwal</span><b>Setiap jam · menit 05</b></div></div><div className="table-wrap"><table className="table"><thead><tr><th>Bucket</th><th>Paket</th><th>Status</th><th>File</th><th>Ukuran</th><th>Catatan</th></tr></thead><tbody>{(reporting?.runs||[]).map((r,i)=><tr key={`${r.bucket}-${r.kind}-${i}`}><td>{r.bucket}</td><td>{r.kind}</td><td>{r.state}</td><td>{r.files||0}</td><td>{r.bytes?`${(r.bytes/1048576).toFixed(1)} MB`:'—'}</td><td>{r.last_error||'—'}</td></tr>)}</tbody></table></div></div>
    <div className="uaip-hardware-grid"><div><span>Kredensial</span><b>{tele.configured?'Tersimpan':'Belum tersedia'}</b></div><div><span>Pelaporan otomatis</span><b>{tele.enabled?'Aktif':'Nonaktif'}</b></div><div><span>Tujuan grup</span><b>{tele.group_target_configured?'Tersedia':'Belum dikonfigurasi'}</b></div><div><span>Tujuan aktif</span><b>{tele.target_count||0}</b></div><div><span>Draft</span><b>{dirty?'Belum disimpan':'Tidak berubah'}</b></div><div><span>Koneksi</span><b>{probe?(probe.ok?'Tujuan teruji':'Gagal uji'):'Belum diuji'}</b></div></div>
    <div className="ops-fields"><label>Bot Token (API key)<input type="password" autoComplete="new-password" maxLength="256" value={token} placeholder={tele.configured?'Tersimpan · kosongkan untuk mempertahankan':'Token dari BotFather'} onChange={e=>{setToken(e.target.value);setDirty(true);setProbe(null);}}/></label><label>Chat ID utama / pribadi<input type="text" maxLength="32" value={tele.chat_id||''} onChange={e=>{setTele(t=>({...t,chat_id:e.target.value}));setDirty(true);setProbe(null);}} placeholder="Opsional, mis. -100… atau ID pribadi"/></label><label>Chat ID grup operasional<input type="text" maxLength="32" value={tele.group_chat_id||''} onChange={e=>{setTele(t=>({...t,group_chat_id:e.target.value}));setDirty(true);setProbe(null);}} placeholder="ID grup/supergroup, biasanya -100…"/></label><label>Topic / message_thread_id (opsional)<input type="text" maxLength="32" value={tele.topic_id||''} onChange={e=>{setTele(t=>({...t,topic_id:e.target.value}));setDirty(true);setProbe(null);}} placeholder="Kosongkan bila grup tidak memakai Topics"/></label></div>
    <label className="ops-check"><input type="checkbox" checked={tele.enabled} onChange={e=>{setTele(t=>({...t,enabled:e.target.checked}));setDirty(true);}}/> Aktifkan pengiriman Telegram</label>
    <div className="ops-actions"><button className="btn" disabled={busy} onClick={()=>act(async()=>{setProbe(await api('/operations/telegram/diagnose',draft()));})}>Uji koneksi token & chat</button><button className="btn btn-primary" disabled={busy} onClick={()=>act(async()=>{await put('/operations/telegram',{...draft(),enabled:tele.enabled});setToken('');setTele(await api('/operations/telegram'));setDirty(false);setNote('Konfigurasi tersimpan. Jalankan pesan uji.');})}>Simpan Telegram</button><button className="btn" disabled={busy||dirty||!tele.configured||!tele.enabled} onClick={()=>act(async()=>{const result=await api('/operations/telegram/test',{});setProbe({...result,stage:'send_test'});setNote(result.ok?`Pesan uji terkirim ke ${result.sent} tujuan.`:`Pesan uji berhasil ke ${result.sent||0} tujuan; ${result.failed||0} tujuan gagal. Periksa rincian di bawah.`);})}>Kirim pesan uji</button><button className="btn btn-danger" disabled={busy||(!tele.configured&&!tele.enabled)} onClick={()=>setConfirmDisconnect(true)}>Putuskan koneksi & hapus kredensial</button></div>
    {confirmDisconnect&&<div className="modal-backdrop" role="presentation" onMouseDown={e=>{if(e.target===e.currentTarget&&!busy)setConfirmDisconnect(false);}}><section className="modal" role="alertdialog" aria-modal="true" aria-labelledby="telegram-disconnect-title"><header className="modal-head"><h3 id="telegram-disconnect-title">Putuskan koneksi Telegram?</h3><button type="button" className="btn-icon" disabled={busy} onClick={()=>setConfirmDisconnect(false)} aria-label="Tutup">×</button></header><div className="modal-body"><p>Token bot dan Chat ID yang tersimpan akan dihapus. Riwayat alert, laporan, antrean lokal, dan paket ZIP tetap dipertahankan. Pengiriman otomatis berhenti sampai bot dikonfigurasi kembali.</p></div><footer className="modal-foot"><button type="button" className="btn" disabled={busy} onClick={()=>setConfirmDisconnect(false)}>Batal</button><button type="button" className="btn btn-danger" disabled={busy} onClick={()=>act(async()=>{await api('/operations/telegram/disconnect',{});setToken('');setProbe(null);setConfirmDisconnect(false);await load();setNote('Koneksi Telegram diputus; token dan Chat ID lokal dihapus.');})}>{busy?'Memutuskan…':'Putuskan koneksi'}</button></footer></section></div>}
    {probe&&<div className={'notice '+(probe.ok?'notice-info':'notice-err')} role="status">{probe.stage==='send_test'?`Pesan uji: ${probe.sent||0} terkirim · ${probe.failed||0} gagal. ${(probe.targets||[]).map(x=>`${x.label}: ${x.ok?'terkirim':'gagal '+(x.reason||'tidak diketahui')}`).join(' · ')}. ${probe.note||''}`:probe.ok?`Bot @${probe.bot_username||'terverifikasi'} · ${(probe.targets||[]).map(x=>`${x.label}: ${x.chat_type} ${x.chat_title||''} · bot ${x.bot_status||'terverifikasi'} (${x.ok?'valid':'gagal '+x.reason})`).join(' · ')}. ${probe.note}`:`Gagal tahap ${probe.stage}: ${probe.reason}. ${(probe.targets||[]).map(x=>`${x.label}: ${x.ok?'valid':'gagal '+(x.reason||'tidak diketahui')}`).join(' · ')}. Periksa token, keanggotaan bot, Chat ID, izin, dan jaringan sesuai tahap.`}</div>}
    <p role="status">{note}</p><details open={show} onToggle={e=>setShow(e.currentTarget.open)}><summary>Petunjuk koneksi</summary><ol><li>Buat bot melalui <a href="https://t.me/BotFather" target="_blank" rel="noreferrer">BotFather</a>.</li><li>Tambahkan bot ke grup pelaporan dan izinkan mengirim pesan.</li><li>Isi Chat ID utama/pribadi dan Chat ID grup secara terpisah. Grup supergroup biasanya memakai ID negatif dengan awalan -100.</li><li>Untuk grup Topics, isi Topic ID agar laporan masuk ke topik yang benar. Pastikan bot dapat mengirim pesan ke grup dan topic tersebut.</li><li>Gunakan scripts/ops/configure_telegram.ps1 sebagai bantuan mendapatkan Chat ID bila diperlukan.</li><li>Uji koneksi, simpan, aktifkan pengiriman, lalu kirim pesan uji.</li></ol><p>Laporan Telegram menggunakan outbox SQLite persisten, retry adaptif, ZIP Downloader/Trimmer/Editing per jam, dan notifikasi kegagalan. Bot ini hanya untuk pelaporan keluar; tidak menerima perintah remote.</p></details>
  </section>;
}

export default function UAIPOperations(){
  const [data,setData]=useState(null);
  const [tab,setTab]=useState('maintenance');
  const [error,setError]=useState('');
  const [busy,setBusy]=useState(false);
  async function load(){
    try{setData(await api('/operations/status'));setError('');}
    catch(e){setError(e.message);}
  }
  useEffect(()=>{
    let inFlight=false,lastForegroundAt=0;
    const tick=async()=>{if(inFlight)return;inFlight=true;try{await load();}finally{inFlight=false;}};
    const onRestore=()=>{if(Date.now()-lastForegroundAt<1500)return;lastForegroundAt=Date.now();void tick();};
    void tick();
    const timer=setInterval(()=>{void tick();},30000);
    document.addEventListener('visibilitychange',onRestore);window.addEventListener('focus',onRestore);window.addEventListener('pageshow',onRestore);window.addEventListener('online',onRestore);
    return()=>{clearInterval(timer);document.removeEventListener('visibilitychange',onRestore);window.removeEventListener('focus',onRestore);window.removeEventListener('pageshow',onRestore);window.removeEventListener('online',onRestore);};
  },[]);
  async function runMaintenance(){
    setBusy(true);
    try{await api('/operations/maintenance',{});await load();}
    catch(e){setError(e.message);}
    finally{setBusy(false);}
  }
  const maintenance=data?.maintenance||{};
  const resources=data?.resources?.summary||{};
  const throughput=data?.throughput||{};
  return <div className="page uaip-page">
    <div className="uaip-heading-row">
      <div><h1>Pusat Operasi</h1><p>Maintenance 24/7 dan koneksi Telegram Bot.</p></div>
      <button className="btn" onClick={load}>Refresh</button>
    </div>
    <nav className="ops-actions" aria-label="Bagian Pusat Operasi"><button className={tab==='maintenance'?'btn btn-primary':'btn'} aria-pressed={tab==='maintenance'} onClick={()=>setTab('maintenance')}>Maintenance 24/7</button><button className={tab==='telegram'?'btn btn-primary':'btn'} aria-pressed={tab==='telegram'} onClick={()=>setTab('telegram')}>Koneksi Telegram Bot</button></nav>
    {tab==='maintenance'&&error&&<div className="notice notice-err">{error}</div>}
    <div className="ops-tab-content" hidden={tab!=='maintenance'}>
    <section className="uaip-panel">
      <div className="uaip-hardware-grid">
        <div><span>Status maintenance</span><b>{maintenance.status||'—'}</b></div>
        <div><span>RAM bebas</span><b>{resources.available_ram_gb??'—'} GB</b></div>
        <div><span>CPU</span><b>{resources.cpu_load_percent??'—'}%</b></div>
        <div><span>Disk bebas</span><b>{maintenance.disk_free_bytes?(maintenance.disk_free_bytes/2**30).toFixed(1)+' GiB':'—'}</b></div>
      </div>
      <p>Throughput analisis: {throughput.unique_nodes_processed??'belum tersedia'} simpul master unik pada 60 menit terakhir. Final export: {throughput.unique_nodes_exported??'belum tersedia'} simpul unik. Kedua metrik terpisah; target analisis 24 simpul unik/jam (atau jumlah simpul master bila terdaftar kurang dari 24), bukan SLA yang dijamin.</p>
      <p>Artifact Registry: {data?.recent_artifacts?.length??0} artefak terbaru (maksimal 10).</p>
      <p>Backup terverifikasi hari ini: {Object.keys(maintenance.verified_today||{}).length} · Tertunda: {(maintenance.pending||[]).length} · Scratch dibersihkan: {maintenance.files_removed??0}.</p><p>Estimasi ruang backup {maintenance.backup_planning_days??'—'} hari: {maintenance.backup_estimate_future_bytes!=null?(maintenance.backup_estimate_future_bytes/2**30).toFixed(2)+' GiB':'—'} (hanya database, tidak termasuk video/model).</p><details><summary>Detail lokasi backup</summary><p>{(maintenance.backups||[]).join(' · ')||'Belum tercatat'}</p></details>
      {(maintenance.alerts||[]).map((alert)=><p key={alert}>{alert}</p>)}
      <button className="btn btn-primary" disabled={busy} onClick={runMaintenance}>{busy?'Menjalankan…':'Jalankan maintenance'}</button>
    </section>
    <MaintenanceSettings/>
    </div>
    <div className="ops-tab-content" hidden={tab!=='telegram'}><TelegramSettings/></div>
  </div>;
}
