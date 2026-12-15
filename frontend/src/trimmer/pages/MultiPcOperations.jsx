import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Card, Empty, ErrorBox, Loading, Notice, StatusBadge } from "../components/ui.jsx";

const BASE = "/api/v2/multipc";
async function request(path, body, timeoutMs = body === undefined ? 8000 : 120000) {
  const timeoutSignal = typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function"
    ? AbortSignal.timeout(timeoutMs) : undefined;
  const response = await fetch(BASE + path, body === undefined ? { cache: "no-store", ...(timeoutSignal ? { signal: timeoutSignal } : {}) } : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    ...(timeoutSignal ? { signal: timeoutSignal } : {}),
  });
  const text = await response.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = { detail: text }; }
  if (!response.ok) throw new Error(typeof data?.detail === "string" ? data.detail : `HTTP ${response.status}`);
  return data;
}
function downloadJson(filename, value) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(value, null, 2)], { type: "application/json" }));
  const anchor = document.createElement("a"); anchor.href = url; anchor.download = filename; anchor.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
function safeManifest(value) {
  try { const parsed = JSON.parse(value || "{}"); return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null; }
  catch { return null; }
}

export default function MultiPcOperations() {
  const [transferData,setTransferData]=useState(null),[transferProject,setTransferProject]=useState(''),[transferTarget,setTransferTarget]=useState('');
  async function loadTransfers(){setTransferData(await request('/transfers'));}
  async function transferAction(action,data){await run('Operasi transfer selesai.',async()=>{const result=await request('/transfers/'+action,data);await loadTransfers();return result;});}
  const [registry,setRegistry]=useState(null),[replication,setReplication]=useState(null),[maintenanceDigest,setMaintenanceDigest]=useState(null);
  async function loadRegistry(){
    const results = await Promise.allSettled([request("/registry"),request("/replication"),request("/maintenance-digest")]);
    if(results[0].status==="fulfilled")setRegistry(results[0].value);
    if(results[1].status==="fulfilled")setReplication(results[1].value);
    if(results[2].status==="fulfilled")setMaintenanceDigest(results[2].value);
    const failed=results.filter(x=>x.status==="rejected");
    if(failed.length)throw new Error(failed.map(x=>x.reason?.message||"registry status unavailable").join(" · "));
  }
  const [status, setStatus] = useState(null);
  const configLoadedRef = useRef(false);
  const draftLoadedRef = useRef(false);
  const refreshingRef = useRef(false);
  const lastRegistryRefreshRef = useRef(0);
  const [draftMeta, setDraftMeta] = useState(null);
  const [summary, setSummary] = useState(null);
  const [catalog, setCatalog] = useState({ projects: [], monitoring: [] });
  const [nodeRegistry,setNodeRegistry]=useState({nodes:[],registered_nodes:0,priority_count:0,nonpriority_count:0});
  const canEditNodeRegistry = typeof nodeRegistry.can_edit === "boolean" ? nodeRegistry.can_edit : (status?.mode === "independent" || status?.identity?.id === status?.coordinator);
  const [nodeName,setNodeName]=useState('');
  const [nodePriority,setNodePriority]=useState(false);
  const [nodeAlias,setNodeAlias]=useState('');
  const [nodeAliasCanonical,setNodeAliasCanonical]=useState('');
  const [localThroughput, setLocalThroughput] = useState(null);
  const [mode, setMode] = useState("independent");
  const [folder, setFolder] = useState("");
  const [manifestText, setManifestText] = useState("");
  const [memberId, setMemberId] = useState("");
  const [memberName, setMemberName] = useState("");
  const [shadowTarget, setShadowTarget] = useState("");
  useEffect(()=>{if(!shadowTarget&&status?.coordinator_authority?.recommended_shadow)setShadowTarget(status.coordinator_authority.recommended_shadow)},[shadowTarget,status?.coordinator_authority?.recommended_shadow]);
  const [day, setDay] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [summaryError, setSummaryError] = useState("");
  const [message, setMessage] = useState("");
  const [progressDraft, setProgressDraft] = useState(null);
  const manifest = useMemo(() => safeManifest(manifestText), [manifestText]);

  const refresh = useCallback(async () => {
    if (refreshingRef.current) return;
    refreshingRef.current = true;
    const failures = [];
    try {
      const throughputRequest = async () => {
        const timeoutSignal = typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function"
          ? AbortSignal.timeout(8000) : undefined;
        const response = await fetch("/api/v2/operations/throughput", { cache: "no-store", ...(timeoutSignal ? { signal: timeoutSignal } : {}) });
        const value = await response.json();
        if (!response.ok) throw new Error(value.detail || `HTTP ${response.status}`);
        return value;
      };
      const primary = await Promise.allSettled([request("/status"), request("/catalog"), throughputRequest(), request("/nodes")]);
      const [s, c, t, n] = primary.map((result, index) => {
        if (result.status === "fulfilled") return result.value;
        const names = ["status", "catalog", "throughput", "node registry"];
        failures.push(`${names[index]}: ${result.reason?.message || result.reason || "request gagal"}`);
        return null;
      });
      if (s) {
        setStatus(s);
        if (!configLoadedRef.current) {
          setMode(s.mode || "independent");
          setFolder(s.folder || "");
          configLoadedRef.current = true;
        }
      }
      if (c) setCatalog(c || { projects: [], monitoring: [] });
      if (t) setLocalThroughput(t);
      if (n) setNodeRegistry(n || {nodes:[]});

      const query = day ? `?day=${encodeURIComponent(day)}` : "";
      const secondaryTasks = [request(`/summary${query}`)];
      const secondaryNames = ["summary"];
      const wantsRegistry = s?.mode === "folder" && Date.now() - lastRegistryRefreshRef.current > 60000;
      if (wantsRegistry) {
        secondaryTasks.push(loadRegistry());
        secondaryNames.push("cluster registry");
      }
      if (!draftLoadedRef.current) {
        secondaryTasks.push(request("/manifest/draft"));
        secondaryNames.push("manifest draft");
      }
      const secondary = await Promise.allSettled(secondaryTasks);
      secondary.forEach((result, index) => {
        if (result.status === "rejected") {
          const detail = result.reason?.message || result.reason || "request gagal";
          failures.push(`${secondaryNames[index]}: ${detail}`);
          if (secondaryNames[index] === "summary") setSummaryError(String(detail));
          return;
        }
        if (secondaryNames[index] === "summary") { setSummary(result.value); setSummaryError(""); }
        if (secondaryNames[index] === "cluster registry") lastRegistryRefreshRef.current = Date.now();
        if (secondaryNames[index] === "manifest draft") {
          const draft = result.value;
          if (draft.exists && draft.manifest) {
            setManifestText(JSON.stringify(draft.manifest, null, 2));
            setDraftMeta({ revision: draft.revision, sha256: draft.sha256, updated_at: draft.updated_at });
          }
          draftLoadedRef.current = true;
        }
      });
      setError(failures.length ? `Sebagian data multi-PC belum tersedia: ${failures.join(" · ")}` : "");
    } catch (e) {
      setError(e.message || String(e));
    } finally {
      refreshingRef.current = false;
    }
  }, [day]);

  useEffect(()=>{if(!nodeAliasCanonical&&nodeRegistry.nodes?.length)setNodeAliasCanonical(nodeRegistry.nodes[0].name);},[nodeAliasCanonical,nodeRegistry]);

  useEffect(() => {
    let inFlight = false;
    let lastForegroundAt = 0;
    const tick = async () => {
      if (inFlight) return;
      inFlight = true;
      try { await refresh(); } finally { inFlight = false; }
    };
    const onRestore = () => {
      if (document.visibilityState === "hidden" || Date.now() - lastForegroundAt < 1500) return;
      lastForegroundAt = Date.now();
      void tick();
    };
    void tick();
    const timer = window.setInterval(() => { if (document.visibilityState === "visible") void tick(); }, 30000);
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
  }, [refresh]);

  async function run(label, fn) {
    if (busy) return;
    setBusy(true); setError(""); setMessage("");
    try { const result = await fn(); setMessage(result?.operator_message || label); if (result !== undefined) setProgressDraft(result); await refresh(); return result; }
    catch (e) { setError(e.message || String(e)); return undefined; }
    finally { setBusy(false); }
  }

  async function addNode() {
    const name=nodeName.trim();
    if(!name){setError('Nama simpul wajib diisi.');return;}
    await run('Simpul tambahan berhasil didaftarkan.',async()=>{const result=await request('/nodes/add',{name,priority:nodePriority});setNodeName('');setNodePriority(false);return {...result,operator_message:result.created_node?`Simpul tambahan ${result.created_node.name} berhasil disimpan${result.created_node.priority?' sekaligus dijadikan prioritas':''}. Master bawaan tetap ${result.master_node_count} simpul.`:`${name} sudah ada; status prioritasnya diperbarui.`};});
  }
  async function toggleNodePriority(name,priority) {
    await run(`Memperbarui prioritas ${name}…`,async()=>{
      const result=await request('/nodes/priority',{name,priority});
      if(result?.persisted!==true||result?.updated_node?.priority!==priority){
        throw new Error(`Perubahan status ${name} belum terverifikasi pada master simpul.`);
      }
      // Update the visible registry immediately from the verified write response;
      // the follow-up refresh is a reconciliation step, not the only UI update.
      setNodeRegistry(current => ({...current, ...result, nodes: (result.nodes || []).map(node =>
        node.name === result.updated_node.name ? {...node, priority, priority_rank: result.updated_node.priority_rank} : node)}));
      const rank=result.effective_priority_rank===0?'Critical':result.effective_priority_rank===999?'Nonprioritas':`P${result.effective_priority_rank}`;
      const effect=result.scheduler_effect||{};
      const clusterSync = result.cluster_registry_sync === 'next_signed_coordinator_snapshot'
        ? ` Master/prioritas akan disinkronkan ke PC anggota melalui snapshot coordinator berikutnya (maksimum sekitar ${result.cluster_sync_expected_seconds || 90} detik).`
        : '';
      const dispatcherText = !effect.dispatcher_alive
        ? 'Worker dispatcher belum aktif; perubahan sudah tersimpan, tetapi belum dapat mengubah urutan kerja sampai Trimmer worker hidup.'
        : Number(effect.effective_global_limit||0)<=0
          ? `Prioritas sudah diterapkan pada registry dan dispatcher aktif, tetapi belum ada slot analisis karena resource: ${effect.capacity_reason||'resource governor menahan slot'}`
          : effect.priority_candidate_rows>0
            ? `Dispatcher aktif; ${effect.priority_candidate_rows} kandidat prioritas ditemukan pada siklus terakhir. Slot efektif ${effect.effective_global_limit}.`
            : 'Prioritas sudah tersimpan. Belum ada kandidat antrean yang cocok/layak pada siklus terakhir; urutan akan dipakai begitu kandidat tersedia.';
      return {...result,operator_message:`${name}: ${priority?'PRIORITAS AKTIF':'NONPRIORITAS'} tersimpan dan diverifikasi (${rank}). Registry revisi ${result.registry_change_id}; antrian berikutnya akan mengutamakan simpul ini jika ada sumber/pekerjaan yang cocok. ${dispatcherText}${clusterSync}`};
    });
  }
  async function toggleNodeCritical(name,critical) {
    await run(`Memperbarui status critical ${name}…`,async()=>{
      const result=await request('/nodes/critical',{name,critical});
      if(result?.persisted!==true||result?.updated_node?.critical!==critical)
        throw new Error(`Status critical ${name} belum terverifikasi pada master simpul.`);
      return {...result,operator_message:result.operator_message || `${name}: status critical tersimpan.`};
    });
  }
  async function addNodeAlias() {
    if(!nodeAlias.trim()||!nodeAliasCanonical){setError('Isi alias dan pilih simpul master.');return;}
    await run('Alias ditautkan ke simpul master; cooldown dan throughput memakai identitas canonical.',async()=>{const result=await request('/nodes/alias',{alias:nodeAlias.trim(),canonical_name:nodeAliasCanonical});setNodeAlias('');return result;});
  }
  async function importNodeRegistry(file) {
    if(!file)return;
    await run('Master simpul diimpor. Periksa agar daftar dan status prioritas sama pada seluruh PC.',async()=>{
      if(file.size>1024*1024)throw new Error('File master simpul melebihi 1 MB.');
      return request('/nodes/import',JSON.parse(await file.text()));
    });
  }
  function exportNodeRegistry(){downloadJson('UAIP-master-simpul-prioritas.json',{schema:1,nodes:nodeRegistry.nodes});}

  async function persistManifestDraft(value) {
    if (!value) throw new Error("Manifest JSON belum valid.");
    const saved = await request("/manifest/draft", { manifest: value });
    setDraftMeta({ revision: saved.revision, sha256: saved.sha256, updated_at: saved.updated_at });
    return saved;
  }

  async function createManifest() {
    await run("Manifest baru dibuat dengan assignment otomatis awal. Simpan dan bagikan melalui kanal internal yang disetujui.", async () => {
      const created = await request("/manifest/new", {});
      const next = created.manifest || created;
      if (created.sha256) setDraftMeta({ revision: created.revision, sha256: created.sha256, updated_at: created.updated_at });
      await persistManifestDraft(next);
      setManifestText(JSON.stringify(next, null, 2)); setMode("offline"); setConfirmed(false); return next;
    });
  }
  async function autoAssign() {
    if (!manifest) { setError("Manifest JSON belum valid."); return; }
    await run("Assignment otomatis dihitung ulang berdasarkan simpul master dan anggota cluster.", async () => {
      const saved = await request("/manifest/assign", { ...manifest, assignment_mode: "automatic" });
      const next = saved.manifest || saved;
      if (saved.sha256) setDraftMeta({ revision: saved.revision, sha256: saved.sha256, updated_at: saved.updated_at });
      await persistManifestDraft(next);
      setManifestText(JSON.stringify(next, null, 2)); setConfirmed(false); return next;
    });
  }
  async function changeAssignmentMode(nextMode) {
    if (!manifest) return;
    if (nextMode === "automatic") { await autoAssign(); return; }
    await run("Mode manual aktif. Atur owner tiap simpul lalu simpan draft.", async () => {
      const next = { ...manifest, assignment_mode: "manual" };
      await persistManifestDraft(next);
      setManifestText(JSON.stringify(next, null, 2)); setConfirmed(false); return next;
    });
  }
  function setAssignmentOwner(nodeName, ownerId) {
    if (!manifest) return;
    const assignments = { ...(manifest.assignments || {}) };
    if (ownerId) assignments[nodeName] = ownerId;
    else delete assignments[nodeName];
    const next = { ...manifest, assignment_mode: "manual", assignments };
    setManifestText(JSON.stringify(next, null, 2)); setConfirmed(false);
  }
  async function saveConfig() {
    if (mode !== "independent" && !manifest) { setError("Manifest JSON tidak valid atau belum dimuat."); return; }
    if (!confirmed) { setError("Centang konfirmasi bahwa seluruh PC dihentikan sebelum mengubah manifest."); return; }
    await run("Konfigurasi disimpan sebagai pending. Draft dan revision hash dipertahankan; hentikan dan jalankan ulang semua anggota cluster.", async () => {
      if (mode !== "independent") await persistManifestDraft(manifest);
      return request("/configure", { mode, manifest: mode === "independent" ? null : manifest, folder });
    });
  }
  function updatePriority(pc, value) {
    if (!manifest) return;
    const next = { ...manifest, priorities: { ...(manifest.priorities || {}) } };
    next.priorities[pc] = value.split(/\r?\n/).map((x) => x.trim()).filter(Boolean).slice(0, 3);
    setManifestText(JSON.stringify(next, null, 2)); setConfirmed(false);
  }
  async function addMember() {
    if (!manifest) { setError("Buat atau import manifest terlebih dahulu."); return; }
    const id=memberId.trim(); const name=memberName.trim();
    if (!/^[A-Za-z0-9_-]{1,64}$/.test(id) || !name || name.length>100) { setError("ID PC harus berupa ID identitas lokal; nama PC wajib 1–100 karakter."); return; }
    if (manifest.members?.[id]) { setError("ID PC sudah terdaftar di manifest."); return; }
    let next={...manifest,members:{...(manifest.members||{}),[id]:name},priorities:{...(manifest.priorities||{}),[id]:[]},...(Array.isArray(manifest.ring)?{ring:[...manifest.ring,id]}:{})};
    try {
      const currentAssignmentMode = manifest.assignment_mode || (Object.keys(manifest.assignments || {}).length ? "manual" : "automatic");
      if (currentAssignmentMode === "automatic") {
        const assigned = await request("/manifest/assign", next);
        next = assigned.manifest || assigned;
      }
      await persistManifestDraft(next);
      setManifestText(JSON.stringify(next,null,2));setMemberId("");setMemberName("");setConfirmed(false);
      setMessage((next.assignment_mode || currentAssignmentMode) === "automatic"
        ? "Anggota PC ditambahkan; assignment otomatis diseimbangkan ulang dan draft tersimpan."
        : "Anggota PC ditambahkan; assignment manual tetap dipertahankan dan draft tersimpan.");
    } catch (e) { setError(e.message || String(e)); }
  }
  async function copyLocalIdentity() {
    try { await navigator.clipboard.writeText(status?.identity?.id || ""); setMessage("ID identitas PC disalin."); }
    catch { setError("Clipboard tidak tersedia. Salin ID identitas PC secara manual."); }
  }
  async function provisionShadow() {
    if (!shadowTarget) { setError("Pilih PC bayangan terlebih dahulu."); return; }
    await run("Credential Strategi terenkripsi telah diprovisikan ke PC bayangan.", async () =>
      request("/coordinator/provision-shadow", { target: shadowTarget }));
  }

  async function showSummary() {
    await run("Laporan cluster diperbarui.", async () => {
      const query = day ? `?day=${encodeURIComponent(day)}` : "";
      const next = await request(`/summary${query}`); setSummary(next); return next;
    });
  }
  async function exportSnapshot() {
    await run("Snapshot lokal diekspor.", async () => {
      const result = await request("/snapshot", { day: day || null });
      downloadJson(`UAIP-${result.body?.pc || "PC"}-${result.body?.day || "snapshot"}.json`, result);
      return result;
    });
  }
  async function importSnapshot(file) {
    if (!file) return;
    await run("Snapshot diproses; snapshot duplikat/lebih lama akan ditolak.", async () => {
      if (file.size > 2 * 1024 * 1024) throw new Error("File snapshot melebihi 2 MB.");
      return request("/import", JSON.parse(await file.text()));
    });
  }
  async function suggestProgress() {
    await run("Draft perpindahan owner dibuat. Ini belum mengubah assignment aktif.", async () => {
      const result = await request("/manifest/progress-suggestion", { day: day || null });
      await persistManifestDraft(result.manifest);
      setManifestText(JSON.stringify(result.manifest, null, 2)); setConfirmed(false); setProgressDraft(result); return result;
    });
  }
  function importManifest(file) {
    if (!file) return;
    const reader = new FileReader();
    reader.onload = async () => {
      try {
        const value = JSON.parse(String(reader.result || "{}"));
        await persistManifestDraft(value);
        setManifestText(JSON.stringify(value, null, 2)); setConfirmed(false);
        setMessage("Manifest diimpor dan disimpan sebagai draft persisten; belum mengubah assignment aktif.");
      } catch (e) { setError(e.message || "File manifest bukan JSON valid atau tidak lolos validasi."); }
    };
    reader.readAsText(file);
  }

  const members = Object.entries(manifest?.members || {});
  const assignmentMode = manifest?.assignment_mode || (Object.keys(manifest?.assignments || {}).length ? "manual" : "automatic");
  const assignmentNames = useMemo(() => {
    // Manual owner edits are made against the canonical master registry. Add a
    // missing/custom node there first so aliases cannot appear as duplicate rows.
    const names = (nodeRegistry.nodes || []).map((node) => node.name).filter(Boolean);
    const unique = new Map();
    for (const name of names) {
      const value = String(name || "").trim();
      if (value && !unique.has(value.toLocaleLowerCase())) unique.set(value.toLocaleLowerCase(), value);
    }
    return [...unique.values()].sort((a, b) => a.localeCompare(b, "id"));
  }, [nodeRegistry.nodes, catalog.projects]);
  const throughput = summary?.throughput || {};
  const measuredNodes = throughput.complete ? throughput.processed_nodes : localThroughput?.unique_nodes_processed;
  const measuredExportNodes = throughput.export_complete ? throughput.exported_nodes : localThroughput?.unique_nodes_exported;
  const throughputLabel = throughput.complete ? "Cluster · 60 menit" : "PC ini · 60 menit";
  const exportThroughputLabel = throughput.export_complete ? "Cluster · 60 menit" : "PC ini · 60 menit";
  const targetNodes = throughput.complete ? (throughput.target_nodes ?? 24) : (localThroughput?.target_nodes ?? throughput.target_nodes ?? 24);
  const canEdit = status?.mode === "independent" || status?.identity?.id === status?.coordinator;
  const activeWork = status?.active_work || {};
  const activeWorkCount = Object.values(activeWork).reduce((sum, value) => sum + (Number(value) || 0), 0);

  return (
    <section className="ops-multipc-section">
      <header className="page-head">
        <div><h2>Multi-PC · Pusat Operasi SQLite</h2><p className="muted">SQLite tetap lokal pada setiap PC. Folder SMB hanya membawa heartbeat, tiga lease analisis cluster, snapshot registry bertanda tangan, receipt dan paket credential terenkripsi; tidak ada SQLite bersama.</p></div>
        <button className="btn" disabled={busy} onClick={refresh}>Refresh Multi-PC</button>
      </header>
      <ErrorBox error={error} onRetry={refresh} />
      {message && <Notice tone="info">{message}</Notice>}
      {status?.restart_required && <Notice tone="warn" title="Perubahan menunggu restart">Konfigurasi baru belum aktif. Hentikan seluruh PC anggota, lalu jalankan ulang setiap PC dengan manifest identik.</Notice>}
      {status?.analysis_slots && !status.analysis_slots.enforced && <Notice tone="warn" title="Batas tiga slot lintas-PC belum aktif">{status.analysis_slots.note} Untuk membatasi tepat tiga pekerjaan aktif pada seluruh PC, pilih Folder bersama resmi dan arahkan semua PC ke share yang sama dengan manifest identik.</Notice>}
      {activeWorkCount > 0 && <Notice tone="warn" title="Assignment dikunci oleh pekerjaan aktif">Hentikan pekerjaan aktif lokal sebelum menyimpan manifest: {Object.entries(activeWork).filter(([,v])=>Number(v)>0).map(([k,v])=>`${k}=${v}`).join(" · ")}. Pekerjaan tidak dihapus atau dibatalkan otomatis.</Notice>}
      <div className="stats">
        <div className="stat"><div className="stat-value">{status?.identity?.name || "—"}</div><div className="stat-label">Identitas PC</div><div className="stat-hint">{status?.identity?.id || "Menunggu identitas"}</div></div>
        <div className="stat"><div className="stat-value">{status?.mode || "—"}</div><div className="stat-label">Mode cluster</div><div className="stat-hint">{Object.keys(status?.members || {}).length} anggota terdaftar</div></div>
        <div className="stat"><div className="stat-value">{measuredNodes == null ? "—" : `${measuredNodes}/${targetNodes}`}</div><div className="stat-label">Simpul unik dianalisis / jam</div><div className="stat-hint">{throughputLabel} · target 24 simpul unik per jam kejadian; satu video/simpul/tanggal+jam</div></div>
        <div className="stat"><div className="stat-value">{measuredExportNodes == null ? "—" : measuredExportNodes}</div><div className="stat-label">Simpul final export / jam</div><div className="stat-hint">{exportThroughputLabel} · metrik export terpisah dari analisis</div></div>
        <div className="stat"><div className="stat-value">{status?.analysis_slots?.enforced ? `${status.analysis_slots.active_slots ?? "?"}/3` : "Local"}</div><div className="stat-label">Slot analisis cluster</div><div className="stat-hint">{status?.analysis_slots?.enforced ? `${status.analysis_slots.free_slots ?? 0} tersedia` : (status?.analysis_slots?.note || "Batas lokal")}</div></div>
        <div className="stat"><div className="stat-value">{status?.handoff?.pending ?? 0}</div><div className="stat-label">Handoff menunggu</div><div className="stat-hint">{status?.handoff?.acknowledged ?? 0} diterima</div></div>
      </div>

      <Card title="Master simpul dan prioritas produksi">
        <p className="small muted">Simpul Critical menjadi tier tertinggi, lalu simpul Prioritas, kemudian simpul Nonprioritas; berikutnya prioritas proyek Multi-PC dan tanggal video. Satu simpul canonical hanya menerima satu hasil untuk kombinasi tanggal dan jam rekaman; metadata waktu lama yang belum lengkap memakai fallback cooldown 60 menit. Pada cluster, master dan prioritas dikelola oleh PC koordinator serta disinkronkan melalui snapshot bertanda tangan; pada mode independent perubahan berlaku lokal.</p>
        {!canEditNodeRegistry && <Notice tone="warn" title="Master simpul hanya-baca pada PC ini">{nodeRegistry.edit_reason || 'Perubahan simpul dan prioritas harus dilakukan dari PC koordinator.'}</Notice>}
        <p className="small muted">Registry revision {nodeRegistry.registry_change_id ?? 0} · sumber {nodeRegistry.registry_source_pc || 'lokal'} · master bawaan {nodeRegistry.master_node_count ?? 92} simpul tetap + {nodeRegistry.custom_node_count ?? 0} simpul tambahan eksplisit · prioritas diverifikasi ulang setelah disimpan.</p>
        <div className="stats">
          <div className="stat"><div className="stat-value">{nodeRegistry.master_node_count ?? 92}</div><div className="stat-label">Master bawaan</div></div>
          <div className="stat"><div className="stat-value">{nodeRegistry.custom_node_count ?? 0}</div><div className="stat-label">Simpul tambahan</div></div>
          <div className="stat"><div className="stat-value">{nodeRegistry.priority_count ?? 0}</div><div className="stat-label">Prioritas</div></div>
          <div className="stat"><div className="stat-value">{nodeRegistry.nonpriority_count ?? 0}</div><div className="stat-label">Nonprioritas</div></div>
        </div>
        <div className="form-grid grid-2">
          <label className="field">Tambah simpul baru (di luar 92 bawaan)<input value={nodeName} onChange={e=>setNodeName(e.target.value)} placeholder="Contoh: Pelabuhan Nama Lokasi / Gerbang Tol Nama" /></label>
          <label className="field"><span>Status awal</span><span className="small"><input type="checkbox" checked={nodePriority} onChange={e=>setNodePriority(e.target.checked)} /> Jadikan simpul prioritas</span></label>
        </div>
        <div className="row"><button className="btn btn-primary" disabled={busy||!nodeName.trim()||!canEditNodeRegistry} onClick={addNode}>Tambah simpul tambahan</button><button className="btn" disabled={busy||!nodeRegistry.nodes?.length} onClick={exportNodeRegistry}>Ekspor master simpul</button><label className="btn">Impor master simpul<input type="file" accept=".json,application/json" hidden onChange={e=>{void importNodeRegistry(e.target.files?.[0]);e.target.value='';}} /></label></div>
        <div className="form-grid grid-2">
          <label className="field">Alias / variasi penamaan<input value={nodeAlias} onChange={e=>setNodeAlias(e.target.value)} placeholder="Contoh: Sta Bekasi" /></label>
          <label className="field">Simpul master<select value={nodeAliasCanonical} onChange={e=>setNodeAliasCanonical(e.target.value)}>{(nodeRegistry.nodes||[]).map(n=><option key={n.name} value={n.name}>{n.name}</option>)}</select></label>
        </div>
        <div className="row"><button className="btn" disabled={busy||!nodeAlias.trim()||!nodeAliasCanonical||!canEditNodeRegistry} onClick={addNodeAlias}>Simpan alias simpul</button></div>
        <div className="small muted" role="status">
          {nodeRegistry.scheduler?.dispatcher_alive
            ? `Dispatcher aktif · siklus terakhir ${nodeRegistry.scheduler.last_tick_at || 'belum tercatat'} · kandidat prioritas pada halaman antrean: ${nodeRegistry.scheduler.priority_candidate_rows ?? 0} · slot efektif ${nodeRegistry.scheduler.effective_global_limit ?? 0}${nodeRegistry.scheduler.capacity_allowed===false ? ` · kapasitas ditahan: ${nodeRegistry.scheduler.capacity_reason || 'resource tidak mencukupi'}` : ''} · registry rev ${nodeRegistry.registry_change_id ?? 0}`
            : 'Dispatcher belum terverifikasi aktif. Status prioritas tetap tersimpan, tetapi belum dapat diterapkan oleh scheduler sampai worker Trimmer hidup.'}
          {nodeRegistry.scheduler?.last_error ? ` · Error terakhir: ${nodeRegistry.scheduler.last_error}` : ''}
        </div>
        {(nodeRegistry.scheduler?.priority_queue_preview || []).filter(item => Number(item.monitor_priority_rank) < 999).length > 0
          ? <p className="small" role="status">Urutan antrean prioritas berikutnya: {(nodeRegistry.scheduler.priority_queue_preview || []).filter(item => Number(item.monitor_priority_rank) < 999).slice(0, 5).map(item => `${(item.matched_nodes || []).join(' + ') || item.project_name} (P${item.monitor_priority_rank})`).join(' · ')}</p>
          : <p className="small muted">Belum ada kandidat produksi prioritas yang lolos filter pada halaman antrean terakhir. Status prioritas tetap tersimpan dan akan berlaku saat kandidat yang sesuai tersedia.</p>}
        <div className="table-wrap"><table className="table"><thead><tr><th>Simpul master</th><th>Status produksi</th><th>Urutan</th><th>Alias terdaftar</th><th>Pengaturan tier</th></tr></thead><tbody>{(nodeRegistry.nodes||[]).map(n=><tr key={n.name}><td><b>{n.name}</b>{n.critical&&<div className="small muted">Critical</div>}{n.is_custom&&<div className="small muted">Simpul tambahan</div>}</td><td>{n.priority?<StatusBadge status="done" label="Prioritas"/>:<StatusBadge status="waiting" label="Nonprioritas"/>}</td><td className="small">{n.critical?'Critical':n.priority?`P${n.priority_rank || '—'}`:'—'}</td><td className="small">{(n.aliases||[]).join(' · ')||'—'}</td><td><div className="row" style={{gap:6,flexWrap:'wrap'}}><button type="button" className="btn" disabled={busy||!canEditNodeRegistry||n.critical} onClick={()=>toggleNodePriority(n.name,!n.priority)}>{n.priority?'Jadikan nonprioritas':'Jadikan prioritas'}</button><button type="button" className={n.critical?'btn btn-primary':'btn'} disabled={busy||!canEditNodeRegistry} onClick={()=>toggleNodeCritical(n.name,!n.critical)}>{n.critical?'Lepas Critical':'Jadikan Critical'}</button></div></td></tr>)}</tbody></table></div>
      </Card>

      <Card title="Heartbeat dan urutan PC cadangan">
        <p className="small muted">Heartbeat 30 detik, stale setelah 120 detik. Lease koordinator memiliki TTL 90 detik dan fencing token monotonik. Shadow dapat mengambil alih setelah primary terverifikasi stale, memiliki credential Strategi yang diprovisikan, dan snapshot registry lokalnya dipulihkan. Primary kembali mengambil alih setelah stabil 5 menit dan tidak ada job lease aktif. Worker fail-closed saat authority tidak dapat diverifikasi.</p>
        <p className="small">Authority aktif: <b>{status?.coordinator_authority?.owner_name||status?.coordinator_authority?.owner||'belum tersedia'}</b> · fence <b>{status?.coordinator_authority?.fence??'—'}</b> · lease sisa <b>{status?.coordinator_authority?.expires_in_seconds??'—'}s</b> · state <b>{status?.coordinator_authority?.state||'—'}</b></p>
        {status?.continuity?.state==='exchange_unavailable'&&<Notice tone="warn">Folder pertukaran tidak tersedia; status peer tidak diketahui.</Notice>}
        <div className="table-wrap"><table className="table"><thead><tr><th>PC</th><th>Heartbeat</th><th>Umur</th><th>Cadangan berikutnya</th></tr></thead><tbody>{(status?.continuity?.members||[]).map(m=><tr key={m.id}><td>{m.name}</td><td>{m.state}</td><td>{m.age_seconds==null?'—':`${m.age_seconds} s`}</td><td>{m.successor_name||'—'}</td></tr>)}</tbody></table></div>
        <p className="small muted">Urutan default nama PC; gunakan properti ring pada manifest (array semua ID tepat sekali) untuk menentukan urutan sendiri.</p>
      </Card>
      {status?.mode==='folder'&&canEdit&&<Card title="Koordinator bayangan · credential Strategi terenkripsi">
        <p className="small muted">Prioritas takeover mengikuti ring; PC pertama setelah koordinator adalah shadow yang direkomendasikan. Jalankan backend PC bayangan dan biarkan online pada folder SMB saat provisioning agar public key RSA terbaru serta heartbeat-nya dapat diverifikasi. Setelah itu, provision credential dari PC utama. Password tidak dimasukkan ke manifest atau ditulis plaintext ke SMB; PC tujuan mendekripsi dengan private key lokal dan menyimpannya menggunakan Windows DPAPI CurrentUser.</p>
        <div className="form-grid grid-2">
          <label className="field">PC bayangan<select value={shadowTarget} onChange={e=>setShadowTarget(e.target.value)}><option value="">Pilih PC cadangan</option>{Object.entries(status?.members||{}).filter(([id])=>id!==status?.coordinator).map(([id,name])=><option key={id} value={id}>{name} · {id.slice(0,8)}</option>)}</select></label>
          <div className="field"><label>Status authority</label><div className="small"><b>{status?.coordinator_authority?.state||'—'}</b> · fence {status?.coordinator_authority?.fence??'—'} · credential shadow {status?.coordinator_authority?.shadow_credentials?.[shadowTarget]?.state||'pilih PC'}</div></div>
        </div>
        <div className="row"><button className="btn btn-primary" disabled={busy||!shadowTarget||status?.identity?.id!==status?.coordinator} onClick={provisionShadow}>Uji koneksi Strategi dan provision ke shadow</button></div>
        {status?.coordinator_authority?.key_state==='not_ready'&&<Notice tone="warn">Public/private key belum siap pada PC ini. Pastikan Windows DPAPI dan dependency cryptography tersedia.</Notice>}
        <Notice tone="info" title="Syarat takeover aman">Credential harus diprovisikan ulang setelah password Strategi dirotasi. PC bayangan tidak mengambil alih jika public key, credential DPAPI, folder SMB, atau fencing lease tidak valid.</Notice>
      </Card>}
      {status?.mode==='folder'&&<Card title="Transfer proyek Compiler terverifikasi">
        <p className="small muted">Pilih hanya proyek yang perlu dicadangkan. Media dan scene graph disalin dengan SHA-256. Impor menjadi salinan editable baru; bukan takeover otomatis. Pembersihan hanya payload staging setelah receipt tujuan.</p>
        <div className="row"><button className="btn" disabled={busy} onClick={()=>void run('Daftar transfer dimuat.',loadTransfers)}>Muat proyek dan paket transfer</button></div>
        {transferData&&<><div className="form-grid grid-2"><label className="field">Proyek Compiler<select value={transferProject} onChange={e=>setTransferProject(e.target.value)}><option value="">Pilih proyek</option>{(transferData.projects||[]).map(p=><option key={p.id} value={p.id}>{p.name}</option>)}</select></label><label className="field">PC tujuan<select value={transferTarget} onChange={e=>setTransferTarget(e.target.value)}><option value="">Cadangan berikutnya (heartbeat)</option>{Object.entries(status.members||{}).filter(([id])=>id!==status.identity?.id).map(([id,name])=><option key={id} value={id}>{name}</option>)}</select></label></div><div className="row"><button className="btn btn-primary" disabled={busy||!transferProject} onClick={()=>void transferAction('stage',{project_id:transferProject,target:transferTarget||null})}>Salin proyek terpilih</button></div>
        <div className="table-wrap"><table className="table"><thead><tr><th>Proyek</th><th>Pengirim</th><th>Tujuan</th><th>Media</th><th>Status</th><th>Aksi</th></tr></thead><tbody>{(transferData.transfers||[]).map(t=><tr key={t.id}><td>{t.name}</td><td>{status.members[t.sender]}</td><td>{status.members[t.target]}</td><td>{t.files}</td><td>{t.state}</td><td>{t.target===status.identity?.id&&t.state==='ready'&&<button className="btn" disabled={busy} onClick={()=>void transferAction('restore',{id:t.id})}>Impor ke Compiler</button>}{t.sender===status.identity?.id&&t.state!=='cleaned'&&<button className="btn" disabled={busy} onClick={()=>void run('Snapshot didaftarkan ke registry.',()=>request('/registry/register-transfer',{id:t.id}))}>Daftarkan job</button>}{t.target===status.identity?.id&&t.state==='received'&&<button className="btn" disabled={busy} onClick={()=>void run('Permintaan lease dikirim. Periksa registry.',()=>request('/registry/claim-transfer',{id:t.id}))}>Minta lease</button>}{t.sender===status.identity?.id&&t.state==='received'&&<button className="btn" disabled={busy} onClick={()=>{if(window.confirm('Hapus permanen salinan media staging saja? Proyek lokal tidak dihapus.'))void transferAction('cleanup',{id:t.id});}}>Bersihkan staging</button>}</td></tr>)}</tbody></table></div></>}
      </Card>}
      {status?.mode==='folder'&&<Card title="Registry pekerjaan SQLite & replikasi terpilih"><p className="small muted">Setiap PC menyimpan SQLite lokalnya sendiri; tidak ada file SQLite aktif yang dibuka lintas jaringan. Folder SMB hanya membawa heartbeat, lease, signed registry snapshot, request/response, receipt, dan credential Strategi terenkripsi untuk shadow yang dipilih. Replikasi proyek terpilih memeriksa perubahan setiap 5 menit, memakai transfer resumable, checksum dan content-addressed object store. Jika coordinator tidak memperbarui heartbeat selama 120 detik, successor dengan key DPAPI dan credential Strategi yang telah diprovisikan dapat mengambil authority melalui lease 90 detik dan fencing token baru, memulihkan registry, lalu melanjutkan remote Compiler. MP4 dikembalikan ke PC asal setelah checksum + ffprobe + decode QA dan return receipt. Replica hanya dihapus setelah receipt cocok. Primary kembali mengambil authority setelah stabil 5 menit, koneksi Strategi read-only lulus, dan tidak ada job lease aktif; jika authority/fencing tidak dapat diverifikasi, mutasi ditahan fail-closed.</p><div className="row"><button className="btn" disabled={busy||!transferProject} onClick={()=>void run('Replikasi proyek diaktifkan.',async()=>{await request('/replication',{project_id:transferProject,enabled:true});await loadRegistry();})}>Aktifkan replikasi proyek terpilih</button><button className="btn" disabled={busy||!transferProject} onClick={()=>void run('Replikasi dihentikan.',async()=>{await request('/replication',{project_id:transferProject,enabled:false});await loadRegistry();})}>Nonaktifkan replikasi</button></div><p>Otoritas: {registry?.state||'—'} · Database: {registry?.database||'SQLite'} · Heartbeat: {status?.continuity?.heartbeat_seconds||30}s · Stale: {status?.continuity?.stale_seconds||120}s · Coordinator lease: 90s · Job lease: 120s · Hardware gate: {registry?.hardware_aware_admission?'aktif':'belum tersedia'} · Dependency gate: {registry?.dependency_compatibility?'aktif':'belum tersedia'} · Proyek replikasi: {Object.keys(replication?.projects||{}).length}</p><p className="small">Remote execution: {registry?.remote_execution_enabled?'aktif':'belum aktif'} · Artifact return: {registry?.artifact_return_enabled?'aktif':'belum aktif'} · Automatic failback: {registry?.automatic_failback_enabled?'aktif':'belum aktif'} · Replica lifecycle: {registry?.replica_lifecycle_enabled?'aktif':'belum aktif'} · Siklus: {status?.remote_execution?.state||'menunggu'} · Worker aktif: {status?.remote_execution?.active_workers??0} · Mode: {registry?.execution_mode||'belum diketahui'}</p><div className="form"><h4>Cluster Maintenance Digest</h4><div className="row wrap"><span className="small">Disk bebas: <b>{maintenanceDigest?.disk?.free_percent!=null?`${maintenanceDigest.disk.free_percent}%`:'—'}</b></span><span className="small">Job: {Object.entries(maintenanceDigest?.registry?.jobs_by_state||{}).map(([k,v])=>`${k} ${v}`).join(' · ')||'—'}</span><span className="small">Transfer: {Object.entries(maintenanceDigest?.transfers?.by_state||{}).map(([k,v])=>`${k} ${v}`).join(' · ')||'—'}</span><span className="small">SQLite files: {maintenanceDigest?.sqlite_files?.length||0}</span></div>{(maintenanceDigest?.warnings||[]).map(w=><p className="small" key={w.code}><b>{w.code}</b> · {w.detail}</p>)}{!(maintenanceDigest?.warnings||[]).length&&<p className="small ok">Tidak ada peringatan maintenance saat digest terakhir.</p>}<h4>PC yang perlu diperiksa</h4>{(maintenanceDigest?.stale_peers||[]).length?(maintenanceDigest.stale_peers.map(x=><p className="small" key={x.id}>{x.name||x.id} · heartbeat {x.age_seconds}s</p>)):<p className="small muted">Tidak ada peer berstatus stale pada digest terakhir.</p>}<p className="small muted">Digest diperbarui otomatis setiap siklus refresh 60 detik. Stale heartbeat bukan bukti PC mati.</p></div><div className="table-wrap"><table className="table"><thead><tr><th>Job</th><th>Owner</th><th>Executor</th><th>Status</th><th>Fence</th></tr></thead><tbody>{(registry?.jobs||[]).map(j=><tr key={j.id}><td>{j.id}</td><td>{status.members?.[j.origin]||j.origin}</td><td>{status.members?.[j.executor]||'—'}</td><td>{j.state}</td><td>{j.fence}</td></tr>)}</tbody></table></div></Card>}
      <Card title="Status anggota dan hasil produksi">
        {!summary ? (summaryError ? <Notice tone="warn" title="Ringkasan Multi-PC belum tersedia">{summaryError}. Data lain tetap dapat digunakan; tekan Refresh Multi-PC untuk mencoba kembali.</Notice> : <Loading text="Memuat status anggota…" />) : summary.mode === "independent" ? <Empty>PC ini masih dalam mode independent. Buat manifest di PC koordinator untuk mengaktifkan pembagian cluster.</Empty> : (
          <>
            <div className="ops-summary-row"><span><b>{summary.reported_video_count ?? 0}</b> record video lokal/terlapor</span><span><b>{summary.reported_export_count ?? 0}</b> ekspor tercatat</span><span><b>{summary.complete ? "Lengkap" : "Sebagian"}</b> snapshot harian</span></div>
            <div className="table-wrap"><table className="table"><thead><tr><th>PC</th><th>Snapshot</th><th>Umur</th><th>CPU</th><th>RAM bebas</th><th>Simpul / jam</th></tr></thead><tbody>{(summary.members || []).map((m) => <tr key={m.id}><td><b>{m.name}</b><div className="small muted">{m.id}</div></td><td><StatusBadge status={m.state === "recent" ? "done" : "waiting"} label={m.state} /></td><td>{m.age_seconds == null ? "—" : `${m.age_seconds}s`}</td><td>{m.cpu_percent == null ? "—" : `${m.cpu_percent}%`}</td><td>{m.ram_available_gb == null ? "—" : `${m.ram_available_gb} GB`}</td><td>{m.processed_nodes_last_hour ?? "—"}</td></tr>)}</tbody></table></div>
            <div className="table-wrap"><table className="table"><thead><tr><th>Proyek</th><th>Lokasi</th><th>Owner PC</th><th>Video</th><th>Trimmer selesai</th><th>Ekspor</th><th>Snapshot</th></tr></thead><tbody>{(summary.projects || []).map((p, i) => <tr key={`${p.pc}-${p.name}-${i}`}><td>{p.name}</td><td>{p.location || "—"}</td><td>{p.pc}</td><td>{p.videos}</td><td>{p.trimmer_done ?? 0}</td><td>{p.exported}</td><td>{p.state}</td></tr>)}</tbody></table></div>
          </>
        )}
        <div className="row"><label className="field">Tanggal laporan<input type="text" placeholder="YYYY-MM-DD" maxLength={10} pattern="[0-9]{4}-[0-9]{2}-[0-9]{2}" value={day} onChange={(e) => setDay(e.target.value)} /></label><button className="btn" disabled={busy} onClick={showSummary}>Tampilkan laporan</button><button className="btn" disabled={busy || status?.mode === "independent"} onClick={exportSnapshot}>Ekspor snapshot PC ini</button><label className="btn">Import snapshot PC lain<input type="file" accept=".json,application/json" hidden onChange={(e) => { void importSnapshot(e.target.files?.[0]); e.target.value = ""; }} /></label></div>
          {throughput.note && <p className="small muted">{throughput.note}</p>}
      </Card>

      <Card title="Konfigurasi cluster dan assignment statis" actions={<span className="small muted">Hanya koordinator dapat mengubah manifest</span>}>
        <Notice tone="warn" title="Keamanan perubahan assignment">Perubahan owner statis hanya aktif setelah semua PC dihentikan dan memakai manifest identik. Koordinator otomatis memakai lease/fencing pada folder SMB; jangan membagikan secret manifest di luar kanal internal yang disetujui.</Notice>
        <div className="form-grid grid-2">
          <label className="field">Mode cluster<select value={mode} onChange={(e) => setMode(e.target.value)}><option value="independent">Independent</option><option value="offline">Offline snapshot exchange</option><option value="folder">Folder bersama resmi</option></select></label>
          {manifest && <label className="field">Pembagian produksi simpul<select value={assignmentMode} disabled={busy || !canEdit} onChange={(e) => void changeAssignmentMode(e.target.value)}><option value="automatic">Otomatis (default)</option><option value="manual">Manual per simpul</option></select></label>}
          {mode === "folder" && <label className="field">Path folder bersama<input value={folder} onChange={(e) => setFolder(e.target.value)} placeholder="Path absolut folder bersama yang diizinkan" /></label>}
        </div>
        <div className="row">
          <button className="btn" disabled={!status?.identity?.id} onClick={copyLocalIdentity}>Salin ID PC ini</button>
          <button className="btn" disabled={busy || !canEdit} onClick={createManifest}>Buat manifest koordinator</button>
          <button className="btn" disabled={busy || !canEdit || !manifest} onClick={autoAssign}>Hitung ulang assignment otomatis</button>
          <button className="btn" disabled={!manifest || busy} onClick={() => void run("Draft manifest disimpan permanen pada PC ini.", () => persistManifestDraft(manifest))}>Simpan draft</button>
          <button className="btn" disabled={!manifest} onClick={() => downloadJson("UAIP-cluster-manifest-SECRET.json", manifest)}>Ekspor manifest JSON</button>
          <label className="btn">Import manifest<input type="file" accept=".json,application/json" hidden onChange={(e) => { importManifest(e.target.files?.[0]); e.target.value = ""; }} /></label>
        </div>
        {manifest && <div className="ops-member-editor">
          <h4>Daftar anggota cluster</h4>
          <div className="table-wrap"><table className="table"><thead><tr><th>ID PC</th><th>Nama PC</th><th>Peran</th></tr></thead><tbody>{members.map(([pc,name])=><tr key={pc}><td className="small">{pc}</td><td>{name}</td><td>{pc===manifest.coordinator?"Koordinator":pc===manifest.unassigned_owner?"Owner default":"Anggota"}</td></tr>)}</tbody></table></div>
          <div className="form-grid grid-2"><label className="field">ID identitas PC B/C<input value={memberId} onChange={(e)=>setMemberId(e.target.value)} placeholder="Salin dari Pusat Operasi pada PC tujuan" /></label><label className="field">Nama PC<input value={memberName} onChange={(e)=>setMemberName(e.target.value)} placeholder="PC B / PC C" /></label></div>
          <button className="btn" disabled={!canEdit || busy} onClick={addMember}>Tambahkan anggota ke manifest</button>
        </div>}
        {manifest && <div className="ops-assignment-editor">
          <h4>Owner produksi per simpul</h4>
          <p className="small muted">Mode otomatis membagi simpul master ke seluruh PC. Mode manual memungkinkan operator memilih owner tiap simpul. Satu simpul canonical hanya boleh dimiliki satu PC; fasilitas gabungan harus tetap pada owner yang sama.</p>
          {assignmentMode === "manual" ? <div className="table-wrap"><table className="table"><thead><tr><th>Simpul canonical</th><th>Status</th><th>Owner PC</th></tr></thead><tbody>
            {assignmentNames.map((nodeName) => {
              const ownerId = manifest?.assignments?.[nodeName] || manifest?.unassigned_owner || "";
              const ownerName = manifest?.members?.[ownerId] || ownerId || "Belum ditetapkan";
              const priorityNode = (nodeRegistry.nodes || []).find((node) => node.name === nodeName)?.priority;
              return <tr key={nodeName}><td>{nodeName}</td><td>{priorityNode ? "Prioritas" : "Nonprioritas"}</td><td><select value={ownerId} disabled={busy || !canEdit} onChange={(e) => setAssignmentOwner(nodeName,e.target.value)}>{members.map(([pc,pcName])=><option key={pc} value={pc}>{pcName}</option>)}</select><div className="small muted">{ownerName}</div></td></tr>;
            })}
          </tbody></table></div> : <div className="table-wrap"><table className="table"><thead><tr><th>Simpul canonical</th><th>Status</th><th>Owner otomatis</th></tr></thead><tbody>
            {assignmentNames.map((nodeName) => {
              const ownerId = manifest?.assignments?.[nodeName] || manifest?.unassigned_owner || "";
              const priorityNode = (nodeRegistry.nodes || []).find((node) => node.name === nodeName)?.priority;
              return <tr key={nodeName}><td>{nodeName}</td><td>{priorityNode ? "Prioritas" : "Nonprioritas"}</td><td>{manifest?.members?.[ownerId] || ownerId || "Owner default"}</td></tr>;
            })}
          </tbody></table></div>}
        </div>}
        {members.length > 0 && <div className="ops-priority-grid"><h4>Prioritas tiga proyek per PC</h4><p className="small muted">Satu baris satu nama proyek terstandar. Nama prioritas harus sudah dimiliki PC yang sama pada assignment manifest.</p>{members.map(([pc, name]) => <label className="field" key={pc}>{name} · P1 / P2 / P3<textarea rows={3} value={(manifest?.priorities?.[pc] || []).join("\n")} onChange={(e) => updatePriority(pc, e.target.value)} placeholder="P1 — proyek utama&#10;P2 — proyek kedua&#10;P3 — proyek ketiga" /></label>)}</div>}
        <label className="field">Manifest JSON<textarea rows={10} spellCheck="false" value={manifestText} onChange={(e) => { setManifestText(e.target.value); setConfirmed(false); }} placeholder="Buat manifest di PC koordinator atau import manifest identik dari PC koordinator." /></label>
        {manifest && <p className="small muted">Cluster {manifest.cluster_id} · {Object.keys(manifest.members || {}).length} anggota · {Object.keys(manifest.assignments || {}).length} nama assignment · {Object.values(manifest.priorities || {}).reduce((n, x) => n + (Array.isArray(x) ? x.length : 0), 0)} slot prioritas terisi.</p>}
        {draftMeta && <Notice tone="info" title={`Draft persisten · revisi ${draftMeta.revision}`}>SHA-256 {draftMeta.sha256} · terakhir disimpan {draftMeta.updated_at ? new Date(draftMeta.updated_at).toLocaleString("id-ID") : "—"}. Draft dipulihkan saat frontend dibuka ulang.</Notice>}
        {!manifest && manifestText && <Notice tone="err">JSON manifest belum valid. Periksa tanda kutip, koma, dan struktur objek.</Notice>}
        <label className="field"><input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} /> Saya memahami bahwa semua PC anggota harus dihentikan sebelum manifest baru diaktifkan.</label>
        <button className="btn btn-primary" disabled={busy || !canEdit || activeWorkCount > 0} onClick={saveConfig}>Simpan konfigurasi untuk restart</button>
        <div className="small muted">Katalog proyek tersedia: {(catalog.projects || []).length}. Contoh: {(catalog.projects || []).slice(0, 8).map((p) => p.name).join(" · ") || "belum ada proyek lokal"}</div>
      </Card>

      <Card title="Rekonsiliasi duplikasi dan perpindahan owner">
        <p className="small muted">Progres tertinggi hanya menghasilkan rekomendasi. Pekerjaan aktif, bukti snapshot yang belum lengkap, atau konflik identitas memblokir usulan. Tidak ada file media, proyek, cache, atau hasil lama yang dihapus otomatis.</p>
        <button className="btn" disabled={busy || status?.mode === "independent" || status?.identity?.id !== status?.coordinator} onClick={suggestProgress}>Buat draft dari progres terbaik</button>
        {progressDraft?.changes && <div className="table-wrap"><table className="table"><thead><tr><th>Lokasi</th><th>Owner lama</th><th>Usulan owner</th><th>Video bukti</th></tr></thead><tbody>{progressDraft.changes.map((x, i) => <tr key={`${x.location}-${i}`}><td>{x.location}</td><td>{status?.members?.[x.from] || x.from}</td><td>{status?.members?.[x.to] || x.to}</td><td>{x.observed_videos}</td></tr>)}</tbody></table></div>}
        {progressDraft?.blocked?.length > 0 && <Notice tone="warn">{progressDraft.blocked.length} kelompok lokasi diblokir karena bukti belum lengkap, pekerjaan aktif, atau konflik identitas. Detail tersimpan dalam hasil draft.</Notice>}
      </Card>
    </section>
  );
}
