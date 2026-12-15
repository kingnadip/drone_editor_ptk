import { useEffect, useMemo, useRef, useState } from "react";
import ScoreChart from "../components/ScoreChart.jsx";
import Timeline from "../components/Timeline.jsx";
import VideoPlayer from "../components/VideoPlayer.jsx";
import { Card, Empty, ErrorBox, Field, Loading, Modal, Notice, ProgressBar, Segmented, StatusBadge, Tag,
  useAction, useConfirm } from "../components/ui.jsx";
import { navigate, useLoad, usePolling } from "../hooks/useApi.js";
import { api, dirLabel, fmtSec, parseTime } from "../services/api.js";
import DurationSlider from "../components/DurationSlider.jsx";
import SegmentSelector from "../components/SegmentSelector.jsx";

const TRAFFIC = ["Normal", "Normal Lancar", "Lancar", "Ramai Lancar", "Ramai", "Padat", "Padat Merayap", "Macet", "Tidak Teridentifikasi"];

const REJECTION_LABELS = {
  AUTOFOCUS_BLUR: "Fokus buram / blur",
  OBSTRUCTION: "Objek menghalangi area pantau",
  WRONG_MONITORING_AREA: "Area tidak sesuai target pemantauan",
  AREA_NOT_VERIFIED: "Kecocokan area belum terverifikasi",
  FOCUS_OUTSIDE_MONITORED_AREA: "Fokus kamera di luar area pantau",
  LOW_TARGET_VISIBILITY: "Objek target kurang terlihat",
  TARGET_TOO_SMALL_IN_FRAME: "Objek target terlalu kecil",
  FRAMING_NOT_FOCUSED: "Komposisi gambar tidak fokus",
  FRAME_STUTTER: "Gerakan/frame patah atau tersendat",
  TAKEOFF_OR_SETTLING: "Fase take-off atau kamera belum stabil",
  UNSTABLE_CAMERA: "Kamera bergetar / tidak stabil",
  CAMERA_RETREATING: "Kamera menjauh dari objek target",
  SEMANTIC_OBSTRUCTION: "Hambatan visual terdeteksi",
  DENSE_FRAME_BLUR_AUDIT: "Audit detail menemukan frame buram",
  DENSE_FRAME_GLITCH_AUDIT: "Audit detail menemukan glitch visual",
  DENSE_FRAME_STUTTER_AUDIT: "Audit detail menemukan stutter / jeda timestamp",
  DENSE_FRAME_FREEZE_AUDIT: "Audit detail menemukan frame beku / berulang",
  DENSE_FRAME_SEVERE_UNDEREXPOSURE: "Gambar terlalu gelap",
  DENSE_FRAME_SEVERE_OVEREXPOSURE: "Gambar terlalu terang",
  FRAME_QUALITY_AUDIT_INCOMPLETE: "Audit kualitas frame belum lengkap",
  FRAME_QUALITY_AUDIT_NOT_RUN: "Audit kualitas frame belum dijalankan",
  QUALITY_REVIEW: "Membutuhkan pemeriksaan kualitas manual",
  NEAR_DUPLICATE_SCENE: "Adegan terlalu mirip dengan kandidat lain",
  LAST_RESORT_TINY_DEFECT: "Ada cacat visual kecil yang masih perlu ditinjau",
  BLUR: "Fokus buram / blur",
  STUTTER: "Gerakan/frame patah atau tersendat",
  TAKEOFF: "Fase take-off atau kamera belum stabil",
  WRONG_MONITORING_SCENE: "Area tidak sesuai target pemantauan",
  TARGET_VISIBILITY_LOW: "Objek target kurang terlihat",
  POOR_COMPOSITION: "Komposisi gambar tidak fokus",
  TARGET_TOO_FAR: "Objek target terlalu jauh",
  DRONE_STATIONARY_3S: "Drone/kamera diam selama minimal 3 detik · ditolak otomatis",
  DRONE_MOTION_UNVERIFIED: "Gerak drone tidak dapat diverifikasi · auto-select ditahan",
};

function candidateRejectionReasons(candidate) {
  const fx = candidate?.features || {};
  // PASS 5 menyimpan audit di dua lokasi untuk kompatibilitas; baca keduanya
  // tanpa memicu request/analisis ulang dari komponen UI.
  const audit = fx.frame_quality_audit || candidate?.frame_quality_audit
    || candidate?.adaptive_rescan?.frame_quality_audit
    || fx.adaptive_rescan?.frame_quality_audit || {};
  const semantic = fx.semantic_review || candidate?.semantic_review || {};
  const raw = [
    ...(Array.isArray(fx.rejection_reasons) ? fx.rejection_reasons : []),
    ...(Array.isArray(candidate?.rejection_reasons) ? candidate.rejection_reasons : []),
    ...(Array.isArray(fx.quality_flags) ? fx.quality_flags : []),
    ...(Array.isArray(candidate?.quality_flags) ? candidate.quality_flags : []),
    ...(Array.isArray(audit.rejection_reasons) ? audit.rejection_reasons : []),
    ...(Array.isArray(audit.quality_flags) ? audit.quality_flags : []),
  ];
  const reasons = [];
  const add = (value) => {
    if (value == null || value === "") return;
    // Beberapa pipeline mengirim objek {code, message, reason}, bukan string.
    const text = typeof value === "object"
      ? String(value.message || value.reason || value.label || value.code || "").trim()
      : String(value).trim();
    if (!text) return;
    const label = REJECTION_LABELS[text.toUpperCase()] || text.replaceAll("_", " ");
    if (!reasons.includes(label)) reasons.push(label);
  };
  raw.forEach(add);
  const count = (...values) => values.map(Number).find((n) => Number.isFinite(n) && n > 0) || 0;
  const blur = count(audit.blurred_frame_count, audit.blur_count, audit.blurry_frame_count, fx.blurred_frame_count);
  const glitch = count(audit.glitch_frame_count, audit.glitch_count, fx.glitch_frame_count);
  const gaps = count(audit.timestamp_gap_count, audit.timestamp_gaps, audit.stutter_count);
  const under = count(audit.severely_underexposed_frame_count, audit.underexposed_frame_count, audit.dark_frame_count);
  const over = count(audit.severely_overexposed_frame_count, audit.overexposed_frame_count, audit.bright_frame_count);
  if (blur) add(`Fokus buram / blur (${blur} sampel)`);
  if (glitch) add(`Audit detail menemukan glitch visual (${glitch} sampel)`);
  if (audit.freeze_detected || audit.freeze_count > 0 || audit.frozen_frame_count > 0) add("Frame beku atau gambar berulang terdeteksi");
  if (gaps) add(`Timestamp gap / stutter (${gaps} sampel)`);
  if (under) add(`Gambar terlalu gelap (${under} sampel)`);
  if (over) add(`Gambar terlalu terang (${over} sampel)`);
  if (audit.status === "incomplete") add("Audit kualitas frame belum mencakup seluruh sampel");
  if (audit.status === "rejected_no_viable_clean_interval") add("Tidak ditemukan rentang visual bersih yang layak dipotong");
  if (audit.status === "not_audited_sample_budget") add(audit.reason || "Audit detail belum dilakukan; kandidat wajib ditinjau manual");
  add(audit.reason); add(audit.failure_reason);
  add(fx.quality_gate_reason); add(fx.quality_reason); add(fx.rejection_reason);
  add(fx.target_scene_fit?.reason); add(fx.area_review_notes);
  add(semantic.reason); add(semantic.notes); add(candidate?.reason);
  add(candidate?.recommendation?.reason);
  const areaRejected = fx.area_validation === "rejected_wrong_area"
    || candidate?.candidate_status === "rejected_wrong_area"
    || (Array.isArray(fx.rejection_reasons) && fx.rejection_reasons.includes("wrong_monitoring_area"));
  if (areaRejected) add("Area tidak sesuai target pemantauan");
  if (audit.status === "rejected") add("Audit kualitas visual menolak kandidat");
  if (!reasons.length && (fx.eligible === false || audit.auto_cut_passed === false
      || String(candidate?.candidate_status || "").startsWith("rejected_"))) {
    add("Tidak lolos quality gate; rincian penyebab spesifik tidak tersedia dari hasil analisis");
  }
  return reasons;
}

function candidateAudit(candidate) {
  const fx = candidate?.features || {};
  return fx.frame_quality_audit || candidate?.frame_quality_audit
    || candidate?.adaptive_rescan?.frame_quality_audit
    || fx.adaptive_rescan?.frame_quality_audit || {};
}

const HARD_QUALITY_FLAGS = new Set([
  "WRONG_MONITORING_AREA", "AUTOFOCUS_BLUR", "OBSTRUCTION", "SEMANTIC_OBSTRUCTION",
  "FRAME_STUTTER", "UNSTABLE_CAMERA", "TAKEOFF_OR_SETTLING",
  "DENSE_FRAME_BLUR_AUDIT", "DENSE_FRAME_GLITCH_AUDIT", "DENSE_FRAME_STUTTER_AUDIT",
  "DENSE_FRAME_FREEZE_AUDIT", "DENSE_FRAME_SEVERE_UNDEREXPOSURE",
  "DENSE_FRAME_SEVERE_OVEREXPOSURE", "DRONE_STATIONARY_3S",
  "LOW_TARGET_VISIBILITY", "TARGET_TOO_SMALL_IN_FRAME", "FRAMING_NOT_FOCUSED",
]);

function candidateHardRejected(candidate) {
  const fx = candidate?.features || {};
  const audit = candidateAudit(candidate);
  const flags = [...(fx.quality_flags || []), ...(fx.rejection_reasons || []),
    ...(audit.quality_flags || []), ...(audit.rejection_reasons || [])].map((x) => String(x).toUpperCase());
  const areaWrong = fx.area_validation === "rejected_wrong_area"
    || fx.target_scene_fit?.state === "rejected_wrong_area"
    || candidate?.candidate_status === "rejected_wrong_area";
  const candidateStatus = String(candidate?.candidate_status || fx.candidate_status || "");
  const stationary = audit.drone_motion_audit?.stationary_detected === true
    || fx.drone_stationary_detected === true
    || candidate?.candidate_status === "rejected_drone_stationary_3s";
  const hardAuditStatus = ["rejected", "rejected_no_viable_clean_interval", "rejected_drone_stationary_3s"]
    .includes(String(audit.status || ""));
  const hardAuditDefect = audit.auto_cut_passed !== true && (Number(audit.blurred_frame_count || 0) > 0
    || Number(audit.glitch_frame_count || 0) > 0
    || Number(audit.timestamp_gap_count || 0) > 0
    || audit.freeze_detected === true
    || Number(audit.severely_underexposed_frame_count || 0) > 0
    || Number(audit.severely_overexposed_frame_count || 0) > 0);
  const areaReviewStates = new Set(["needs_operator_review", "pending_operator_review", "pending_local_vision", "no_scene_model_evidence"]);
  const nonAreaEligibilityFailure = fx.eligible === false && fx.area_gate_blocked !== true
    && !areaReviewStates.has(String(fx.area_validation || ""));
  return areaWrong || stationary || hardAuditStatus || hardAuditDefect || fx.hard_quality_rejected === true
    || fx.framing_validation === "rejected" || nonAreaEligibilityFailure
    || (candidateStatus.startsWith("rejected_") && candidateStatus !== "rejected_drone_motion_unverified")
    || candidateStatus === "rejected_quality"
    || flags.some((flag) => HARD_QUALITY_FLAGS.has(flag));
}

function candidateNeedsReview(candidate) {
  const fx = candidate?.features || {};
  const audit = candidateAudit(candidate);
  const motionUnverified = ["unverified", "unknown"].includes(String(audit.drone_motion_audit?.status || ""));
  const approvalInvalid = Boolean(candidate?.verified && !candidate?.operator_approval_allowed && candidate?.origin !== "operator");
  return !candidate?.deleted && (!candidate?.verified || approvalInvalid) && (
    fx.eligible === false || fx.auto_select_eligible === false || fx.requires_operator_review === true
    || motionUnverified || !audit.auto_cut_passed
    || ["needs_operator_review", "pending_operator_review", "pending_local_vision", "no_scene_model_evidence"]
      .includes(String(fx.area_validation || ""))
  );
}

function buildCandidateMarker(candidate, selected = false) {
  const fx = candidate.features || {};
  const rejected = Boolean(candidate.deleted) || candidateHardRejected(candidate);
  const reviewRequired = candidateNeedsReview(candidate);
  const reasons = candidateRejectionReasons(candidate);
  return {
    start: candidate.start, end: candidate.end, qualityFlags: reasons, rejected: candidateHardRejected(candidate),
    operatorRejected: Boolean(candidate.deleted),
    requiresReview: rejected || reviewRequired,
    className: `mk-${candidate.direction} ${selected ? "mk-active" : ""} ${candidate.edited ? "mk-edited" : ""} ${rejected ? "mk-rejected" : reviewRequired ? "mk-review" : ""}`,
    title: `${candidate.deleted ? "DITOLAK OPERATOR · " : ""}T${candidate.point_code} ${dirLabel(candidate.direction)}${reasons.length ? ` · ${reasons.join(" · ")}` : rejected ? " · Quality gate menahan kandidat" : reviewRequired ? " · Perlu review operator" : ""}`,
  };
}

