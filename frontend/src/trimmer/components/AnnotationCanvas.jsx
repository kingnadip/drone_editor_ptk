import { useRef, useState } from "react";

const VIEW_W = 1000;
const VIEW_H = 562;

export default function AnnotationCanvas({ src, boxes = [], onChange, className = "vehicle" }) {
  const svgRef = useRef(null);
  const [draft, setDraft] = useState(null);

  const point = (event) => {
    const rect = svgRef.current?.getBoundingClientRect();
    if (!rect || !rect.width || !rect.height) return null;
    return {
      x: Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width)),
      y: Math.max(0, Math.min(1, (event.clientY - rect.top) / rect.height)),
    };
  };

  const start = (event) => {
    if (event.button !== 0) return;
    const p = point(event);
    if (!p) return;
    event.preventDefault();
    event.currentTarget.setPointerCapture?.(event.pointerId);
    setDraft({ x: p.x, y: p.y, width: 0, height: 0 });
  };

  const move = (event) => {
    if (!draft) return;
    const p = point(event);
    if (!p) return;
    setDraft({
      x: Math.min(draft.x, p.x), y: Math.min(draft.y, p.y),
      width: Math.abs(p.x - draft.x), height: Math.abs(p.y - draft.y),
      anchorX: draft.anchorX ?? draft.x, anchorY: draft.anchorY ?? draft.y,
    });
  };

  const finish = (event) => {
    if (!draft) return;
    const p = point(event);
    if (!p) { setDraft(null); return; }
    const anchorX = draft.anchorX ?? draft.x;
    const anchorY = draft.anchorY ?? draft.y;
    const box = {
      class_name: className,
      x: Math.max(0, Math.min(anchorX, p.x)),
      y: Math.max(0, Math.min(anchorY, p.y)),
      width: Math.abs(p.x - anchorX),
      height: Math.abs(p.y - anchorY),
    };
    if (box.width >= 0.006 && box.height >= 0.006) onChange([...boxes, box]);
    setDraft(null);
  };

  if (!src) return <div className="empty">Pilih frame untuk mulai anotasi.</div>;

  return (
    <div style={{ position: "relative", width: "100%", maxWidth: 960, aspectRatio: "16 / 9", background: "#0f172a", borderRadius: 10, overflow: "hidden", touchAction: "none" }}>
      <img src={src} alt="Frame untuk anotasi" draggable={false} style={{ width: "100%", height: "100%", objectFit: "contain", display: "block", pointerEvents: "none" }} />
      <svg ref={svgRef} viewBox={`0 0 ${VIEW_W} ${VIEW_H}`} preserveAspectRatio="none"
        onPointerDown={start} onPointerMove={move} onPointerUp={finish} onPointerCancel={() => setDraft(null)}
        style={{ position: "absolute", inset: 0, width: "100%", height: "100%", cursor: "crosshair" }}>
        {boxes.map((box, index) => (
          <g key={`${index}-${box.class_name}`}>
            <rect x={box.x * VIEW_W} y={box.y * VIEW_H} width={box.width * VIEW_W} height={box.height * VIEW_H}
              fill="rgba(34,197,94,0.10)" stroke="#22c55e" strokeWidth="2.2" vectorEffect="non-scaling-stroke" />
            <text x={box.x * VIEW_W + 4} y={Math.max(15, box.y * VIEW_H - 5)} fill="#86efac" fontSize="18" fontWeight="700" stroke="#0f172a" strokeWidth="3" paintOrder="stroke">{box.class_name || "object"}</text>
          </g>
        ))}
        {draft && <rect x={draft.x * VIEW_W} y={draft.y * VIEW_H} width={draft.width * VIEW_W} height={draft.height * VIEW_H}
          fill="rgba(250,204,21,0.16)" stroke="#facc15" strokeWidth="2" strokeDasharray="7 5" vectorEffect="non-scaling-stroke" />}
      </svg>
    </div>
  );
}
