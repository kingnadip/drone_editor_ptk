import { forwardRef, useEffect, useImperativeHandle, useMemo, useRef, useState } from "react";
import { fmtSec } from "../services/api.js";

const detectionBox = (item) => {
  const raw = Array.isArray(item?.box) ? item.box.map(Number) : [];
  if (raw.length !== 4 || raw.some((value) => !Number.isFinite(value))) return null;
  const box = raw.map((value) => Math.max(0, Math.min(1, value)));
  return box[2] > box[0] && box[3] > box[1] ? box : null;
};

const boxIoU = (a, b) => {
  const x1 = Math.max(a[0], b[0]), y1 = Math.max(a[1], b[1]);
  const x2 = Math.min(a[2], b[2]), y2 = Math.min(a[3], b[3]);
  const intersection = Math.max(0, x2 - x1) * Math.max(0, y2 - y1);
  const areaA = (a[2] - a[0]) * (a[3] - a[1]);
  const areaB = (b[2] - b[0]) * (b[3] - b[1]);
  return intersection / Math.max(1e-9, areaA + areaB - intersection);
};

function detectionAtTime(snapshots, time) {
  if (!Array.isArray(snapshots) || !snapshots.length) return null;
  // The caller memoizes sorted snapshots; binary lookup avoids sorting the
  // entire analysis history at every displayed video frame.
  const rows = snapshots;
  let lo=0, hi=rows.length;
  while(lo<hi){const mid=(lo+hi)>>>1;if(Number(rows[mid].time)<time)lo=mid+1;else hi=mid;}
  let right=rows[lo]||null, left=rows[lo-1]||null;
  const nearest = !left ? right : !right ? left : Math.abs(Number(left.time)-time)<=Math.abs(Number(right.time)-time) ? left : right;
  if (nearest && Math.abs(Number(nearest.time) - time) <= 0.30)
    return nearest.detections?.length ? nearest : null;
  if (left && right && Math.abs(Number(right.time) - Number(left.time)) < 0.025) {
    const exact = (right.detections?.length ? right : left);
    return exact.detections?.length ? exact : null;
  }
  if (!left || !right) {
    const edge = left || right;
    return edge && Math.abs(time - Number(edge.time)) <= 0.38 && edge.detections?.length ? edge : null;
  }
  // Focused pass has no session tracker; never associate it with pass 1.
  if (Number(left.pass || 1) !== 1 || Number(right.pass || 1) !== 1) return null;
  const gap = Number(right.time) - Number(left.time);
  if (!(gap > 0) || gap > 2.8) {
    const nearest = Math.abs(time - Number(left.time)) <= Math.abs(Number(right.time) - time) ? left : right;
    return Math.abs(time - Number(nearest.time)) <= 0.30 && nearest.detections?.length ? nearest : null;
  }
  const leftItems = Array.isArray(left.detections) ? left.detections : [];
  const rightItems = Array.isArray(right.detections) ? right.detections : [];
  const ratio = Math.max(0, Math.min(1, (time - Number(left.time)) / gap));
  if (!leftItems.length && !rightItems.length) return null;
  if (!leftItems.length) return (Number(right.time) - time) <= gap * 0.32 ? right : null;
  if (!rightItems.length) return (time - Number(left.time)) <= gap * 0.32 ? left : null;

  const used = new Set();
  const interpolated = [];
  for (const a of leftItems) {
    const boxA = detectionBox(a);
    if (!boxA) continue;
    const labelA = String(a.label || a.class_id || '').toLowerCase();
    const centerA = [(boxA[0] + boxA[2]) / 2, (boxA[1] + boxA[3]) / 2];
    let bestIndex = -1, bestScore = -Infinity;
    rightItems.forEach((b, index) => {
      if (used.has(index) || String(b.label || b.class_id || '').toLowerCase() !== labelA) return;
      if (a.track_id == null || b.track_id == null || a.track_id !== b.track_id) return;
      const boxB = detectionBox(b);
      if (!boxB) return;
      const centerB = [(boxB[0] + boxB[2]) / 2, (boxB[1] + boxB[3]) / 2];
      const distance = Math.hypot(centerA[0] - centerB[0], centerA[1] - centerB[1]);
      const overlap = boxIoU(boxA, boxB);
      if (distance > 0.22 || (overlap < 0.015 && distance > 0.09)) return;
      const score = overlap * 2 - distance;
      if (score > bestScore) { bestScore = score; bestIndex = index; }
    });
    if (bestIndex < 0) continue;
    used.add(bestIndex);
    const b = rightItems[bestIndex], boxB = detectionBox(b);
    interpolated.push({ ...a, box: boxA.map((value, index) => value + (boxB[index] - value) * ratio),
      confidence: Number(a.confidence || 0) + (Number(b.confidence || 0) - Number(a.confidence || 0)) * ratio });
  }
  if (!interpolated.length) {
    const nearest = ratio <= 0.5 ? left : right;
    return Math.abs(time - Number(nearest.time)) <= 0.22 ? nearest : null;
  }
  return { ...left, time, detections: interpolated, interpolated: true };
}