// ====================================================================== pemilih batch
function BatchPicker() {
  const { data, loading } = useLoad((signal) => api.batches(undefined, { signal }), [], { persist: true });
  if (loading && !data) return <Loading />;
  const list = (data || []).filter((b) => b.stats.completed > 0);
  return (
    <div className="page">
      <header className="page-head"><div><h1>Review dan Editing</h1><p className="muted">Pilih batch yang sudah memiliki hasil analisis.</p></div></header>
      <Card>{list.length ? (
        <table className="table"><thead><tr><th>Batch</th><th>Proyek</th><th>Template</th><th>Siap review</th><th>Status</th></tr></thead>
          <tbody>{list.map((b) => (
            <tr key={b.id} className="clickable" tabIndex={0} aria-label={`Buka review batch ${b.name}`}
              onClick={() => navigate(`/review/${b.id}`)}
              onKeyDown={(event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); navigate(`/review/${b.id}`); } }}>
              <td><strong>{b.name}</strong></td><td>{b.project_name}</td><td>{b.template_name}</td>
              <td>{b.stats.completed} / {b.stats.total}</td><td><StatusBadge status={b.status} label={b.status_label} /></td></tr>))}
          </tbody></table>) : <Empty>Belum ada batch dengan hasil analisis.</Empty>}
      </Card>
    </div>
  );
}

// ====================================================================== baris kandidat
function CandidateEvidenceDetails({ c }) {
  const fx = c.features || {};
  const audit = candidateAudit(c);
  const semantic = fx.semantic_review || {};
  const fit = fx.target_scene_fit || {};
  const breakdown = c.quality_score_breakdown || fx.quality_score_breakdown || {};
  const components = Object.entries(breakdown.components_percent || {});
  const reasons = candidateRejectionReasons(c);
  const auditFrames = Number(audit.frames_reviewed || 0);
  const auditExpected = Number(audit.frames_expected || 0);
  const percent = c.overall_quality_percent ?? fx.overall_quality_percent
    ?? (c.quality_score != null ? Number(c.quality_score) * 100 : null);
  return (
    <details className="candidate-evidence">
      <summary>Detail skor, overlay & bukti audit</summary>
      <div className="candidate-evidence-grid">
        <div>
          <b>Skor kualitas gabungan</b>
          <div className="candidate-score-value">{percent == null ? "Belum tersedia" : `${Number(percent).toFixed(1)} / 100`}</div>
          <ProgressBar small value={Math.max(0, Math.min(1, Number(percent || 0) / 100))} label={false} />
          <div className="small muted">Cakupan bukti {Math.round(Number(breakdown.evidence_coverage || 0) * 100)}% · penalti {Number(breakdown.total_penalty_percent || 0).toFixed(1)}%</div>
          {components.length > 0 ? <div className="candidate-score-components">
            {components.map(([key, value]) => <div key={key}>
              <span>{key.replaceAll("_", " ")}</span><b>{Number(value).toFixed(1)}%</b>
              <ProgressBar small value={Math.max(0, Math.min(1, Number(value || 0) / 100))} label={false} />
            </div>)}
          </div> : <div className="small muted">Komponen skor historis tidak lengkap.</div>}
        </div>
        <div>
          <b>Audit frame & gerak kamera</b>
          <div className="small">Status: {audit.status || "belum ada audit"} · auto-cut: {audit.auto_cut_passed === true ? "lulus" : audit.auto_cut_passed === false ? "ditahan" : "belum diputuskan"}</div>
          <div className="small">Frame audit: {auditFrames}{auditExpected ? `/${auditExpected}` : ""} · blur {audit.blurred_frame_count || 0} · glitch {audit.glitch_frame_count || 0} · timestamp gap {audit.timestamp_gap_count || 0} · freeze {audit.freeze_detected ? "ya" : "tidak"}</div>
          <div className="small">Exposure: gelap {audit.severely_underexposed_frame_count || 0} · terlalu terang {audit.severely_overexposed_frame_count || 0}</div>
          {audit.drone_motion_audit && <div className="small">Gerak drone: {audit.drone_motion_audit.status || "—"} · diam terlama {Number(audit.drone_motion_audit.longest_stationary_run_seconds || 0).toFixed(2)} dtk · threshold {Number(audit.drone_motion_audit.stationary_threshold_px_per_second || 0).toFixed(3)} px/dtk · stationary {audit.drone_motion_audit.stationary_detected ? "terdeteksi" : "tidak terdeteksi"}</div>}
          {fx.quality_trim && <div className="small">Rentang bersih hasil trim: {Number(fx.quality_trim.selected_clean_start ?? c.start).toFixed(3)}–{Number(fx.quality_trim.selected_clean_end ?? c.end).toFixed(3)} dtk · dipangkas {Number(fx.quality_trim.removed_seconds || 0).toFixed(2)} dtk.</div>}
        </div>
        <div>
          <b>Verifikasi area & framing</b>
          <div className="small">Area: {fx.area_validation || "tidak dievaluasi"} · kecocokan {fx.area_match_score == null ? "—" : `${Math.round(Number(fx.area_match_score) * 100)}%`}</div>
          <div className="small">Target template: {(c.target_cues || fx.target_cues || fx.area_target_cues || []).join(", ") || "tidak tersimpan pada kandidat"} · area wajib: {c.template_area_required || fx.template_area_required ? "ya" : "tidak"}</div>
          <div className="small">Target visibility: {semantic.target_visibility == null ? "—" : `${Math.round(Number(semantic.target_visibility) * 100)}%`} · coverage: {semantic.target_coverage_fraction == null ? "—" : `${Math.round(Number(semantic.target_coverage_fraction) * 100)}%`} · komposisi: {semantic.composition_score == null ? "—" : `${Math.round(Number(semantic.composition_score) * 100)}%`}</div>
          <div className="small">Fit: {fit.state || "belum ada"} · target_frame_ratio {fit.target_frame_ratio == null ? "—" : `${Number(fit.target_frame_ratio).toFixed(3)}`} · {fit.reason || fx.area_review_notes || semantic.target_notes || semantic.reason || "Tidak ada catatan area tambahan."}</div>
          {semantic.scene_labels?.length > 0 && <div className="small">Label adegan: {semantic.scene_labels.slice(0, 8).join(", ")}</div>}
          {semantic.weather_condition && <div className="small">Cuaca visual: {semantic.weather_condition} · confidence {Math.round(Number(semantic.weather_confidence || 0) * 100)}%</div>}
        </div>
        <div>
          <b>Alasan & keputusan</b>
          {reasons.length ? <ul>{reasons.map((reason) => <li key={reason}>{reason}</li>)}</ul> : <div className="small muted">Tidak ada alasan penolakan yang tercatat.</div>}
          <div className="small">Rekomendasi AI: {c.recommendation?.status || "belum tersedia"} · {c.recommendation?.reason || c.reason || "—"}</div>
          <div className="small">Keputusan operator: {c.deleted ? "ditolak" : c.verified ? "disetujui" : "menunggu"}</div>
          {c.operator_approval_reason && <div className="small muted">{c.operator_approval_reason}</div>}
        </div>
      </div>
    </details>
  );
}

function CandidateRow({ c, idx, points, playerRef, onChanged, finalId, run, confirm, selected, onSelect, onPickForFinal }) {
  const [f, setF] = useState({ start: c.start.toFixed(2), end: c.end.toFixed(2), point_code: c.point_code, direction: c.direction });
  useEffect(() => setF({ start: c.start.toFixed(2), end: c.end.toFixed(2), point_code: c.point_code, direction: c.direction }), [c]);
  const fx = c.features || {};
  const aiReview = fx.semantic_review || {};
  const targetFit = fx.target_scene_fit || {};
  const audit = candidateAudit(c);
  const deleted = Boolean(c.deleted);
  const qcRejected = fx.eligible === false || fx.auto_select_eligible === false;
  const qualityRejected = candidateHardRejected(c);
  const reviewRequired = candidateNeedsReview(c);
  const canApprove = Boolean(c.operator_approval_allowed) && !deleted && !qualityRejected;
  const approvalStillValid = Boolean(c.verified && (c.operator_approval_allowed || c.origin === "operator"));
  const areaState = fx.area_validation || "not_required";
  const areaLabels = {
    matched_by_local_vision: "Area cocok · Vision",
    matched_by_pretrained_scene: "Cocok · bukti visual lokal",
    matched_by_detector_temporal: "Cocok · objek + tracking temporal",
    needs_operator_review: "Review area",
    pending_operator_review: "Belum diperiksa",
    pending_local_vision: "Menunggu AI Vision",
    rejected_wrong_area: "Di luar template",
    no_scene_model_evidence: "Bukti area belum ada",
    not_required: "Tidak dibatasi area",
  };
  const areaTone = areaState === "matched_by_local_vision" ? "ok"
    : areaState === "matched_by_pretrained_scene" || areaState === "matched_by_detector_temporal" ? "info"
      : areaState === "not_required" ? "muted" : areaState === "rejected_wrong_area" ? "danger" : "warn";
  const dirty = !deleted && (Number(f.start) !== Number(c.start.toFixed(2)) || Number(f.end) !== Number(c.end.toFixed(2))
    || f.point_code !== c.point_code || f.direction !== c.direction);
  const save = () => run(() => api.updateCandidate(c.id, { start: parseTime(f.start), end: parseTime(f.end), point_code: f.point_code, direction: f.direction }), "Kandidat dikoreksi").then(onChanged);
  const status = deleted ? <Tag tone="danger">Ditolak operator</Tag>
    : approvalStillValid ? <Tag tone="ok">Disetujui operator</Tag>
      : c.verified ? <Tag tone="warn">Persetujuan lama · gate ulang</Tag>
      : qualityRejected ? <Tag tone="danger">Ditolak otomatis oleh quality gate</Tag>
        : reviewRequired || qcRejected ? <Tag tone="warn">Review wajib · auto-pick ditahan</Tag>
          : c.edited ? <Tag tone="info">Dikoreksi · menunggu keputusan</Tag>
            : c.origin === "operator" ? <Tag tone="ok">Segmen manual</Tag> : <Tag tone="muted">Menunggu keputusan</Tag>;
  return (
    <tr className={`${c.edited ? "row-edited" : ""} ${c.direction === "return" ? "row-ret" : ""} ${selected ? "row-sel" : ""} ${deleted ? "candidate-row-rejected" : ""}`} title={c.reason || ""}>
      <td>{idx + 1}{c.is_turnaround ? <span title="Mengandung putar balik"> ↻</span> : null}<div className="small muted">#{c.id}</div></td>
      <td><select disabled={deleted} value={f.point_code} onChange={(e) => setF({ ...f, point_code: e.target.value })}>
        {points.map((p) => <option key={p.code} value={p.code}>{p.code} · {p.name}</option>)}</select></td>
      <td><select disabled={deleted} value={f.direction} onChange={(e) => setF({ ...f, direction: e.target.value })}>
        <option value="outbound">Pergi</option><option value="return">Kembali</option></select></td>
      <td><div className="time-input"><input disabled={deleted} className="mono" value={f.start} onChange={(e) => setF({ ...f, start: e.target.value })} />
        <button disabled={deleted} title="Ambil posisi pemutar" onClick={() => setF({ ...f, start: playerRef.current.currentTime().toFixed(2) })}>⌖</button></div></td>
      <td><div className="time-input"><input disabled={deleted} className="mono" value={f.end} onChange={(e) => setF({ ...f, end: e.target.value })} />
        <button disabled={deleted} title="Ambil posisi pemutar" onClick={() => setF({ ...f, end: playerRef.current.currentTime().toFixed(2) })}>⌖</button></div></td>
      <td className="mono">{(parseTime(f.end) - parseTime(f.start)).toFixed(1)}s</td>
      <td className="candidate-quality-cell">
        <b>{c.overall_quality_percent != null ? `${Number(c.overall_quality_percent).toFixed(1)}/100` : c.quality_score != null ? `${(Number(c.quality_score) * 100).toFixed(1)}/100` : "—"}</b>
        <div className="small muted">Skor komposit · cakupan {Math.round(Number(c.quality_score_breakdown?.evidence_coverage || 0) * 100)}%</div>
        <div className="small muted">Blur {Math.round((fx.blur_fraction || 0) * 100)}% · halangan {Math.round((fx.obstruction_fraction || 0) * 100)}% · patah {Math.round((fx.stutter_fraction || 0) * 100)}%</div>
        <div className="small" title="Audit ulang frame rapat sebelum auto-cut">Audit: {audit.status || "belum ada"} · {audit.auto_cut_passed === true ? "PASS" : audit.auto_cut_passed === false ? "ditahan" : "pending"} · {audit.frames_reviewed || 0}/{audit.frames_expected || 0} frame</div>
        {fx.quality_trim && <div className="small" style={{ color: "#0f766e" }}>Trim bersih −{Number(fx.quality_trim.removed_seconds || 0).toFixed(2)} dtk</div>}
        <div className="small">Saran durasi AI: {Number(c.recommended_duration ?? (c.end - c.start)).toFixed(1)} dtk</div>
        <CandidateEvidenceDetails c={c} />
      </td>
      <td className="mono">{c.relevance_score != null ? Number(c.relevance_score).toFixed(2) : "—"}</td>
      <td className="mono" title="Keyakinan label titik (estimasi temporal)">{c.confidence != null ? `${Math.round(c.confidence * 100)}%` : "—"}</td>
      <td className="small">{c.traffic_suggestion ? <span title={c.traffic_recommendation?.evidence?.join("; ") || "Indikasi visual; perlu konfirmasi operator"}>{c.traffic_suggestion}*<div className="small muted">{c.traffic_recommendation?.confidence != null ? `${Math.round(c.traffic_recommendation.confidence * 100)}% · ` : ""}{c.traffic_recommendation?.method || c.traffic_suggestion_method || "heuristik kepadatan objek"}</div></span> : c.traffic_recommendation?.status === "insufficient_evidence" ? <span className="small muted" title={c.traffic_recommendation?.evidence?.join("; ") || "Belum cukup bukti untuk rekomendasi lalin"}>Belum cukup bukti<div className="small muted">YOLO/ONNX · review operator</div></span> : "—"}</td>
      <td>
        {status}
        {fx.area_validation && <div className="small" style={{ marginTop: 4 }}><Tag tone={areaTone}>{areaLabels[areaState] || areaState}</Tag>{fx.area_match_score != null && <span className="mono muted"> {Math.round(Number(fx.area_match_score) * 100)}%</span>}</div>}
        {c.recommendation && <div className="small muted" title={c.recommendation.reason || "Skor rekomendasi komposit; bukan probabilitas"}>AI: {c.recommendation.status || "review"} · {Number(c.recommendation.score_percent ?? c.overall_quality_percent ?? 0).toFixed(1)}/100</div>}
        {deleted && <div className="small muted">Bukti dan timestamp tetap disimpan; pulihkan untuk menilai ulang.</div>}
        {!deleted && !canApprove && !c.verified && <div className="small muted" title={c.operator_approval_reason || "Audit teknis belum lulus"}>{c.operator_approval_reason || "Belum memenuhi syarat persetujuan operator."}</div>}
        {(targetFit.reason || aiReview.target_notes || fx.area_review_notes) && <div className="small muted">Area: {targetFit.reason || aiReview.target_notes || fx.area_review_notes}</div>}
      </td>
      <td className="nowrap candidate-actions">
        <button className="btn btn-sm" title="Putar rentang kandidat" onClick={() => playerRef.current?.playRange(parseTime(f.start), parseTime(f.end))}>▶</button>
        <button className={`btn btn-sm ${selected ? "btn-primary" : ""}`} title="Atur awal & akhir langsung di video" onClick={() => onSelect(c)}>⇔ Video</button>
        {dirty && <button className="btn btn-sm btn-primary" onClick={save}>Simpan</button>}
        {!deleted && !c.verified && <button className="btn btn-sm btn-primary" disabled={!canApprove || dirty} title={c.operator_approval_reason || "Setujui kandidat ini setelah memeriksa video dan bukti"}
          onClick={() => run(() => api.approveCandidate(c.id), "Kandidat disetujui operator").then(onChanged)}>✓ Pilih AI</button>}
        {!deleted && approvalStillValid && <Tag tone="ok">✓ Dipilih</Tag>}
        {!deleted && c.verified && !approvalStillValid && <button className="btn btn-sm btn-ghost" title="Batalkan persetujuan lama agar kandidat kembali ke antrean review" onClick={() => run(() => api.updateCandidate(c.id, { verified: false }), "Persetujuan lama dibatalkan").then(onChanged)}>Batalkan approval</button>}
        {!deleted && c.ai_start != null && c.edited && <button className="btn btn-sm btn-ghost" title="Kembalikan ke hasil AI" onClick={() => run(() => api.resetCandidate(c.id), "Dikembalikan ke hasil AI").then(onChanged)}>Reset AI</button>}
        {!deleted && approvalStillValid && !qualityRejected && <button className="btn btn-sm btn-ghost" title="Tambahkan kandidat yang telah disetujui ke video hasil" onClick={() => onPickForFinal(c)}>+ Final</button>}
        {deleted ? <button className="btn btn-sm btn-primary" onClick={() => run(() => api.restoreCandidate(c.id), "Kandidat dipulihkan ke daftar review").then(onChanged)}>↶ Pulihkan</button>
          : <button className="btn btn-sm btn-ghost" title="Tolak AI tanpa menghapus bukti sumber" onClick={async () => {
            if (!(await confirm({ title: "Tolak kandidat AI?", message: "Kandidat akan dipindahkan ke daftar Ditolak AI. Bukti dan timestamp tetap disimpan dan dapat dipulihkan. Jika sudah masuk video hasil, potongannya akan dikeluarkan dari timeline.", danger: true, confirmText: "Tolak AI" }))) return;
            const r = await run(() => api.rejectCandidate(c.id));
            if (r) {
              const affected = (r.removed_from_finals || [])[0];
              run(async () => true, affected ? `Kandidat ditolak · durasi hasil kini ${affected.duration.total} / ${affected.duration.target} dtk` : "Kandidat dipindahkan ke Ditolak AI");
              onChanged();
            }
          }}>✕ Tolak AI</button>}
      </td>
    </tr>
  );
}

