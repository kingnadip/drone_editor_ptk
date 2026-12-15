import { useEffect, useRef, useState } from "react";
import { fmtSec } from "../services/api.js";

/** Pemilih segmen frame-aware. Semua perubahan diselaraskan ke frame sumber. */
export default function SegmentSelector({ duration, value, onChange, playerRef, markers = [], label, actions, fps = 30 }) {
  const track = useRef(null);
  const drag = useRef(null);
  const [hover, setHover] = useState(null);
  const total = Number(duration) || 0;
  const sourceFps = Number.isFinite(Number(fps)) && Number(fps) > 0 ? Number(fps) : 30;
  const frameStep = 1 / sourceFps;
  const minLen = Math.max(0.5, frameStep * 2);
  const snap = (t) => Math.round(Math.max(0, Math.min(total, Number(t) || 0)) * sourceFps) / sourceFps;
  const a = snap(value?.start ?? 0);
  const b = Math.max(a + minLen, snap(value?.end ?? 0));
  const safeB = Math.min(total, b);
  const pct = (t) => (total ? `${(t / total) * 100}%` : "0%");
  const frame = (t) => Math.round(t * sourceFps);
  const timeAt = (clientX) => {
    if (!track.current) return 0;
    const r = track.current.getBoundingClientRect();
    return snap(((clientX - r.left) / Math.max(1, r.width)) * total);
  };
  const seek = (t) => playerRef?.current?.seek(t);
  const emit = (start, end) => {
    const s = snap(start);
    const e = snap(end);
    const validEnd = Math.max(Math.min(total, s + minLen), e);
    onChange({ start: s, end: Math.min(total, validEnd) });
  };

  useEffect(() => {
    const move = (e) => {
      if (!drag.current) return;
      const t = timeAt(e.clientX);
      const d = drag.current;
      let next;
      if (d.mode === "start") next = { start: Math.min(t, d.b - minLen), end: d.b };
      else if (d.mode === "end") next = { start: d.a, end: Math.max(t, d.a + minLen) };
      else if (d.mode === "new") next = t >= d.origin
        ? { start: d.origin, end: Math.max(t, d.origin + minLen) }
        : { start: t, end: Math.max(d.origin, t + minLen) };
      else {
        const len = d.b - d.a;
        const start = snap(Math.max(0, Math.min(total - len, d.a + (t - d.origin))));
        next = { start, end: snap(start + len) };
      }
      emit(next.start, next.end);
      seek(d.mode === "end" ? next.end : next.start);
    };
    const up = () => { drag.current = null; document.body.classList.remove("is-dragging"); };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
    window.addEventListener("pointercancel", up);
    return () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      window.removeEventListener("pointercancel", up);
    };
  }, [a, safeB, total, sourceFps]); // eslint-disable-line react-hooks/exhaustive-deps

  const begin = (mode, e) => {
    e.preventDefault(); e.stopPropagation();
    const t = timeAt(e.clientX);
    drag.current = { mode, origin: t, a, b: safeB };
    document.body.classList.add("is-dragging");
    if (mode === "new") { emit(t, Math.min(total, t + minLen)); seek(t); }
  };
  const nudge = (which, deltaFrames) => {
    const delta = deltaFrames * frameStep;
    if (which === "start") {
      const next = snap(Math.max(0, Math.min(a + delta, safeB - minLen)));
      emit(next, safeB); seek(next);
    } else {
      const next = snap(Math.max(a + minLen, Math.min(total, safeB + delta)));
      emit(a, next); seek(next);
    }
  };
  const fromPlayer = (which) => {
    const t = snap(playerRef?.current?.currentTime?.() ?? 0);
    if (which === "start") emit(t, safeB > t + minLen ? safeB : Math.min(total, t + 3));
    else emit(a < t - minLen ? a : Math.max(0, t - 3), t);
  };
  const setFromInput = (which, raw) => {
    if (raw === "") return;
    const num = Number(raw);
    if (!Number.isFinite(num)) return;
    if (which === "start") emit(Math.min(num, safeB - minLen), safeB);
    else emit(a, Math.max(num, a + minLen));
  };

  if (!total) return null;
  return (
    <div className="seg-select">
      <div className="seg-select-head">
        <strong className="small">{label || "Pilih segmen di video"}</strong>
        <span className="small muted">Seret area atau pegangan. Presisi mengikuti {sourceFps.toFixed(3)} fps ({frameStep.toFixed(4)} dtk/frame).</span>
      </div>
      <div ref={track} className="seg-track" onPointerDown={(e) => begin("new", e)}
        onPointerMove={(e) => setHover(timeAt(e.clientX))} onPointerLeave={() => setHover(null)}>
        {markers.map((m, i) => (
          <div key={i} className={`seg-mark ${m.className || ""}`} title={m.title || (m.qualityFlags || []).join(" · ")}
            style={{ left: pct(m.start), width: `max(2px, ${pct(m.end - m.start)})` }} />
        ))}
        <div className="seg-range" style={{ left: pct(a), width: pct(safeB - a) }}
          onPointerDown={(e) => begin("move", e)} title={`${fmtSec(a)} – ${fmtSec(safeB)} (${(safeB - a).toFixed(3)} dtk)`} />
        <div className="seg-handle seg-handle-start" style={{ left: pct(a) }} onPointerDown={(e) => begin("start", e)} title="Geser untuk mengubah AWAL" />
        <div className="seg-handle seg-handle-end" style={{ left: pct(safeB) }} onPointerDown={(e) => begin("end", e)} title="Geser untuk mengubah AKHIR" />
        {hover != null && !drag.current && <div className="seg-hover" style={{ left: pct(hover) }}><span>{fmtSec(hover)}</span></div>}
      </div>
      <div className="seg-select-foot">
        <div className="seg-time seg-time-precise">
          <span className="small muted">Awal</span>
          <button className="btn btn-sm btn-ghost" type="button" onClick={() => nudge("start", -1)} title="Satu frame mundur">−1f</button>
          <input className="input mono" type="number" min="0" max={safeB - minLen} step={frameStep} value={a.toFixed(4)} onChange={(e) => setFromInput("start", e.target.value)} aria-label="Timestamp awal dalam detik" />
          <button className="btn btn-sm btn-ghost" type="button" onClick={() => nudge("start", 1)} title="Satu frame maju">+1f</button>
          <button className="btn btn-sm" type="button" onClick={() => fromPlayer("start")} title="Ambil posisi pemutar sebagai awal">⌖ posisi</button>
          <span className="small muted">Frame {frame(a)}</span>
        </div>
        <div className="seg-time seg-time-precise">
          <span className="small muted">Akhir</span>
          <button className="btn btn-sm btn-ghost" type="button" onClick={() => nudge("end", -1)} title="Satu frame mundur">−1f</button>
          <input className="input mono" type="number" min={a + minLen} max={total} step={frameStep} value={safeB.toFixed(4)} onChange={(e) => setFromInput("end", e.target.value)} aria-label="Timestamp akhir dalam detik" />
          <button className="btn btn-sm btn-ghost" type="button" onClick={() => nudge("end", 1)} title="Satu frame maju">+1f</button>
          <button className="btn btn-sm" type="button" onClick={() => fromPlayer("end")} title="Ambil posisi pemutar sebagai akhir">⌖ posisi</button>
          <span className="small muted">Frame {frame(safeB)}</span>
        </div>
        <span className="mono small">Durasi {(safeB - a).toFixed(3)} dtk</span>
        <button className="btn btn-sm" type="button" onClick={() => playerRef?.current?.playRange(a, safeB)}>▶ Putar pilihan</button>
        <span className="seg-actions">{actions}</span>
      </div>
    </div>
  );
}