/**
 * Pemutar video dengan kemampuan memutar rentang (segmen) tertentu.
 * ref: seek(t), playRange(a, b), currentTime()
 */
const VideoPlayer = forwardRef(function VideoPlayer({ src, onTime, markers = [], duration, detectionSnapshots = [], detectionStatus = null, showDetectionOverlay = true }, ref) {
  const v = useRef(null);
  const range = useRef(null);
  const [t, setT] = useState(0);
  const [err, setErr] = useState(null);
  const activeCandidate = useMemo(() => {
    if (!Array.isArray(markers) || !markers.length) return null;
    const active = markers.filter((marker) => t >= Number(marker.start || 0) && t <= Number(marker.end || 0));
    // If intervals overlap, surface the rejected interval first so its warning is never hidden.
    return active.sort((a, b) => Number(Boolean(b.rejected || b.operatorRejected)) - Number(Boolean(a.rejected || a.operatorRejected))
      || Number(Boolean(b.requiresReview)) - Number(Boolean(a.requiresReview)))[0] || null;
  }, [markers, t]);
  const qualityLabel = (flag) => ({
    AUTOFOCUS_BLUR: "Autofokus blur", OBSTRUCTION: "Terhalang objek", WRONG_MONITORING_AREA: "Area tidak sesuai",
    AREA_NOT_VERIFIED: "Area belum terverifikasi", FOCUS_OUTSIDE_MONITORED_AREA: "Fokus di luar area pantau",
    LOW_TARGET_VISIBILITY: "Target kurang terlihat",
    TARGET_TOO_SMALL_IN_FRAME: "Target terlalu kecil", FRAMING_NOT_FOCUSED: "Framing tidak fokus",
    FRAME_STUTTER: "Frame patah/berulang", TAKEOFF_OR_SETTLING: "Take-off / settling",
    CAMERA_RETREATING: "Kamera menjauh", SEMANTIC_OBSTRUCTION: "Hambatan terdeteksi",
    blur: "Autofokus blur", takeoff: "Take-off / settling", obstruction: "Terhalang objek",
    stutter: "Frame patah/berulang", camera_retreating: "Kamera menjauh",
    wrong_monitoring_scene: "Area tidak sesuai", target_visibility_low: "Target kurang terlihat",
    poor_composition: "Framing tidak fokus", target_too_far: "Target terlalu jauh",
    trained_shot_quality_rejected: "Skor kualitas rendah", NEAR_DUPLICATE_SCENE: "Adegan mirip kandidat lain",
  }[flag] || String(flag).replaceAll("_", " "));
  const activeQualityFlags = [...new Set((activeCandidate?.qualityFlags || []).map(qualityLabel).filter(Boolean))];
  const activeWarningText = activeCandidate?.operatorRejected
    ? ["Ditolak operator; bukti tetap tersimpan dan kandidat dapat dipulihkan dari filter Ditolak operator."]
    : activeQualityFlags.length
    ? activeQualityFlags
    : activeCandidate?.rejected
      ? ["Segmen tidak memenuhi quality gate; rincian penyebab tidak tersedia pada data kandidat."]
      : ["Kandidat belum diverifikasi operator."];
  const orderedSnapshots = useMemo(() => (Array.isArray(detectionSnapshots) ? detectionSnapshots : []).filter(row=>Number.isFinite(Number(row?.time))).slice().sort((a,b)=>Number(a.time)-Number(b.time)||Number(b.pass||1)-Number(a.pass||1)), [detectionSnapshots]);
  const activeDetection = useMemo(() => detectionAtTime(orderedSnapshots, t), [orderedSnapshots, t]);

  useImperativeHandle(ref, () => ({
    seek: (s) => { if (v.current) { range.current = null; v.current.currentTime = s; } },
    playRange: (a, b) => {
      if (!v.current) return;
      range.current = { a, b };
      v.current.currentTime = a;
      v.current.play().catch(() => {});
    },
    currentTime: () => (v.current ? v.current.currentTime : 0),
    pause: () => v.current && v.current.pause(),
  }));

  useEffect(() => { setErr(null); range.current = null; }, [src]);

  // Native timeupdate fires only a few times per second. Sync the overlay to
  // each presented video frame so the box does not visibly trail the footage.
  useEffect(() => {
    const video = v.current;
    if (!video) return undefined;
    let callbackId = null;
    let rafId = null;
    let lastTime = -1;
    if (typeof video.requestVideoFrameCallback === "function") {
      const tick = (_now, metadata) => {
        const mediaTime = Number(metadata?.mediaTime ?? video.currentTime) || 0;
        if (Math.abs(mediaTime - lastTime) >= 0.008) { setT(mediaTime); lastTime = mediaTime; }
        callbackId = video.requestVideoFrameCallback(tick);
      };
      callbackId = video.requestVideoFrameCallback(tick);
      return () => {
        if (callbackId != null && typeof video.cancelVideoFrameCallback === "function")
          video.cancelVideoFrameCallback(callbackId);
      };
    }
    const tick = () => {
      if (!video.paused && !video.ended) {
        const mediaTime = Number(video.currentTime) || 0;
        if (Math.abs(mediaTime - lastTime) >= 0.025) { setT(mediaTime); lastTime = mediaTime; }
      }
      rafId = window.requestAnimationFrame(tick);
    };
    rafId = window.requestAnimationFrame(tick);
    return () => { if (rafId != null) window.cancelAnimationFrame(rafId); };
  }, [src]);

  const onTimeUpdate = () => {
    const cur = v.current.currentTime;
    setT(cur);
    onTime && onTime(cur);
    if (range.current && cur >= range.current.b) {
      v.current.pause();
      range.current = null;
    }
  };

  const total = duration || (v.current && v.current.duration) || 0;
  const seekTo = (seconds) => {
    if (!v.current || !Number.isFinite(total) || total <= 0) return;
    const next = Math.max(0, Math.min(total, seconds));
    range.current = null;
    v.current.currentTime = next;
    setT(next);
    onTime && onTime(next);
  };
  const seekFromTrack = (event) => {
    const rect = event.currentTarget.getBoundingClientRect();
    if (!rect.width) return;
    seekTo(((event.clientX - rect.left) / rect.width) * total);
  };
  const onTrackKeyDown = (event) => {
    const step = event.shiftKey ? 1 : 5;
    if (event.key === "ArrowRight" || event.key === "ArrowUp") { event.preventDefault(); seekTo(t + step); }
    else if (event.key === "ArrowLeft" || event.key === "ArrowDown") { event.preventDefault(); seekTo(t - step); }
    else if (event.key === "PageUp") { event.preventDefault(); seekTo(t + 15); }
    else if (event.key === "PageDown") { event.preventDefault(); seekTo(t - 15); }
    else if (event.key === "Home") { event.preventDefault(); seekTo(0); }
    else if (event.key === "End") { event.preventDefault(); seekTo(total); }
  };
  return (
    <div className="player">
      {src ? (
        <div className="player-stage">
        {detectionStatus && <span className={`player-detector-status ${detectionStatus.available ? "is-ready" : "is-offline"}`} role="status">
          {detectionStatus.available
            ? `${detectionStatus.detector || "AI detector"} · ${detectionSnapshots.length} snapshot${detectionSnapshots.length === 1 ? "" : "s"}${detectionSnapshots.some((row) => row.detections?.length) ? " · bounding box tersedia" : " · belum ada objek terdeteksi pada sampel"}`
            : `${detectionStatus.detector || "AI detector"} · runtime belum siap; periksa status model lalu analisis ulang`}
        </span>}
          <video ref={v} src={src} controls preload="metadata" onTimeUpdate={onTimeUpdate}
            onLoadedMetadata={(event) => setT(event.currentTarget.currentTime || 0)}
            onSeeking={(event) => setT(event.currentTarget.currentTime || 0)}
            onSeeked={(event) => setT(event.currentTarget.currentTime || 0)}
            onError={() => setErr("Video tidak dapat diputar di browser (codec tidak didukung). "
              + "Aktifkan pembuatan proxy preview di Pengaturan lalu analisis ulang.")} />
          {showDetectionOverlay && activeDetection?.detections?.length > 0 && <svg className="player-detection-overlay" data-detection-count={activeDetection.detections.length}
            viewBox={`0 0 ${Math.max(1, Number(activeDetection.frame_width) || 1)} ${Math.max(1, Number(activeDetection.frame_height) || 1)}`}
            preserveAspectRatio="xMidYMid meet" aria-label="Bounding box hasil deteksi objek AI">
            {activeDetection.detections.map((item, index) => {
              const raw = Array.isArray(item.box) ? item.box.map(Number) : [];
              if (raw.length !== 4 || raw.some((value) => !Number.isFinite(value))) return null;
              const fw = Math.max(1, Number(activeDetection.frame_width) || 1);
              const fh = Math.max(1, Number(activeDetection.frame_height) || 1);
              const normalized = Math.max(...raw.map(Math.abs)) <= 1.001;
              const coords = normalized ? [raw[0] * fw, raw[1] * fh, raw[2] * fw, raw[3] * fh] : raw;
              const x1 = Math.max(0, Math.min(fw, coords[0]));
              const y1 = Math.max(0, Math.min(fh, coords[1]));
              const x2 = Math.max(0, Math.min(fw, coords[2]));
              const y2 = Math.max(0, Math.min(fh, coords[3]));
              if (x2 <= x1 || y2 <= y1) return null;
              const label = `${item.classification_candidate ? "? " : ""}${item.track_id != null ? `#${item.track_id} ` : ""}${item.label || "object"} ${Math.round((Number(item.confidence) || 0) * 100)}%`;
              const fontSize = Math.max(8, Math.min(Math.round(fw / 145), Math.round(Math.max(10, y2-y1)*0.52)));
              const bw=x2-x1, bh=y2-y1, corner=Math.max(1, Math.min(bw,bh)*0.30);
              const corners=`M ${x1+corner} ${y1} H ${x1} V ${y1+corner} M ${x2-corner} ${y1} H ${x2} V ${y1+corner} M ${x1} ${y2-corner} V ${y2} H ${x1+corner} M ${x2-corner} ${y2} H ${x2} V ${y2-corner}`;
              const labelWidth = Math.min(fw - x1, Math.max(fontSize * 4, label.length * fontSize * 0.56));
              const labelY = y1 >= fontSize * 1.8 ? y1 - fontSize * 1.55 : y1;
              return <g key={`${activeDetection.time}-${index}`} className={`player-detection-item${item.classification_candidate ? " is-candidate" : ""}`}>
                <title>{label}{item.alternative_classes?.length ? ` · alternatif: ${item.alternative_classes.join(" / ")}` : ""}</title>
                <path className="player-detection-box" d={corners} style={{fill:"none",strokeWidth:Math.max(0.7,Math.min(fw/650,Math.min(bw,bh)*0.13))}} />
                <rect className="player-detection-label-bg" x={x1} y={labelY} width={labelWidth} height={fontSize * 1.45} rx={Math.max(2, fontSize * 0.12)} />
                <text x={x1 + fontSize * 0.28} y={labelY + fontSize * 1.05} fontSize={fontSize}>{label}</text>
              </g>;
            })}
          </svg>}
          {showDetectionOverlay && activeDetection?.detections?.length > 0 && <span className="player-detection-tag">AI · {activeDetection.model || "ONNX"} · {activeDetection.detections.length} kotak · {activeDetection.interpolated ? "track terhubung saja" : "sampel deteksi"} · {fmtSec(activeDetection.time)}</span>}
          {activeCandidate?.requiresReview && <div className={`player-quality-tag ${activeCandidate.rejected || activeCandidate.operatorRejected ? "is-rejected" : ""}`} role="status" aria-live="polite">
            <b>{activeCandidate.operatorRejected ? "SEGMEN DITOLAK OPERATOR · DAPAT DIPULIHKAN" : activeCandidate.rejected ? "SEGMEN DITOLAK AI · SEGMEN DITOLAK QUALITY GATE · TIDAK MASUK AUTO-CUT" : "KANDIDAT REVIEW · PERLU VERIFIKASI"}</b>
            <span className="player-quality-heading">{activeCandidate.operatorRejected ? "Status operator:" : "Alasan quality gate:"}</span>
            <ul>{activeWarningText.map((reason, index) => <li key={`${index}-${reason}`}>{reason}</li>)}</ul>
          </div>}
        </div>
      ) : <div className="player-empty">Pilih video untuk preview</div>}
      {err && <div className="player-err">{err}</div>}
      {total > 0 && (
        <div className="player-track" role="slider" tabIndex={0}
          aria-label="Posisi pemutaran video" aria-valuemin={0} aria-valuemax={Math.floor(total)}
          aria-valuenow={Math.min(Math.floor(t), Math.floor(total))}
          aria-valuetext={`${fmtSec(t)} dari ${fmtSec(total)}`}
          onClick={seekFromTrack} onKeyDown={onTrackKeyDown}>
          {markers.map((m, i) => (
            <div key={i} className={`track-mark ${m.className || ""}`} title={m.title}
              style={{ left: `${(m.start / total) * 100}%`, width: `${Math.max(0.4, ((m.end - m.start) / total) * 100)}%` }} />
          ))}
          <div className="track-head" style={{ left: `${(t / total) * 100}%` }} />
        </div>
      )}
      <div className="player-time mono">{fmtSec(t)} / {fmtSec(total)}</div>
    </div>
  );
});

export default VideoPlayer;