/** Status review video: otomatis "Selesai direview" bila semua kandidat terverifikasi, atau ditandai manual. */
function ReviewStatusBar({ v, cands, run, onChanged }) {
  const item = v?.item;
  if (!item || !["review", "done"].includes(item.status)) return null;
  const active = cands.filter((c) => !c.deleted);
  const unverified = active.filter((c) => !c.verified).length;
  const approvable = active.filter((c) => !c.verified && c.operator_approval_allowed).length;
  const rejected = cands.filter((c) => c.deleted).length;
  const done = item.status === "done";
  return (
    <div className={`notice ${done ? "notice-ok" : "notice-info"} review-status`}>
      <div>
        <b>Status: {item.status_label}</b>
        <div className="small">{done ? "Video ini sudah ditandai selesai direview. Keputusan kandidat tetap dapat diubah atau dipulihkan."
          : unverified ? `${unverified} kandidat aktif belum diputuskan · ${rejected} ditolak operator. Kandidat yang gagal audit teknis harus ditolak atau ditinjau manual; tombol persetujuan massal hanya menerima kandidat yang auditnya lulus.`
          : "Semua kandidat aktif sudah disetujui; kandidat yang ditolak tetap dapat dipulihkan."}</div>
      </div>
      <div className="row">
        {!done && approvable > 0 && <button className="btn btn-sm" onClick={async () => {
          const result = await run(() => api.verifyAll(v.id));
          if (result) {
            run(async () => true, `${result.verified} disetujui · ${result.blocked || 0} tetap ditahan quality gate`);
            onChanged();
          }
        }}>✓ Setujui yang layak</button>}
        {done
          ? <button className="btn btn-sm btn-ghost" onClick={() => run(() => api.setReviewed(v.id, false), "Status dikembalikan ke Menunggu review").then(onChanged)}>Batalkan status selesai</button>
          : <button className="btn btn-sm btn-primary" onClick={() => run(() => api.setReviewed(v.id, true), "Video ditandai selesai direview").then(onChanged)}>Tandai selesai direview</button>}
      </div>
    </div>
  );
}

/** Persetujuan massal hanya menerima kandidat yang lulus audit teknis. */
function VerifyAllBatchButton({ batch, items, onDone }) {
  const [run, busy] = useAction();
  const confirm = useConfirm();
  const pending = items.filter((x) => x.status === "review").length;
  if (!pending) return null;
  return (
    <button className="btn btn-primary" disabled={busy} title="Setujui kandidat yang audit teknisnya lulus pada seluruh video batch" onClick={async () => {
      if (!(await confirm({ title: "Setujui kandidat yang layak?", message: `Pada ${pending} video, hanya kandidat dengan audit frame teknis yang lulus dan tanpa cacat hard-gate yang akan disetujui. Area yang belum meyakinkan tetap menunggu keputusan operator; kandidat dengan audit gagal tidak akan dipaksakan masuk hasil.`, confirmText: "Setujui yang layak" }))) return;
      const r = await run(() => api.verifyAllBatch(batch.id));
      if (r) { run(async () => true, `${r.verified} disetujui · ${r.blocked || 0} tetap ditahan · ${r.videos} video`); onDone(); }
    }}>✓ Setujui yang layak ({pending} video)</button>
  );
}

// ====================================================================== tab kandidat
function CandidatesTab({ batch, items, template, videoId, setVideoId, finalId, onOpenFinal }) {
  const playerRef = useRef(null);
  const vid = useLoad(async (signal) => (videoId ? api.video(videoId, { signal }) : null), [videoId]);
  // Keep soft-rejected candidates visible so the operator can inspect and restore them.
  const cands = useLoad(async (signal) => (videoId ? api.candidates(videoId, { signal, includeDeleted: true }) : []), [videoId]);
  const [run] = useAction();
  const confirm = useConfirm();
  const [add, setAdd] = useState({ start: "", end: "", point_code: "", direction: "outbound" });
  const [candidateFilter, setCandidateFilter] = useState("all");
  const [showDetectionOverlay, setShowDetectionOverlay] = useState(true);
  const [playheadTime, setPlayheadTime] = useState(0);
  const points = template?.points || [];
  const v = vid.data;
  const res = v?.analysis?.result;
  const performanceRows = Object.entries(res?.performance_stage_seconds || {})
    .filter(([, seconds]) => Number.isFinite(Number(seconds)));
  const decoderAccess = res?.adaptive_rescan?.profile?.decoder_access || {};
  const pass1Cache = res?.pass1_feature_cache || {};
  const riskAudit = res?.adaptive_rescan?.profile?.risk_based_audit || {};
  const reload = () => { cands.reload(); vid.reload(); };
  useEffect(() => {
    const on = () => { cands.reload(); vid.reload(); };
    window.addEventListener("dvp:reload", on);
    return () => window.removeEventListener("dvp:reload", on);
  }, []); // eslint-disable-line react-hooks/exhaustive-deps
  const [sel, setSel] = useState({ start: 0, end: 5, candId: null });
  useEffect(() => { setSel({ start: 0, end: Math.min(5, v?.duration || 5), candId: null }); }, [videoId, v?.duration]);
  const selCand = (cands.data || []).find((c) => c.id === sel.candId);
  const selIndex = (cands.data || []).findIndex((c) => c.id === sel.candId);
  // Normalisasi alasan hanya sekali per pembaruan data kandidat; dipakai bersama
  // oleh player dan timeline agar tidak menghitung ulang daftar alasan saat render.
  const candidateMarkers = useMemo(() => (cands.data || []).map((candidate) =>
    ({ candidateId: candidate.id, ...buildCandidateMarker(candidate) })), [cands.data]);
  const selectedCandidateMarkers = useMemo(() => candidateMarkers.map((marker) => ({
    ...marker,
    className: `${marker.className} ${marker.candidateId === sel.candId ? "mk-active" : ""}`,
  })), [candidateMarkers, sel.candId]);
  const pickCandidate = (c) => {
    if (sel.candId === c.id) { setSel({ ...sel, candId: null }); return; }
    setSel({ start: c.start, end: c.end, candId: c.id });
    playerRef.current?.seek(c.start);
  };
  const verifyAll = async () => {
    const r = await run(() => api.verifyAll(videoId));
    if (r) { run(async () => true, `${r.verified} kandidat disetujui · ${r.blocked || 0} tetap ditahan quality gate`); reload(); }
  };
  const pickForFinal = async (candidate) => {
    await run(async () => {
      if (candidate.origin !== "operator" && !candidate.operator_approval_allowed) {
        throw new Error(candidate.operator_approval_reason || "Kandidat belum memenuhi syarat persetujuan teknis.");
      }
      if (!candidate.verified) await api.approveCandidate(candidate.id);
      let final = null;
      if (finalId) {
        const selected = await api.final(finalId).catch(() => null);
        if (selected?.source_video_id === Number(videoId)) final = selected;
      }
      if (!final) {
        const existing = await api.batchFinals(batch.id);
        final = (existing || []).find((entry) => Number(entry.source_video_id) === Number(videoId)) || null;
      }
      if (!final) final = await api.createFinal({ project_id: batch.project_id, batch_id: batch.id,
        source_video_id: Number(videoId), target_duration: Number(batch.final_duration || 15), trip_mode: batch.trip_mode || "both" });
      const latest = final.segments ? final : await api.final(final.id);
      if ((latest.segments || []).some((segment) => Number(segment.candidate_id) === Number(candidate.id))) {
        onOpenFinal?.(final.id);
        return final;
      }
      await api.addSegment(final.id, { candidate_id: candidate.id });
      onOpenFinal?.(final.id);
      return final;
    }, "Kandidat disetujui dan ditambahkan ke video hasil").then((result) => { if (result) reload(); });
  };
  const ready = items.filter((x) => ["review", "done"].includes(x.status));
  const allCandidates = cands.data || [];
  const activeCandidates = allCandidates.filter((candidate) => !candidate.deleted);
  const candidateCounts = {
    all: allCandidates.length,
    pending: activeCandidates.filter((candidate) => !candidate.verified && !candidateHardRejected(candidate)).length,
    approvable: activeCandidates.filter((candidate) => !candidate.verified && candidate.operator_approval_allowed).length,
    approved: activeCandidates.filter((candidate) => candidate.verified).length,
    rejected: allCandidates.filter((candidate) => candidate.deleted).length,
    hard: activeCandidates.filter((candidate) => candidateHardRejected(candidate)).length,
    review: activeCandidates.filter((candidate) => candidateNeedsReview(candidate) && !candidateHardRejected(candidate)).length,
  };
  const visibleCandidates = allCandidates.filter((candidate) => {
    if (candidateFilter === "pending") return !candidate.deleted && !candidate.verified && !candidateHardRejected(candidate);
    if (candidateFilter === "approved") return !candidate.deleted && candidate.verified;
    if (candidateFilter === "rejected") return Boolean(candidate.deleted);
    if (candidateFilter === "hard") return !candidate.deleted && candidateHardRejected(candidate);
    if (candidateFilter === "review") return candidateNeedsReview(candidate) && !candidateHardRejected(candidate);
    return true;
  });
  const selectedEvidenceCandidate = allCandidates.find((candidate) => candidate.id === sel.candId);
  const visibleDetectionEvidence = useMemo(() => {
    const snapshots = (res?.detection_snapshots || []).filter((snapshot) => snapshot.detections?.length);
    if (!snapshots.length) return [];
    const inCandidate = selectedEvidenceCandidate
      ? snapshots.filter((snapshot) => Number(snapshot.time) >= selectedEvidenceCandidate.start - 1.5
        && Number(snapshot.time) <= selectedEvidenceCandidate.end + 1.5)
      : [];
    const pool = inCandidate.length ? inCandidate : snapshots;
    return pool.slice().sort((a, b) => Math.abs(Number(a.time) - playheadTime) - Math.abs(Number(b.time) - playheadTime))
      .slice(0, 8).sort((a, b) => Number(a.time) - Number(b.time));
  }, [res?.detection_snapshots, selectedEvidenceCandidate?.id, selectedEvidenceCandidate?.start, selectedEvidenceCandidate?.end, playheadTime]);
  return (
    <div className="review-grid">
      <aside className="review-list">
        <h4>Video ({ready.length}/{items.length})</h4>
        {items.map((x) => (
          <button key={x.id} disabled={!["review", "done"].includes(x.status)} className={`list-item ${x.video_id === videoId ? "active" : ""}`}
            onClick={() => setVideoId(x.video_id)}>
            <div className="wrap-any"><strong>{x.filename}</strong></div>
            <div className="small muted">{fmtSec(x.duration)} · {x.candidate_count} kandidat</div>
            <StatusBadge status={x.status} label={x.status_label} />
          </button>
        ))}
      </aside>
      <div className="review-main">
        {!videoId ? <Card><Empty>Pilih video di sebelah kiri.</Empty></Card> : vid.loading && !v ? <Loading /> : v && (
          <>
            {res?.is_heuristic !== false && <Notice tone="warn" title="Hasil analisis masih berupa kandidat awal">
              {res?.point_identification === "manual" ? "Titik berasal dari pemetaan manual operator." :
                "Titik pemantauan diestimasi dari urutan temporal template (tanpa GPS dan belum ada model titik terlatih). "}
              {res?.is_heuristic ? " Deteksi objek belum aktif (tidak ada model) — skor aktivitas memakai heuristik gerak. " : ""}
              Verifikasi atau koreksi setiap kandidat; koreksi disimpan sebagai data pelatihan.
            </Notice>}
            <Card title={v.filename} actions={<span className="small muted">{v.width}×{v.height} · {v.fps?.toFixed(2)} fps · {v.codec}{v.has_proxy ? " · preview proxy" : ""}</span>}>
              <div className="overlay-controls">
                <label className="check"><input type="checkbox" checked={showDetectionOverlay} onChange={(event) => setShowDetectionOverlay(event.target.checked)} /> Tampilkan overlay bounding box AI</label>
                <span className="small muted">{res?.detection_snapshots?.length || 0} snapshot · {res?.detection_snapshots?.filter((snapshot) => snapshot.detections?.length).length || 0} memiliki kotak · overlay mengikuti bukti timestamp, bukan menebak posisi objek.</span>
              </div>
              <VideoPlayer ref={playerRef} src={api.streamUrl(v.id)} duration={v.duration}
                onTime={setPlayheadTime}
                detectionSnapshots={res?.detection_snapshots || []}
                detectionStatus={{ detector: res?.detector, available: Boolean(res?.detector_available) }}
                showDetectionOverlay={showDetectionOverlay} markers={candidateMarkers} />
              <div className="detection-evidence-strip">
                <div><b>Bukti bounding box terdekat</b><span className="small muted"> {selectedEvidenceCandidate ? `· kandidat #${selectedEvidenceCandidate.id}` : "· berdasarkan posisi video"} · lompat ke timestamp sampel untuk melihat kotak aktual.</span></div>
                {visibleDetectionEvidence.length ? <div className="row wrap">
                  {visibleDetectionEvidence.map((snapshot, index) => <button key={`${snapshot.pass || 1}-${snapshot.time}-${index}`} className="btn btn-sm" onClick={() => {
                    playerRef.current?.pause(); playerRef.current?.seek(Number(snapshot.time) || 0);
                  }}>{fmtSec(snapshot.time || 0)} · {snapshot.detections.length} kotak</button>)}
                </div> : <span className="small muted">Tidak ada snapshot berkotak pada rentang kandidat/posisi ini. Buka daftar semua timestamp untuk memeriksa sampel lain.</span>}
              </div>
              <SegmentSelector duration={v.duration} fps={v.fps || 30} value={sel} playerRef={playerRef}
                onChange={(x) => setSel({ ...sel, ...x })}
                markers={selectedCandidateMarkers}
                label={selCand ? `Mengatur kandidat #${selIndex + 1} (Titik ${selCand.point_code} · ${dirLabel(selCand.direction)})` : "Pilih segmen di video"}
                actions={selCand ? <>
                  <button className="btn btn-sm btn-primary" onClick={() => run(() => api.updateCandidate(selCand.id, { start: sel.start, end: sel.end }), `Kandidat #${selIndex + 1} diperbarui`).then(reload)}>Simpan ke kandidat #{selIndex + 1}</button>
                  <button className="btn btn-sm btn-ghost" onClick={() => setSel({ ...sel, candId: null })}>Selesai</button>
                </> : <button className="btn btn-sm" onClick={() => setAdd({ ...add, start: sel.start.toFixed(3), end: sel.end.toFixed(3) })}
                  title="Isi awal & akhir di form 'Tambah segmen manual'">Pakai untuk segmen manual ↓</button>} />
              {res && <>
                {res.recommended_output_duration && <Notice tone={res.recommended_output_duration.seconds > 0 ? "info" : "warning"}
                  title={res.recommended_output_duration.seconds > 0
                    ? `Rekomendasi durasi output AI-assisted: ${res.recommended_output_duration.seconds} detik`
                    : "Footage belum mencukupi untuk rekomendasi durasi otomatis"}>
                  <div className="small">{res.recommended_output_duration.reason}</div>
                  <div className="small muted">Kapasitas footage layak: {Number(res.recommended_output_duration.usable_duration_seconds || 0).toFixed(1)} dtk · {res.recommended_output_duration.usable_candidate_count || 0} kandidat non-overlap. {res.recommended_output_duration.model_type || "Skor gabungan visual-temporal."}</div>
                  {res.recommended_output_duration.seconds > 0 && finalId && <button className="btn btn-sm btn-primary" style={{ marginTop: 8 }} onClick={() => run(() => api.updateFinal(finalId, { target_duration: res.recommended_output_duration.seconds }).then(() => api.selectSegments(finalId)), `Target output diubah ke ${res.recommended_output_duration.seconds} detik sesuai rekomendasi`).then(() => window.dispatchEvent(new Event("dvp:reload")))}>Terapkan rekomendasi ke video hasil</button>}
                  <div className="small muted" style={{ marginTop: 5 }}>Target dapat diubah kapan saja melalui slider durasi. Rekomendasi ini berbasis kualitas visual/temporal dan kapasitas segmen, bukan durasi wajib.</div>
                </Notice>}
                {res.analysis_passes?.length > 0 && <Notice tone="info" title="Tahapan analisis AI / visual yang dijalankan">
                  <div className="analysis-info small">{res.analysis_passes.map((pass) => { const statusLabel = ({ done: "selesai", queued_for_export: "menunggu render export", not_required: "tidak diperlukan", partial: "parsial", runtime_error: "runtime gagal" })[pass.status] || pass.status || "tidak tersedia"; return <span key={pass.number}><b>PASS {pass.number} · {pass.name}:</b> {statusLabel}{pass.frames_scanned ? ` · ${pass.frames_scanned} frame` : ""}{pass.frames_reviewed ? ` · ${pass.frames_reviewed} frame fokus` : ""}</span>; })}</div>
                </Notice>}
                {res.detection_overlay_available ? <div className="small muted" style={{ margin: "6px 0" }}>Overlay menampilkan bukti deteksi aktual di timestamp sampel dan interpolasi terbatas di antaranya. Kotak tidak digambar jika bukti temporal tidak memadai.</div>
                  : <div className="small muted" style={{ margin: "6px 0" }}>Deteksi kotak AI belum tersedia: model region YOLO/ONNX tidak aktif atau tidak menghasilkan objek pada frame sampel. Tidak ada kotak simulasi yang ditampilkan.</div>}
                <section className="notice" style={{marginTop: 10}}>
                  <b>Detail cakupan &amp; bukti analisis</b>
                  <div className="analysis-info small">
                    <span>Frame fitur: {res.samples ?? '—'}</span>
                    <span>Sampling fitur: {res.analysis_profile?.sample_fps ?? '—'} FPS</span>
                    <span>Sampling deteksi: {res.analysis_profile?.detector_fps ?? '—'} FPS</span>
                    <span>Lebar fitur: {res.analysis_profile?.analysis_width ?? '—'} px</span>
                    <span>Track stabil (sampel): {res.sampled_tracking?.stable_tracks ?? "—"} · sesi {res.sampled_tracking?.epochs ?? "—"}</span><span>Estimasi track unik: {res.sampled_tracking?.unique_sampled_tracks_estimate ?? "—"}</span><span>Snapshot deteksi: {res.detection_snapshots?.length ?? 0}</span>
                    <span>Snapshot dengan objek: {res.detection_snapshots?.filter(s=>s.detections?.length).length ?? 0}</span>
                    <span>Durasi sumber: {fmtSec(res.duration || v.duration || 0)}</span>
                  </div>
                  <div className="small muted">Kotak hijau adalah deteksi; kotak jingga / ? adalah kandidat klasifikasi. Overlay hanya menampilkan bukti pada timestamp sampel atau track yang benar-benar terhubung. Jika kotak tidak muncul, klik timestamp bukti untuk melompat ke frame deteksi. Data lama tidak otomatis memperoleh deteksi baru.</div>
                  {!!res.detection_snapshots?.length && <details><summary>Daftar timestamp bukti deteksi</summary><div style={{maxHeight:220,overflow:'auto'}}>{res.detection_snapshots.map((s,i)=><div key={i} className="small"><button className="btn btn-sm" onClick={()=>{playerRef.current?.pause();playerRef.current?.seek(Number(s.time)||0);}}>{fmtSec(s.time || 0)}</button> · PASS {s.pass || 1} · {s.detections?.length || 0} kotak / {s.raw_detection_count ?? "—"} deteksi mentah · {[...new Set((s.detections || []).map(d=>d.label || d.class_name || 'object'))].join(', ') || 'tidak ada deteksi'}</div>)}</div></details>}
                </section>
                {(performanceRows.length > 0 || decoderAccess.planned_samples != null) && <details className="analysis-performance">
                  <summary>Profiler performa Trimmer · waktu setiap tahap dan akses decoder</summary>
                  {performanceRows.length > 0 && <div className="analysis-info small">
                    {performanceRows.map(([stage, seconds]) => <span key={stage}>{stage}: <b>{Number(seconds).toFixed(2)} dtk</b></span>)}
                  </div>}
                  {decoderAccess.planned_samples != null && <div className="small muted" style={{ marginTop: 6 }}>
                    PASS 5: {decoderAccess.decoded_samples ?? 0}/{decoderAccess.planned_samples} sampel ·
                    seek berhasil {decoderAccess.seek_successes ?? 0}/{decoderAccess.seek_attempts ?? 0} ·
                    grab perantara {decoderAccess.grabbed_frames ?? 0} frame ·
                    positioning {decoderAccess.position_seconds ?? 0} dtk ·
                    pembacaan {decoderAccess.read_seconds ?? 0} dtk ·
                    metrik kualitas {decoderAccess.quality_metrics_seconds ?? 0} dtk.
                    {decoderAccess.position_verified === false ? " Posisi decoder tidak dapat diverifikasi; kandidat yang auditnya tidak lengkap tetap review-only." : ""}
                  </div>}
                  <div className="small muted" style={{ marginTop: 6 }}>
                    PASS 1 persistent feature cache: <b>{pass1Cache.hit ? "HIT · sampel dipulihkan" : pass1Cache.enabled ? "MISS · dihitung dan disimpan bila valid" : "tidak aktif"}</b>
                    {pass1Cache.stats?.entries != null ? ` · ${pass1Cache.stats.entries} entri tersimpan` : ""}
                    {pass1Cache.reason ? ` · ${pass1Cache.reason}` : ""}
                  </div>
                  {riskAudit.planned_unique_frames != null && <div className="small muted" style={{ marginTop: 4 }}>
                    PASS 5 risk-based audit: {riskAudit.high || 0} kandidat risiko tinggi · {riskAudit.medium || 0} sedang · {riskAudit.low || 0} rendah · {riskAudit.selected_peaks || 0} puncak risiko · {riskAudit.additional_frames || 0} frame tambahan terarah.
                  </div>}
                  {res?.performance_profile?.slowest_pass && <div className="small muted" style={{ marginTop: 4 }}>
                    Tahap terlama: PASS {res.performance_profile.slowest_pass.pass} ({Number(res.performance_profile.slowest_pass.seconds || 0).toFixed(2)} dtk) · total profiler {Number(res.performance_profile.total_seconds || 0).toFixed(2)} dtk.
                  </div>}
                </details>}
                <ScoreChart curve={res.curve} zones={res.zones} events={res.events} duration={v.duration} />
                <div className="legend-line small muted"><span className="lg-q">— kualitas</span> <span className="lg-a">— aktivitas</span> <span>| putar balik</span> <span>pita atas: zona titik (biru pergi, ungu kembali)</span></div>
                {res.candidate_pool && <div className="stats" style={{ marginTop: 10 }}>
                  <div className="stat"><div className="stat-value">{res.candidate_pool.total ?? 0}</div><div className="stat-label">Kandidat dibuat adaptif</div></div>
                  <div className="stat"><div className="stat-value">{res.candidate_pool.eligible ?? 0}</div><div className="stat-label">Lolos quality gate</div></div>
                  <div className="stat"><div className="stat-value">{res.candidate_pool.rejected_or_review ?? 0}</div><div className="stat-label">Tidak lolos otomatis</div></div>
                  <div className="stat"><div className="stat-value">{res.candidate_pool.selected_non_overlapping ?? 0}</div><div className="stat-label">Dipilih AI untuk hasil</div></div>
                  <div className="stat"><div className="stat-value">{res.candidate_pool.fallback_tolerated_count ?? 0}</div><div className="stat-label">Fallback defect singkat (opsi terakhir)</div><div className="stat-hint">{res.candidate_pool.fallback_available_count ?? 0} kandidat tersedia</div></div>
                </div>}
                <div className="analysis-info small">
                  <span>Detektor: <b>{res.detector === "none" ? "tidak ada (heuristik)" : res.detector}</b></span>
                  <span>Aktivitas: {res.activity_method}</span>
                  {res.turnaround?.time != null && <span>Putar balik: <b>{fmtSec(res.turnaround.time)}</b> (keyakinan {Math.round((res.turnaround.confidence || 0) * 100)}%{res.turnaround.motion_reversal ? ", arah gerak berbalik" : ""})</span>}
                  <span>Frame buram: {Math.round((res.blurry_fraction || 0) * 100)}%</span>
                  <span>Indikasi patah: {Math.round((res.stutter_fraction || 0) * 100)}%</span>
                  {res.flight_start_seconds != null && <span>Awal stabil: {fmtSec(res.flight_start_seconds)}</span>}
                  <span>Vision semantik: {res.semantic_candidates_checked ? `${res.semantic_candidates_checked} kandidat · ${res.semantic_frames_checked || 0} frame diperiksa` : "tidak diaktifkan"}</span>
                  <span>Rentang aman: {res.safe_intervals?.length || 0}</span>
                  {res.area_validation_mode && <span title="Kecocokan area dinilai dari frame dan deskripsi titik, bukan GPS">Validasi area: {res.area_validation_mode}</span>}
                  <span>Waktu analisis: {res.elapsed_sec}s · perangkat {v.analysis.device}</span>
                </div>
                {res.model_suite && <Notice tone="info" title="AI yang benar-benar dijalankan pada proses editing">
                  <div className="small">
                    <b>Visual CNN:</b> {res.model_suite.preferred_backbone || "RT-DETRv4-S / YOLOX-S fallback / OpenCV evidence"} — {res.model_suite.pretrained_visual_inference?.available
                      ? `${res.model_suite.pretrained_visual_inference.candidates_scored || 0} kandidat / ${res.model_suite.pretrained_visual_inference.frames_scored || 0} frame dianalisis`
                      : `fallback OpenCV (${res.model_suite.pretrained_visual_inference?.reason || "bobot/runtime belum tersedia"})`}
                  </div>
                  <div className="small"><b>Temporal:</b> {res.model_suite.selected_temporal_architecture || "OpenCV temporal"}
                    {res.model_suite.temporal_auto_cut_enabled ? " · lolos gerbang validasi auto-cut" : " · mode evaluasi/review, bukan auto-reject"}
                  </div>
                  <div className="small"><b>Deteksi objek:</b> {res.detector || "OpenCV"}
                    {res.model_suite.detector_runtime_self_tested ? " · self-test runtime lulus" : " · mode fallback / belum diuji"}
                  </div>
                  {res.model_suite.detector_note && <div className="small muted">{res.model_suite.detector_note}</div>}
                  {res.model_suite.detector_video_preflight && <div className="small muted">Uji frame sumber: {res.model_suite.detector_video_preflight.ok ? `${res.model_suite.detector_video_preflight.frames_tested || 0} frame lolos` : (res.model_suite.detector_video_preflight.reason || "fallback aktif")}{res.model_suite.detector_video_preflight.fallback ? ` · fallback ${res.model_suite.detector_video_preflight.fallback}` : ""}</div>}
                  <div className="small muted">Arsitektur kandidat lain (LRCN/CNN–LSTM, ConvLSTM, 3D CNN–GRU, CNN–Transformer) dipilih pada proses training; inference otomatis hanya mengaktifkan model ONNX yang tersedia dan lolos validasi.</div>
                </Notice>}
                {res.warnings?.length > 0 && <Notice tone="warn">{res.warnings.map((w, i) => <div key={i}>• {w}</div>)}</Notice>}
              </>}
              {v.analysis?.status === "failed" && <Notice tone="err">{v.analysis.error}</Notice>}
            </Card>
            <ReviewStatusBar v={v} cands={cands.data || []} run={run} onChanged={reload} />
            <Card title={`Kandidat segmen (${candidateCounts.all}) · aktif ${activeCandidates.length} · ditolak ${candidateCounts.rejected}`} actions={<>
              <span className="small muted">Template {template?.name} · waktu dalam detik</span>
              <button className="btn btn-sm" onClick={() => onOpenFinal?.(null)}>Video hasil & timeline</button>
              <button className="btn btn-sm btn-primary" disabled={!candidateCounts.approvable} onClick={verifyAll}
                title="Setujui kandidat yang audit teknisnya lulus; kandidat dengan hard-gate tetap ditahan">✓ Setujui yang layak</button>
            </>}>
              <div className="candidate-filter-row">
                <Segmented value={candidateFilter} onChange={setCandidateFilter} options={[
                  { value: "all", label: `Semua ${candidateCounts.all}` },
                  { value: "pending", label: `Menunggu ${candidateCounts.pending}` },
                  { value: "approved", label: `Dipilih ${candidateCounts.approved}` },
                  { value: "review", label: `Review ${candidateCounts.review}` },
                  { value: "hard", label: `Quality gate ${candidateCounts.hard}` },
                  { value: "rejected", label: `Ditolak operator ${candidateCounts.rejected}` },
                ]} />
              </div>
              {candidateCounts.all === 0 && <Notice tone="warn" title="Belum ada baris kandidat tersimpan">
                Hasil analisis melaporkan {res?.candidate_pool?.total ?? v.item?.candidate_count ?? 0} kandidat, tetapi endpoint kandidat tidak mengembalikan baris. Jangan hapus database atau jalankan analisis ulang dahulu. Periksa log penyimpanan kandidat agar bukti lama tidak tertimpa.
              </Notice>}
              {candidateCounts.rejected > 0 && <Notice tone="info">Kandidat yang ditolak tidak dihapus permanen. Pilih filter <b>Ditolak operator</b> untuk melihat bukti dan gunakan <b>Pulihkan</b> agar kandidat kembali ke antrean review.</Notice>}
              <div className="table-wrap">
                <table className="table table-compact">
                  <thead><tr><th>#</th><th>Titik</th><th>Arah</th><th>Awal</th><th>Akhir</th><th>Durasi</th><th>Kualitas & bukti</th><th>Relevansi</th><th>Keyakinan</th><th>Saran lalin</th><th>Keputusan</th><th>Aksi</th></tr></thead>
                  <tbody>{visibleCandidates.map((c, i) => <CandidateRow key={c.id} c={c} idx={i} points={points} playerRef={playerRef}
                    onChanged={reload} finalId={finalId} run={run} confirm={confirm}
                    selected={c.id === sel.candId} onSelect={pickCandidate} onPickForFinal={pickForFinal} />)}</tbody>
                </table>
                {!visibleCandidates.length && <Empty>Tidak ada kandidat pada filter ini.</Empty>}
              </div>
              {candidateCounts.all > 0 && <p className="small muted">Pilih AI = persetujuan operator setelah audit teknis lulus. Tolak AI = soft reject yang dapat dipulihkan. Kandidat area ambigu dapat disetujui operator bila PASS-5 lulus; area yang terbukti salah, frame rusak, atau audit teknis gagal tetap diblokir. * Saran lalu lintas AI belum tervalidasi.</p>}
              <div className="add-row">
                <strong className="small">Tambah segmen manual:</strong>
                <div className="time-input"><input placeholder="awal" className="mono" value={add.start} onChange={(e) => setAdd({ ...add, start: e.target.value })} />
                  <button onClick={() => setAdd({ ...add, start: playerRef.current.currentTime().toFixed(2) })}>⌖</button></div>
                <div className="time-input"><input placeholder="akhir" className="mono" value={add.end} onChange={(e) => setAdd({ ...add, end: e.target.value })} />
                  <button onClick={() => setAdd({ ...add, end: playerRef.current.currentTime().toFixed(2) })}>⌖</button></div>
                <select value={add.point_code} onChange={(e) => setAdd({ ...add, point_code: e.target.value })}>
                  <option value="">titik…</option>{points.map((p) => <option key={p.code} value={p.code}>{p.code} · {p.name}</option>)}</select>
                <select value={add.direction} onChange={(e) => setAdd({ ...add, direction: e.target.value })}>
                  <option value="outbound">Pergi</option><option value="return">Kembali</option></select>
                <button className="btn btn-sm btn-primary" disabled={!add.point_code || add.start === "" || add.end === ""} onClick={() =>
                  run(() => api.addCandidate(v.id, { start: parseTime(add.start), end: parseTime(add.end), point_code: add.point_code, direction: add.direction }), "Segmen ditambahkan")
                    .then((r) => { if (r) { setAdd({ ...add, start: "", end: "" }); reload(); } })}>Tambah</button>
              </div>
            </Card>
          </>
        )}
      </div>
    </div>
  );
}

// ====================================================================== tab video final
function SegmentEditor({ seg, final, playerRef, run, onChanged, points, confirm, index, count, onMove }) {
  const [f, setF] = useState({});
  const [replaceOpen, setReplaceOpen] = useState(false);
  const [pool, setPool] = useState([]);
  useEffect(() => setF({ start: seg.start.toFixed(2), end: seg.end.toFixed(2), allocated: seg.duration.toFixed(1), point_code: seg.point_code, direction: seg.direction, role: seg.role }), [seg]);
  const save = (body) => run(() => api.updateSegment(final.id, seg.id, body), "Segmen diperbarui").then(onChanged);
  const openReplace = async () => {
    const lists = await Promise.all([...new Set(final.segments.map((s) => s.video_id))].map((vid) => api.candidates(vid).then((cs) => cs.map((c) => ({ ...c })))));
    setPool(lists.flat().filter((c) => c.point_code === seg.point_code && c.id !== seg.candidate_id));
    setReplaceOpen(true);
  };
  return (
    <Card title={`Segmen #${index + 1} — ${seg.point_code ? `Titik ${seg.point_code} · ${dirLabel(seg.direction)}` : "Potongan pengisi"}`}
      actions={<span className="small muted">{seg.video_filename} {seg.edited ? <Tag tone="warn">dikoreksi operator</Tag> : <Tag tone="info">hasil AI</Tag>}</span>}>
      <div className="seg-editor">
        <Field label="Awal (dtk)"><div className="time-input"><input className="mono" value={f.start || ""} onChange={(e) => setF({ ...f, start: e.target.value })} />
          <button onClick={() => setF({ ...f, start: playerRef.current.currentTime().toFixed(2) })}>⌖</button></div></Field>
        <Field label="Akhir (dtk)"><div className="time-input"><input className="mono" value={f.end || ""} onChange={(e) => setF({ ...f, end: e.target.value })} />
          <button onClick={() => setF({ ...f, end: playerRef.current.currentTime().toFixed(2) })}>⌖</button></div></Field>
        <Field label="Alokasi durasi (dtk)"><input className="mono" value={f.allocated || ""} onChange={(e) => setF({ ...f, allocated: e.target.value })} /></Field>
        <Field label="Titik"><select value={f.point_code || ""} onChange={(e) => setF({ ...f, point_code: e.target.value })}>
          {points.map((p) => <option key={p.code} value={p.code}>{p.code} · {p.name}</option>)}</select></Field>
        <Field label="Arah"><select value={f.direction || ""} onChange={(e) => setF({ ...f, direction: e.target.value })}>
          <option value="outbound">Pergi</option><option value="return">Kembali</option></select></Field>
        <Field label="Peran"><select value={f.role || "point"} onChange={(e) => setF({ ...f, role: e.target.value })}>
          <option value="point">Titik utama</option><option value="support">Momen pendukung</option></select></Field>
      </div>
      <div className="row wrap">
        <button className="btn btn-sm" onClick={() => playerRef.current.playRange(parseTime(f.start), parseTime(f.end))}>▶ Putar segmen</button>
        <button className="btn btn-sm btn-primary" onClick={() => save({ start: parseTime(f.start), end: parseTime(f.end), point_code: f.point_code, direction: f.direction, role: f.role })}>Simpan timestamp</button>
        <button className="btn btn-sm" onClick={() => save({ start: parseTime(f.start), allocated: Number(f.allocated) })}>Terapkan alokasi</button>
        <button className="btn btn-sm" disabled={index === 0} onClick={() => onMove(-1)}>◀ Geser</button>
        <button className="btn btn-sm" disabled={index === count - 1} onClick={() => onMove(1)}>Geser ▶</button>
        <button className="btn btn-sm" onClick={openReplace}>Ganti footage</button>
        {seg.ai_start != null && <button className="btn btn-sm btn-ghost" onClick={() => run(() => api.resetSegment(final.id, seg.id), "Dikembalikan ke hasil AI").then(onChanged)}>Reset ke AI</button>}
        <button className="btn btn-sm btn-danger" onClick={async () => {
          if (await confirm({ title: "Hapus segmen dari timeline?", message: "Segmen dihapus dari video final (kandidat tetap tersedia).", danger: true, confirmText: "Hapus" }))
            run(() => api.deleteSegment(final.id, seg.id), "Segmen dihapus").then(onChanged);
        }}>Hapus</button>
      </div>
      <Modal open={replaceOpen} wide title={`Ganti footage titik ${seg.point_code}`} onClose={() => setReplaceOpen(false)}>
        {pool.length ? <table className="table table-compact"><thead><tr><th>Video</th><th>Arah</th><th>Awal</th><th>Akhir</th><th>Kualitas</th><th>Relevansi</th><th /></tr></thead>
          <tbody>{pool.map((c) => <tr key={c.id}><td>#{c.video_id}</td><td>{dirLabel(c.direction)}</td><td className="mono">{fmtSec(c.start)}</td><td className="mono">{fmtSec(c.end)}</td>
            <td>{c.overall_quality_percent != null ? `${Number(c.overall_quality_percent).toFixed(1)}/100` : c.quality_score?.toFixed(2) ?? "–"}</td><td>{c.relevance_score?.toFixed(2) ?? "–"}</td>
            <td><button className="btn btn-sm btn-primary" onClick={() => { setReplaceOpen(false); run(() => api.replaceSegment(final.id, seg.id, c.id), "Footage diganti").then(onChanged); }}>Pakai</button></td></tr>)}</tbody></table>
          : <Empty>Tidak ada kandidat lain untuk titik ini dalam video sumber.</Empty>}
      </Modal>
    </Card>
  );
}

function MetadataForm({ final, run, onChanged }) {
  const init = () => ({ location_name: final.location_name || "", traffic_condition: final.traffic_condition || "Tidak Teridentifikasi",
    event_date: final.event_date || "", event_time: final.event_time || "", custom_filename: final.custom_filename || "" });
  const [f, setF] = useState(init);
  useEffect(() => setF(init()), [final.id]); // eslint-disable-line react-hooks/exhaustive-deps
  return (
    <Card title="Metadata & nama file output">
      <div className="form">
        <div className="grid-2">
          <Field label="Nama lokasi"><input value={f.location_name} onChange={(e) => setF({ ...f, location_name: e.target.value })} /></Field>
          <Field label="Kondisi lalu lintas" hint="Default “Tidak Teridentifikasi”. Saran AI hanya ditampilkan bila model tersedia dan belum tervalidasi.">
            <select value={TRAFFIC.includes(f.traffic_condition) ? f.traffic_condition : "__manual"} onChange={(e) => setF({ ...f, traffic_condition: e.target.value === "__manual" ? "" : e.target.value })}>
              {TRAFFIC.map((t) => <option key={t}>{t}</option>)}<option value="__manual">Isi manual…</option></select>
            {!TRAFFIC.includes(f.traffic_condition) && <input placeholder="Kondisi lalin manual" value={f.traffic_condition} onChange={(e) => setF({ ...f, traffic_condition: e.target.value })} />}
          </Field>
          <Field label="Tanggal kejadian" hint={`Sumber waktu saat ini: ${final.time_source_resolved === "operator" ? "input operator" : final.time_source_resolved === "metadata" ? "metadata video" : "tidak tersedia — isi manual"}`}>
            <input type="date" min="2000-01-01" max="2050-12-31" value={f.event_date} onChange={(e) => setF({ ...f, event_date: e.target.value })} /></Field>
          <Field label="Waktu kejadian (24 jam)"><input type="time" value={f.event_time} onChange={(e) => setF({ ...f, event_time: e.target.value })} /></Field>
        </div>
        <Field label="Nama file standar"><div className="mono filename">{final.suggested_filename || <span className="text-err">{final.filename_error}</span>}</div></Field>
        <Field label="Nama file kustom (opsional)" hint="Harus tetap berformat Clipped_NamaSimpul_YYYY-MM-DD_HH.MM_KondisiLalin.mp4">
          <input className="mono" placeholder={final.suggested_filename || ""} value={f.custom_filename} onChange={(e) => setF({ ...f, custom_filename: e.target.value })} /></Field>
        <div className="row"><button className="btn btn-primary btn-sm" onClick={() => run(() => api.updateFinal(final.id, f), "Metadata disimpan").then(onChanged)}>Simpan metadata</button>
          <span className="small muted">Akan diekspor sebagai: <b className="mono">{final.output_filename || "–"}</b></span></div>
      </div>
    </Card>
  );
}

const fmtBytes = (b) => (b == null ? "–" : b >= 1e9 ? `${(b / 1e9).toFixed(2)} GB` : `${(b / 1e6).toFixed(1)} MB`);
const fmtRes = (w, h) => (w && h ? `${w} × ${h}` : "–");
const fmtFps = (f) => (f ? `${Number(f).toFixed(f % 1 ? 3 : 0).replace(/\.?0+$/, "")} fps` : "–");

function ExportInfo({ final }) {
  const sig = final.segments.map((s) => `${s.id}:${s.start}:${s.end}`).join("|");
  const info = useLoad((signal) => api.exportInfo(final.id, { signal }), [final.id, sig]);
  const d = info.data;
  if (info.loading && !d) return <p className="small muted">Menghitung informasi ekspor…</p>;
  if (!d || !d.sources?.length) return null;
  const o = d.output;
  return (
    <div className="export-info">
      <table className="table table-compact">
        <thead><tr><th>Video sumber</th><th>Resolusi</th><th>Frame rate</th><th>Durasi</th><th>Codec</th><th>Bitrate</th></tr></thead>
        <tbody>{d.sources.map((v) => (
          <tr key={v.id}><td className="small wrap-any">{v.filename}</td><td className="mono">{fmtRes(v.width, v.height)}</td>
            <td className="mono">{fmtFps(v.fps)}</td><td className="mono">{fmtSec(v.duration)}</td>
            <td className="small">{v.codec || "–"}{v.audio_codec ? ` / ${v.audio_codec}` : ""}</td>
            <td className="mono">{v.bit_rate ? `${(v.bit_rate / 1e6).toFixed(1)} Mbps` : "–"}</td></tr>))}</tbody>
      </table>
      <dl className="kv">
        <dt>Hasil</dt><dd><b className="mono">{fmtRes(o.width, o.height)}</b> · <span className="mono">{fmtFps(o.fps)}</span> · durasi <span className="mono">{d.duration.toFixed(1)} dtk</span> ({d.segments} segmen)
          {o.keeps_source_resolution && o.keeps_source_fps ? <Tag tone="ok">resolusi & fps asli</Tag> : <Tag tone="warn">disesuaikan</Tag>}</dd>
        <dt>Mode</dt><dd>{d.mode === "copy" ? <><Tag tone="ok">Tanpa re-encode (stream copy)</Tag> kualitas identik dengan sumber</> : <Tag tone="info">Re-encode kualitas tinggi</Tag>}
          <div className="small muted">{d.mode_reason}</div></dd>
        {d.quality && <><dt>Encoding</dt><dd className="small">{d.quality.codec} · {d.quality.encoder} · CRF {d.quality.crf} · preset {d.quality.preset} · {d.quality.pix_fmt} · {d.quality.audio}</dd></>}
        <dt>Perkiraan ukuran</dt><dd className="mono">≈ {fmtBytes(d.estimated_size_bytes)}</dd>
      </dl>
    </div>
  );
}

function ExportsPanel({ final }) {
  if (!final.exports?.length) return null;
  return (
    <Card title="Ekspor video hasil ini">
      <table className="table table-compact"><thead><tr><th>#</th><th>Jenis</th><th>Status</th><th>Progres</th><th>Mode</th><th>Output</th><th /></tr></thead>
        <tbody>{final.exports.map((e) => (
          <tr key={e.id}><td>{e.id}</td><td>{{ final: "Video hasil", individual: "Potongan individual", preview: "Preview" }[e.kind]}</td>
            <td><StatusBadge status={e.status === "done" ? "done" : e.status === "failed" ? "failed" : "running"} label={e.status} /></td>
            <td style={{ width: 150 }}><ProgressBar small value={e.progress} label={e.status === "running" || e.status === "queued" ? `${Math.round((e.progress || 0) * 100)}%` : undefined} /></td>
            <td className="small">{e.mode || "–"} {e.encoder ? `(${e.encoder})` : ""}</td>
            <td className="mono small wrap-any">{e.error ? <span className="text-err">{e.error}</span> : e.output_path?.split(/[\\/]/).pop()}</td>
            <td className="nowrap">{e.status === "done" && e.kind === "final" && <a className="btn btn-sm" href={api.downloadUrl(e.id)}>Unduh</a>}
              {e.status === "done" && e.kind !== "preview" && <button className="btn btn-sm btn-ghost" onClick={() => api.openFolder(e.output_path)}>Folder</button>}</td></tr>
        ))}</tbody></table>
    </Card>
  );
}

function FinalTab({ batch, items, tmplOf, finalId, setFinalId }) {
  const finals = useLoad((signal) => api.batchFinals(batch.id, { signal }), [batch.id]);
  const fin = useLoad(async (signal) => (finalId ? api.final(finalId, { signal }) : null), [finalId]);
  const [selSeg, setSelSeg] = useState(null);
  const [previewJob, setPreviewJob] = useState(null);
  const [previewPollError, setPreviewPollError] = useState(null);
  const playerRef = useRef(null);
  const previewRef = useRef(null);
  const [run] = useAction();
  const confirm = useConfirm();
  const final = fin.data;
  const running = final?.exports?.some((e) => ["queued", "running", "interrupted"].includes(e.status));
  usePolling(fin.reload, 5000, !!running);
  usePolling(async () => {
    if (!previewJob?.id || !["queued", "running", "interrupted"].includes(previewJob.status)) return;
    try {
      const next = await api.exportJob(previewJob.id);
      setPreviewJob(next);
      setPreviewPollError(null);
    } catch (error) {
      setPreviewPollError(error?.message || "Status preview belum diperbarui; data terakhir tetap ditampilkan.");
    }
  }, 3000, !!previewJob?.id && ["queued", "running", "interrupted"].includes(previewJob.status));
  const template = tmplOf(final?.template_code);
  const points = template?.points || [];
  const seg = useMemo(() => final?.segments.find((s) => s.id === selSeg) || null, [final, selSeg]);
  const reloadAll = () => { fin.reload(); finals.reload(); };

  const createFor = async (x) => {
    const f = await run(() => api.createFinal({ project_id: batch.project_id, batch_id: batch.id, source_video_id: x.video_id,
      target_duration: batch.final_duration, trip_mode: batch.trip_mode }), `Video hasil untuk ${x.filename} disusun`);
    if (f) { finals.reload(); setFinalId(f.id); }
  };
  const buildAll = async () => {
    const r = await run(() => api.buildFinals(batch.id), "Video hasil disusun untuk setiap video sumber");
    if (r) { finals.reload(); if (!finalId && r.length) setFinalId(r[0].id); }
  };
  const byVideo = {};
  (finals.data || []).forEach((f) => { if (f.source_video_id && !byVideo[f.source_video_id]) byVideo[f.source_video_id] = f; });
  const legacy = (finals.data || []).filter((f) => !f.source_video_id);
  const move = (d) => {
    const ids = final.segments.map((s) => s.id);
    const i = ids.indexOf(seg.id), j = i + d;
    [ids[i], ids[j]] = [ids[j], ids[i]];
    run(() => api.reorderSegments(final.id, ids), "Urutan diubah").then(fin.reload);
  };
  const ds = final?.duration_status;
  const durationScoring = final?.selection_report?.duration_scoring;
  const hourlyCoverage = durationScoring?.daily_coverage || durationScoring?.daily_comparison?.hourly_coverage;
  const slotTone = {
    scored: "ok", missing_source: "err", analysis_pending: "warn",
    analysis_not_started: "warn", analysis_failed: "err",
    analysed_no_qualified_candidates: "muted", multiple_sources: "err", future: "muted",
  };
  const slotLabel = {
    scored: "Skor", missing_source: "Kosong", analysis_pending: "Pending",
    analysis_not_started: "Belum mulai", analysis_failed: "Gagal",
    analysed_no_qualified_candidates: "Tidak lolos", multiple_sources: "Multi-sumber", future: "Mendatang",
  };
  return (
    <div className="final-layout">
      <Card title={`Video hasil per video sumber (${Object.keys(byVideo).length}/${items.length})`}
        actions={<button className="btn btn-sm btn-primary" disabled={!items.length} onClick={buildAll}>Susun semua (1 hasil per video)</button>}>
        <p className="small muted" style={{ marginTop: 0 }}>Setiap video sumber menghasilkan satu video hasil berdurasi {batch.final_duration} detik
          (24 video masuk → 24 video hasil). Video tidak digabung satu sama lain.</p>
        <div className="chips">
          {items.map((x, i) => {
            const f = byVideo[x.video_id];
            return f ? (
              <button key={x.video_id} className={`chip ${finalId === f.id ? "chip-on" : ""}`} onClick={() => setFinalId(f.id)} title={x.filename}>
                {i + 1}. {f.location_name || x.location_name || x.filename} · {f.total_duration}/{f.target_duration}s <StatusBadge status={f.status} label={f.status} /></button>
            ) : <button key={x.video_id} className="chip" disabled={!x.duration} onClick={() => createFor(x)} title={x.filename}>+ {i + 1}. Susun hasil · {x.location_name || x.filename}</button>;
          })}
          {legacy.map((f) => (
            <button key={f.id} className={`chip ${finalId === f.id ? "chip-on" : ""}`} onClick={() => setFinalId(f.id)}>Gabungan (versi lama) · {f.location_name} · {f.total_duration}/{f.target_duration}s</button>
          ))}
        </div>
      </Card>
      {!finalId ? <Card><Empty>Pilih atau susun video hasil.</Empty></Card> : fin.loading && !final ? <Loading /> : final && (
        <>
          <Card title={`Timeline — ${final.location_name || "Lokasi"} (${final.target_duration} detik${final.cross_location ? ", lintas lokasi" : ""})${final.source_video ? ` · ${final.source_video.filename}` : ""}`}
            actions={<>
              <DurationSlider value={final.target_duration} onChange={(v) => run(() => api.updateFinal(final.id, { target_duration: v }).then(() => api.selectSegments(final.id)), `Target ${v} dtk, disusun ulang`).then(fin.reload)} />
              <button className="btn btn-sm" onClick={async () => { if (await confirm({ title: "Susun ulang otomatis?", message: "Timeline akan diganti dengan seleksi AI terbaru (koreksi kandidat tetap dipakai). Perubahan timeline manual akan hilang." })) run(() => api.selectSegments(final.id), "Disusun ulang").then(fin.reload); }}>Susun ulang (AI)</button>
            </>}>
            <div className={`duration-bar state-${ds.state}`}>
              <div><span className="big mono">{ds.total.toFixed(1)}</span> / {ds.target} dtk</div>
              <div>{ds.message}{ds.state === "under" && ` Sisa ${ds.remaining.toFixed(1)} dtk.`}</div>
              <div className="small">{final.metadata.jumlah_segmen} segmen · {final.metadata.jumlah_video_sumber} video sumber</div>
            </div>
            {final.selection_report?.duration_scoring && (
              <div className="duration-score-review">
                <div className="row wrap" style={{ justifyContent: "space-between", alignItems: "center" }}>
                  <strong>Perbandingan durasi berbasis skor tersimpan</strong>
                  <div className="row wrap" style={{ gap: 6 }}>
                    <Tag tone={durationScoring.eligible_for_automatic_duration ? "ok" : "warn"}>
                      {durationScoring.eligible_for_automatic_duration ? "Auto pilih" : "Review manual"}
                    </Tag>
                    <Tag tone="info">Rekomendasi {durationScoring.recommended_duration_seconds} detik</Tag>
                  </div>
                </div>
                <p className="small muted">{durationScoring.reason} Opsi 15–60 detik dinilai dari kandidat dan quality gate yang sudah tersimpan; tidak ada analisis visual ulang dan hanya satu hasil final yang dirender.</p>
                {hourlyCoverage && (
                  <div className="daily-score-review">
                    <div className="row wrap" style={{ justifyContent: "space-between", alignItems: "center" }}>
                      <strong>Kelengkapan 24 jam · {hourlyCoverage.timezone || "zona lokal"}</strong>
                      <Tag tone={hourlyCoverage.confidence === "high" ? "ok" : hourlyCoverage.confidence === "medium" ? "info" : "warn"}>
                        Confidence {hourlyCoverage.confidence || "insufficient"}
                      </Tag>
                    </div>
                    <p className="small muted">
                      {hourlyCoverage.scored_hours || 0}/{hourlyCoverage.expected_completed_hours || 0} jam selesai memiliki skor tersimpan ·
                      {` ${hourlyCoverage.missing_hours?.length || 0} kosong · ${hourlyCoverage.pending_hours?.length || 0} pending · ${hourlyCoverage.unscored_hours?.length || 0} belum lolos/konflik`}
                      {hourlyCoverage.multiple_source_hours?.length ? ` · ${hourlyCoverage.multiple_source_hours.length} jam multi-sumber` : ""}.
                      Jam kosong tidak dianggap skor nol.
                    </p>
                    <div style={{ display: "grid", gridTemplateColumns: "repeat(12, minmax(0, 1fr))", gap: 5, margin: "8px 0 12px" }}>
                      {(hourlyCoverage.slots || []).map((slot) => (
                        <span key={slot.hour} title={`${String(slot.hour).padStart(2, "0")}:00 · ${slotLabel[slot.state] || slot.state}`}
                          style={{ display: "flex", justifyContent: "center" }}>
                          <Tag tone={slotTone[slot.state] || "muted"}>{String(slot.hour).padStart(2, "0")}</Tag>
                        </span>
                      ))}
                    </div>
                    <p className="small muted">Legenda: skor tersimpan · kosong · pending · gagal · tidak lolos · multi-sumber · jam mendatang.</p>
                  </div>
                )}
                <table className="table table-compact"><thead><tr><th>Durasi</th><th>Skor total</th><th>Skor kandidat</th><th>Cakupan</th><th>Titik terwakili</th><th>Status</th></tr></thead>
                  <tbody>{(final.selection_report.duration_scoring.options || []).map((option) => (
                    <tr key={option.duration_seconds} className={option.duration_seconds === final.selection_report.duration_scoring.recommended_duration_seconds ? "row-sel" : ""}>
                      <td className="mono">{option.duration_seconds}s</td><td className="mono">{(option.score * 100).toFixed(1)}%</td>
                      <td className="mono">{(option.mean_candidate_score * 100).toFixed(1)}%</td>
                      <td className="mono">{(option.coverage_ratio * 100).toFixed(0)}%</td>
                      <td className="mono">{(option.template_point_coverage * 100).toFixed(0)}%</td>
                      <td>{option.qualified ? "Layak" : "Tidak ada kandidat"}</td>
                    </tr>))}</tbody></table>
                {final.selection_report.duration_scoring.daily_comparison && (
                  <div className="daily-score-review">
                    <strong>Perbandingan kualitas antarjam pada tanggal yang sama</strong>
                    <p className="small muted">
                      {final.selection_report.duration_scoring.daily_comparison.reason} Jam pembanding:
                      {` ${final.selection_report.duration_scoring.daily_comparison.observed_other_hours || 0}`}. Skor ini dibaca dari evidence kandidat tersimpan, bukan analisis visual ulang.
                    </p>
                    {(final.selection_report.duration_scoring.daily_comparison.hours || []).length > 0 ? (
                      <table className="table table-compact"><thead><tr><th>Jam</th><th>Skor referensi</th><th>Kandidat lolos</th></tr></thead>
                        <tbody>{final.selection_report.duration_scoring.daily_comparison.hours.map((hour) => (
                          <tr key={hour.hour}><td className="mono">{String(hour.hour).padStart(2, "0")}:00</td>
                            <td className="mono">{(hour.reference_score * 100).toFixed(1)}%</td>
                            <td className="mono">{hour.qualified_candidate_count}</td></tr>
                        ))}</tbody>
                      </table>
                    ) : <p className="small muted">Belum tersedia video lain pada tanggal dan simpul ini. Rekomendasi saat ini memakai skor jam aktif.</p>}
                  </div>
                )}
              </div>
            )}
            <Timeline segments={final.segments} target={final.target_duration} selectedId={selSeg}
              onSelect={(s) => { setSelSeg(s.id); }} onReorder={(ids) => run(() => api.reorderSegments(final.id, ids), "Urutan diubah").then(fin.reload)} />
            {final.warnings?.length > 0 && <Notice tone="warn">{final.warnings.map((w, i) => <div key={i}>• {w}</div>)}</Notice>}
            {ds.state === "under" && final.recommendations?.length > 0 && (
              <div className="recs"><strong className="small">Rekomendasi kandidat tambahan:</strong>
                {final.recommendations.map((r) => (
                  <button key={r.id} className="chip" onClick={() => run(() => api.addSegment(final.id, { candidate_id: r.id, end: Math.min(r.end, r.start + Math.max(1.5, ds.remaining)) }), "Ditambahkan").then(fin.reload)}>
                    + T{r.point_code} {dirLabel(r.direction)} · video #{r.video_id} · {fmtSec(r.start)}–{fmtSec(r.end)}</button>))}
              </div>)}
            {ds.state === "under" && <Notice tone="info">Video hasil lebih pendek dari target karena footage dikurangi — tetap dapat diproses dan diekspor.</Notice>}
            {ds.state === "over" && (
              <label className="check"><input type="checkbox" checked={!!final.approved_duration_mismatch}
                onChange={(e) => run(() => api.updateFinal(final.id, { approved_duration_mismatch: e.target.checked })).then(fin.reload)} />
                Saya menyetujui ekspor dengan durasi aktual {ds.total.toFixed(1)} dtk (target {ds.target} dtk).</label>)}
          </Card>
          <div className="grid-2">
            <div>
              <Card title="Preview">
                <VideoPlayer ref={playerRef} src={seg ? api.streamUrl(seg.video_id) : null} duration={seg?.video_duration}
                  markers={seg ? [{ start: seg.start, end: seg.end, className: `mk-${seg.direction}` }] : []} />
                {!seg && <p className="small muted">Klik blok timeline untuk memilih segmen dan memutar video sumbernya.</p>}
              </Card>
              <Card title="Preview video hasil (resolusi rendah)" actions={
                <button className="btn btn-sm" disabled={!final.segments.length || (previewJob && !["done", "failed"].includes(previewJob.status))}
                  onClick={async () => { const j = await run(() => api.previewFinal(final.id)); if (j) { setPreviewJob(j); setPreviewPollError(null); } }}>
                  {previewJob?.status === "failed" ? "Render ulang preview" : "Render preview"}
                </button>}>
                {previewJob && ["queued", "running", "interrupted"].includes(previewJob.status) && (
                  <>
                    <ProgressBar value={previewJob.progress} label={previewJob.status === "queued"
                      ? "Preview berada dalam antrean"
                      : `Merender preview · ${Math.round((previewJob.progress || 0) * 100)}%`} />
                    {(previewJob.wait_reason || previewJob.error) && <Notice tone="info">{previewJob.wait_reason || previewJob.error}</Notice>}
                    {previewJob.stage && <p className="small muted">Tahap: {previewJob.stage}</p>}
                  </>
                )}
                {previewPollError && <Notice tone="warn">Status preview belum dapat diperbarui: {previewPollError}</Notice>}
                {previewJob?.status === "failed" && <Notice tone="err">{previewJob.error || "Render preview gagal. Periksa log FFmpeg dan sumber video."}</Notice>}
                {previewJob?.status === "done" && <VideoPlayer ref={previewRef} src={api.exportStreamUrl(previewJob.id)} duration={previewJob.duration} />}
              </Card>
            </div>
            <div>
              {seg ? <SegmentEditor key={seg.id} seg={seg} final={final} playerRef={playerRef} run={run} onChanged={fin.reload} points={points}
                confirm={confirm} index={final.segments.indexOf(seg)} count={final.segments.length} onMove={move} />
                : <Card title="Segmen"><Empty>Pilih segmen pada timeline untuk mengedit timestamp, alokasi durasi, urutan, atau mengganti footage.</Empty></Card>}
              <Card title="Daftar segmen">
                <table className="table table-compact"><thead><tr><th>#</th><th>Titik</th><th>Arah</th><th>Video</th><th>Awal</th><th>Akhir</th><th>Alokasi</th><th>Asal</th></tr></thead>
                  <tbody>{final.segments.map((s, i) => (
                    <tr key={s.id} className={`clickable ${selSeg === s.id ? "row-sel" : ""}`} tabIndex={0}
                      aria-label={`Pilih segmen ${i + 1}, titik ${s.point_code || "tanpa kode"}`} aria-selected={selSeg === s.id}
                      onClick={() => setSelSeg(s.id)}
                      onKeyDown={(event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); setSelSeg(s.id); } }}>
                      <td>{i + 1}</td><td>{s.point_code || "Isi"}{s.role === "support" ? " (pendukung)" : ""}</td><td>{dirLabel(s.direction)}</td>
                      <td className="small wrap-any">{s.video_filename}</td><td className="mono">{fmtSec(s.start)}</td><td className="mono">{fmtSec(s.end)}</td>
                      <td className="mono">{s.duration.toFixed(1)}s</td><td>{s.edited ? <Tag tone="warn">operator</Tag> : <Tag tone="info">AI</Tag>}</td></tr>))}</tbody></table>
              </Card>
            </div>
          </div>
          <MetadataForm key={final.id} final={final} run={run} onChanged={reloadAll} />
          <Card title="Ekspor">
            <ExportInfo final={final} />
            <div className="row wrap">
              <button className="btn btn-primary" disabled={!final.segments.length} onClick={() => run(() => api.exportFinal(final.id, "final"), "Ekspor video hasil dimulai").then(fin.reload)}>Ekspor video hasil</button>
              <button className="btn" disabled={!final.segments.length} onClick={() => run(() => api.exportFinal(final.id, "individual"), "Ekspor potongan individual dimulai").then(fin.reload)}>Ekspor potongan individual</button>
              <span className="small muted">Output: <span className="mono">{final.output_filename || "–"}</span> · Nama duplikat otomatis diberi akhiran _01, _02, …</span>
            </div>
          </Card>
          <ExportsPanel final={final} />
        </>
      )}
    </div>
  );
}

function AutomaticEditorialPanel({ videoId }) {
  const [state, setState] = useState(null);
  const [error, setError] = useState("");
  const [trimmerExport, setTrimmerExport] = useState(null);
  const [exportBusy, setExportBusy] = useState(false);
  const [exportError, setExportError] = useState("");
  const [selectionRetryBusy, setSelectionRetryBusy] = useState(false);
  const [selectionRetryMessage, setSelectionRetryMessage] = useState("");
  useEffect(() => {
    if (!videoId) return undefined;
    let live = true;
    let inFlight = false;
    const load = async () => {
      // Focus, visibility and interval events can coincide; keep one status
      // request chain in flight so the UI never amplifies backend contention.
      if (!live || inFlight) return;
      inFlight = true;
      try {
        const [autoResult, exportResult] = await Promise.allSettled([
          fetch(`/api/editorial/videos/${videoId}/auto-status`).then(async (response) => {
            const body = await response.json();
            if (!response.ok) throw new Error(body?.detail || `HTTP ${response.status}`);
            return body;
          }),
          fetch(`/api/editorial/videos/${videoId}/trimmer-export-status`).then(async (response) => {
            const body = await response.json();
            if (!response.ok) throw new Error(body?.detail || `HTTP ${response.status}`);
            return body;
          }),
        ]);
        if (!live) return;
        if (autoResult.status === "fulfilled") {
          setState(autoResult.value);
          setError("");
        } else {
          setError(autoResult.reason?.message || String(autoResult.reason));
        }
        if (exportResult.status === "fulfilled") setTrimmerExport(exportResult.value);
      } finally {
        inFlight = false;
      }
    };
    load();
    const onRestore = () => { if (!document.hidden) void load(); };
    const autoStatus = String(state?.auto_render_status || "");
    const exportStatus = String(trimmerExport?.status || "");
    const isBusy = ["queued", "rendering", "retrying", "waiting_for_trimmer_analysis"].includes(autoStatus)
      || ["queued", "running", "waiting_for_resource", "waiting_for_analysis"].includes(exportStatus);
    const timer = window.setInterval(() => { void load(); }, isBusy ? 5000 : 60000);
    document.addEventListener('visibilitychange', onRestore);
    window.addEventListener('focus', onRestore);
    window.addEventListener('pageshow', onRestore);
    window.addEventListener('online', onRestore);
    return () => {
      live = false; window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onRestore);
      window.removeEventListener('focus', onRestore);
      window.removeEventListener('pageshow', onRestore);
      window.removeEventListener('online', onRestore);
    };
  }, [videoId, state?.auto_render_status, trimmerExport?.status]);
  if (!videoId) return null;
  const renderState = state?.auto_render_status || "waiting_for_trimmer_analysis";
  const labels = {
    waiting_for_trimmer_analysis: "Menunggu analisis Trimmer selesai",
    editorial_pending: "Evidence siap · AI Director menyiapkan timeline otomatis",
    editorial_retrying: "Memulihkan penyusunan timeline otomatis",
    editorial_retry_exhausted: "Penyusunan timeline gagal setelah retry otomatis",
    queued: "Timeline otomatis masuk antrean render",
    rendering: "Merender otomatis",
    retrying: "Memulihkan render dan mencoba ulang",
    completed: "Render otomatis selesai",
    failed: "Render otomatis gagal · tercatat untuk pemulihan",
    quality_gate_blocked: "Auto-edit perlu pemeriksaan kualitas",
    needs_review: "Render perlu pemeriksaan operator",
    no_candidates: "Tidak ada pilihan otomatis · review operator tersedia",
  };
  const noAutomaticSelection = renderState === "no_candidates" && Number(state?.candidate_count || 0) > 0;
  const finished = renderState === "completed";
  const tone = finished ? "ok" : renderState === "failed" || renderState === "quality_gate_blocked" || error ? "warn" : "info";
  const exportStatus = trimmerExport?.status;
  const exportPending = ["queued", "running"].includes(exportStatus);
  const requestDirectExport = async () => {
    setExportBusy(true); setExportError("");
    try {
      const response = await fetch(`/api/editorial/videos/${videoId}/trimmer-export`, { method: "POST" });
      const body = await response.json();
      if (!response.ok) throw new Error(body?.detail || body?.message || `HTTP ${response.status}`);
      setTrimmerExport(body);
    } catch (e) { setExportError(e.message || String(e)); }
    finally { setExportBusy(false); }
  };
  const retryEditorialSelection = async () => {
    setSelectionRetryBusy(true); setSelectionRetryMessage("");
    try {
      const response = await fetch(`/api/editorial/videos/${videoId}/retry-selection`, { method: "POST" });
      const body = await response.json();
      if (!response.ok) throw new Error(body?.detail || body?.message || `HTTP ${response.status}`);
      const refreshed = await fetch(`/api/editorial/videos/${videoId}/auto-status`);
      const latest = await refreshed.json();
      if (!refreshed.ok) throw new Error(latest?.detail || `HTTP ${refreshed.status}`);
      setState(latest);
      setSelectionRetryMessage(body?.clips?.length
        ? `Seleksi ulang menghasilkan ${body.clips.length} shot. Render/QA berjalan terpisah.`
        : "Seleksi ulang selesai; kandidat yang belum lolos tetap berada di Review Trimmer.");
    } catch (e) {
      setSelectionRetryMessage(e.message || String(e));
    } finally { setSelectionRetryBusy(false); }
  };
  return <Card title="AI Editorial otomatis · terintegrasi dengan Trimmer" actions={<Tag tone={tone}>{labels[renderState] || renderState}</Tag>}>
    <div className="stats">
      <div className="stat"><div className="stat-value">{state?.candidate_count ?? "—"}</div><div className="stat-label">Kandidat dianalisis</div></div>
      <div className="stat"><div className="stat-value">{state?.selected_candidate_count ?? "—"}</div><div className="stat-label">Shot dipilih AI</div></div>
      <div className="stat"><div className="stat-value">{Math.round(Number(state?.auto_render_progress || 0) * 100)}%</div><div className="stat-label">Render editorial</div></div>
      <div className="stat"><div className="stat-value">{state?.output_duration_recommended == null ? "—" : `${Number(state.output_duration_recommended).toFixed(1)}s`}</div><div className="stat-label">Durasi hasil editorial</div><div className="stat-hint">Default 15 detik; adaptif 15–60 detik</div></div>
    </div>
    <div className="small muted" style={{ marginTop: 8 }}>
      AI Director tetap berjalan otomatis untuk seleksi editorial, pembuatan timeline, render, dan QA. Ekspor langsung Trimmer tersedia secara terpisah sehingga kegagalan atau antrean AI Editorial tidak menahan hasil Trimmer.
    </div>
    {noAutomaticSelection && <Notice tone="warn" title="Kandidat ada, tetapi AI belum memilih shot otomatis">
      AI Director menganalisis {state.candidate_count} kandidat dan memilih 0 shot secara otomatis. Ini bukan berarti semua kandidat tidak valid atau terhapus. Periksa keputusan quality gate, setujui kandidat yang audit teknisnya lulus, atau tolak/pulihkan kandidat melalui tabel review di bawah. Kandidat dengan audit teknis gagal atau area yang terbukti salah tetap tidak dapat dipaksakan ke hasil otomatis.
    </Notice>}
    {(renderState === "no_candidates" || renderState === "quality_gate_blocked") && <div className="row wrap" style={{ marginTop: 8 }}>
      <button className="btn btn-sm btn-primary" disabled={selectionRetryBusy} onClick={retryEditorialSelection}>
        {selectionRetryBusy ? "Menilai ulang kandidat…" : "Jalankan ulang seleksi AI dari kandidat yang disetujui"}
      </button>
      <span className="small muted">Buat plan editorial baru dari keputusan operator yang tersimpan. Jika kandidat baru dipulihkan, seleksi ulang dapat memuatnya. Plan lama tidak ditimpa; quality gate, timestamp, non-overlap, dan QA tetap aktif.</span>
    </div>}
    {selectionRetryMessage && <Notice tone={selectionRetryMessage.toLowerCase().includes("gagal") || selectionRetryMessage.toLowerCase().includes("belum") ? "warn" : "info"}>{selectionRetryMessage}</Notice>}
    {state?.auto_render_message && <div className="small" style={{ marginTop: 6 }}>{state.auto_render_message}</div>}
    {state?.output_filename && <div className="row" style={{ marginTop: 10 }}>
      <span className="small">Output editorial: <b>{state.output_filename}</b> · QA: {state.qa_status || "menunggu"}</span>
      {finished && state.plan_id && <a className="btn btn-primary btn-sm" href={`/api/editorial/plans/${state.plan_id}/download`}>Unduh hasil editorial</a>}
    </div>}
    {state?.compiler_project_id && (finished || renderState === "failed" || renderState === "needs_review") && <div className="row" style={{ marginTop: 10 }}><a className="btn btn-sm" href={`/compiler/#/p/${state.compiler_project_id}`}>Review / ubah manual di Video Compiler</a></div>}
    <div className="divider" style={{ margin: "14px 0", borderTop: "1px solid var(--border, #333)" }} />
    <div className="row wrap" style={{ alignItems: "center", justifyContent: "space-between", gap: 10 }}>
      <div>
        <b>Ekspor langsung hasil Trimmer</b>
        <div className="small muted">Menggunakan kandidat dan timeline Trimmer yang tersimpan. Tidak menunggu AI Director. Tetap menjalankan validasi timestamp, FFmpeg, dan QA teknis.</div>
      </div>
      <button className="btn btn-primary" disabled={exportBusy || exportPending || (exportStatus === "done" && !!trimmerExport?.download_url) || (state?.auto_render_status === "waiting_for_trimmer_analysis" && !state?.candidate_count)}
        onClick={requestDirectExport}>
        {exportBusy ? "Menyiapkan ekspor…" : exportPending ? "Ekspor sedang berjalan…" : exportStatus === "done" ? "Ekspor selesai" : "Ekspor hasil Trimmer sekarang"}
      </button>
    </div>
    {trimmerExport && <div className="small" style={{ marginTop: 8 }}>
      <div><b>Status ekspor:</b> {({not_requested:"Belum diminta",ready:"Siap",queued:"Dalam antrean ekspor",running:"Sedang merender",done:"Selesai",failed:"Gagal",missing_output:"File output tidak ditemukan",no_candidates:"Tidak ada kandidat",no_valid_segments:"Tidak ada segmen valid",waiting_for_analysis:"Menunggu analisis Trimmer"})[exportStatus] || exportStatus}</div>
      {exportPending && <ProgressBar small value={Number(trimmerExport.progress || 0)} />}
      {trimmerExport.message && <div>{trimmerExport.message}</div>}
      {trimmerExport.direct_review_fallback && <div className="small" style={{ color: "var(--warning, #b7791f)" }}>Fallback ekspor langsung memuat kandidat dengan peringatan kualitas: {trimmerExport.quality_warning_count || 0}. Periksa JSON sidecar sebelum distribusi resmi.</div>}
      {trimmerExport.output_filename && <div>File: <b>{trimmerExport.output_filename}</b></div>}
      {trimmerExport.output_directory && <div className="muted">Folder: <span className="mono">{trimmerExport.output_directory}</span></div>}
      {exportStatus === "done" && trimmerExport.download_url && <div style={{ marginTop: 8 }}><a className="btn btn-primary btn-sm" href={trimmerExport.download_url}>Unduh hasil Trimmer MP4</a></div>}
    </div>}
    {exportError && <Notice tone="warn">{exportError}</Notice>}
    {state?.warnings?.length > 0 && <div className="small muted" style={{ marginTop: 8 }}>{state.warnings.slice(0, 3).map((w, i) => <div key={i}>• {w}</div>)}</div>}
    {(error || state?.auto_render_error) && <Notice tone="warn">{error || state.auto_render_error}</Notice>}
  </Card>;
}

// ====================================================================== halaman
export default function Review({ batchId, query }) {
  const b = useLoad(async (signal) => (batchId ? api.batch(batchId, { signal }) : null), [batchId]);
  const it = useLoad(async (signal) => (batchId ? api.items(batchId, { signal }) : []), [batchId]);
  const tmpls = useLoad((signal) => api.templates({ signal }), []);
  // template per video (jenis lokasi video sendiri), cadangan: template batch
  const tmplOf = (code) => (tmpls.data || []).find((t) => t.code === code)
    || (tmpls.data || []).find((t) => t.code === b.data?.template_code) || null;
  const tab = query.tab || (query.final ? "final" : "candidates");
  const setQ = (patch) => {
    const q = { ...query, ...patch };
    Object.keys(q).forEach((k) => (q[k] == null || q[k] === "") && delete q[k]);
    navigate(`/review/${batchId}?${new URLSearchParams(q).toString()}`);
  };
  const hasPendingItems = (it.data || []).some((item) => ["waiting", "analyzing", "analyzed", "processing"].includes(item.status));
  const batchActive = ["queued", "running"].includes(b.data?.status);
  usePolling(it.reload, hasPendingItems || batchActive ? 5000 : 60000, !!batchId);
  const videoId = query.video ? Number(query.video) : null;
  const finalId = query.final ? Number(query.final) : null;
  useEffect(() => {
    if (batchId && !videoId && it.data && tab === "candidates") {
      const first = it.data.find((x) => ["review", "done"].includes(x.status));
      if (first) setQ({ video: first.video_id });
    }
  }, [batchId, it.data, tab]); // eslint-disable-line react-hooks/exhaustive-deps
  if (!batchId) return <BatchPicker />;
  if (b.loading && !b.data) return <div className="page"><Loading /></div>;
  if (b.error) return <div className="page"><ErrorBox error={b.error} onRetry={b.reload} /></div>;
  const batch = b.data;
  return (
    <div className="page page-wide dvc-review-workspace">
      <header className="page-head">
        <div>
          <a href={`#/batches/${batch.id}`} className="small">← {batch.name}</a>
          <h1>Review dan Editing</h1>
          <p className="muted">{batch.project_name} · {batch.template_name} · tiap video hasil {batch.final_duration} detik (1 hasil per video sumber)</p>
        </div>
        <div className="row">
          <VerifyAllBatchButton batch={batch} items={it.data || []} onDone={() => { it.reload(); b.reload(); window.dispatchEvent(new Event("dvp:reload")); }} />
          <Segmented value={tab} onChange={(v) => setQ({ tab: v })}
            options={[{ value: "candidates", label: "Kandidat per video" }, { value: "final", label: "Video hasil & timeline" }]} />
        </div>
      </header>
      {tab === "candidates"
        ? <><AutomaticEditorialPanel videoId={videoId} /><CandidatesTab batch={batch} items={it.data || []} template={tmplOf((it.data || []).find((x) => x.video_id === Number(videoId))?.template_code)} videoId={videoId} setVideoId={(id) => setQ({ video: id })} finalId={finalId} onOpenFinal={(id) => setQ({ tab: "final", final: id || null })} /></>
        : <FinalTab batch={batch} items={it.data || []} tmplOf={tmplOf} finalId={finalId} setFinalId={(id) => setQ({ final: id, tab: "final" })} />}
    </div>
  );
}
