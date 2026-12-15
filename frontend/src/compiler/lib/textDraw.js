// Penggambar teks dan shape Video Compiler. Preview dan PNG ekspor memakai
// layout yang sama agar teks dalam box selalu center dan konsisten.
export const FONTS = ["Segoe UI", "Arial", "Calibri", "Verdana", "Tahoma", "Trebuchet MS", "Georgia",
  "Times New Roman", "Courier New", "Impact", "Comic Sans MS", "Consolas"];

function hexToRgba(hex, a = 1) {
  const h = (hex || "#000000").replace("#", "");
  const n = parseInt(h.length === 3 ? h.split("").map((x) => x + x).join("") : h, 16);
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${a})`;
}
function roundRect(ctx, x, y, w, h, r) {
  ctx.beginPath(); ctx.moveTo(x + r, y); ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r); ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r); ctx.closePath();
}
function setFont(ctx, c, px) {
  ctx.font = `${c.italic ? "italic " : ""}${c.bold ? "700" : "400"} ${px}px "${c.font || "Segoe UI"}", sans-serif`;
}
function fittedFont(ctx, c, W, H, lines, maxWidth, maxHeight) {
  const base = Math.max(4, (Number(c.size) || 72) * Math.min(W, H) / 1080);
  let px = Math.min(base, maxHeight / Math.max(1, lines.length) / 1.22);
  const minPx = 4;
  while (px > minPx) {
    setFont(ctx, c, px);
    const width = Math.max(1, ...lines.map((line) => ctx.measureText(line || " ").width));
    if (width <= maxWidth && px * 1.22 * lines.length <= maxHeight) break;
    px -= 1;
  }
  setFont(ctx, c, px);
  return px;
}

/** Hit-box teks/shape untuk hit-test dan drag pada preview. */
export function textLayout(ctx, c, W, H) {
  const lines = String(c.text ?? "").split("\n");
  const k = Math.min(W, H) / 1080;
  if (c.shape) {
    const shape = c.shape;
    const w = shape.width * W, h = shape.height * H;
    const box = { x: (.5 + (c.offset_x || 0)) * W - w / 2, y: (.5 + (c.offset_y || 0)) * H - h / 2, w, h };
    const pad = Math.max(2, Number(shape.padding ?? 0.08) * Math.min(w, h));
    const align = shape.text_align || "center";
    const vpos = shape.text_v_align || "middle";
    const px = fittedFont(ctx, c, W, H, lines, Math.max(1, w - pad * 2), Math.max(1, h - pad * 2));
    const lh = px * 1.22;
    const widths = lines.map((line) => ctx.measureText(line || " ").width);
    const tw = Math.max(1, ...widths), th = lh * lines.length;
    const ax = align === "left" ? box.x + pad : align === "right" ? box.x + w - pad : box.x + w / 2;
    const top = vpos === "top" ? box.y + pad : vpos === "bottom" ? box.y + h - pad - th : box.y + (h - th) / 2;
    return { box, px, lh, lines, widths, tw, th, ax, top, align, pad, shape: true };
  }
  const px = Math.max(4, (c.size || 72) * k);
  setFont(ctx, c, px);
  const lh = px * 1.22;
  const widths = lines.map((l) => ctx.measureText(l || " ").width);
  const tw = Math.max(...widths, 1), th = lh * lines.length;
  const pad = c.bg ? px * 0.35 : 0;
  const margin = Math.min(W, H) * 0.06;
  const align = c.align || "center";
  let ax = align === "left" ? margin : align === "right" ? W - margin : W / 2;
  let top = c.vpos === "top" ? margin : c.vpos === "middle" ? (H - th) / 2 : H - margin - th;
  ax += (c.offset_x || 0) * W; top += (c.offset_y || 0) * H;
  const boxX = align === "left" ? ax - pad : align === "right" ? ax - tw - pad : ax - tw / 2 - pad;
  return { px, lh, lines, widths, tw, th, pad, ax, top, align, box: { x: boxX, y: top - pad, w: tw + pad * 2, h: th + pad * 2 } };
}

function drawLines(ctx, c, L, alpha = 1) {
  if (!L.lines.length || !String(c.text ?? "")) return;
  ctx.save(); ctx.globalAlpha = alpha;
  ctx.textAlign = L.align; ctx.textBaseline = "top";
  L.lines.forEach((line, i) => {
    const y = L.top + i * L.lh + (L.lh - L.px) / 2;
    if (c.shadow) {
      ctx.shadowColor = "rgba(0,0,0,0.65)"; ctx.shadowBlur = L.px * 0.15;
      ctx.shadowOffsetX = L.px * 0.04; ctx.shadowOffsetY = L.px * 0.05;
    }
    if (c.outline) {
      ctx.lineJoin = "round"; ctx.lineWidth = Math.max(1, L.px * 0.09);
      ctx.strokeStyle = c.outline_color || "#000"; ctx.strokeText(line, L.ax, y);
      ctx.shadowColor = "transparent";
    }
    ctx.fillStyle = c.color || "#fff"; ctx.fillText(line, L.ax, y);
    ctx.shadowColor = "transparent";
  });
  ctx.restore();
}

export function drawText(ctx, c, W, H, alpha = 1) {
  if (c.shape) {
    const L = textLayout(ctx, c, W, H), b = L.box, shape = c.shape;
    ctx.save(); ctx.globalAlpha = alpha; ctx.fillStyle = shape.fill || "#102438";
    if (shape.kind === "ellipse") { ctx.beginPath(); ctx.ellipse(b.x + b.w / 2, b.y + b.h / 2, b.w / 2, b.h / 2, 0, 0, Math.PI * 2); ctx.fill(); }
    else { const radius = Math.max(0, Math.min(b.w, b.h) * Number(shape.radius ?? 0.04)); roundRect(ctx, b.x, b.y, b.w, b.h, radius); ctx.fill(); }
    if (shape.stroke && Number(shape.stroke_width) > 0) {
      ctx.strokeStyle = shape.stroke; ctx.lineWidth = Math.max(1, Number(shape.stroke_width));
      if (shape.kind === "ellipse") { ctx.beginPath(); ctx.ellipse(b.x + b.w / 2, b.y + b.h / 2, Math.max(0,b.w/2-ctx.lineWidth/2), Math.max(0,b.h/2-ctx.lineWidth/2), 0, 0, Math.PI * 2); ctx.stroke(); }
      else { roundRect(ctx, b.x + ctx.lineWidth/2, b.y + ctx.lineWidth/2, b.w - ctx.lineWidth, b.h - ctx.lineWidth, radius); ctx.stroke(); }
    }
    ctx.restore();
    drawLines(ctx, c, L, alpha);
    return b;
  }
  if (!c.text) return null;
  ctx.save(); ctx.globalAlpha = alpha;
  const L = textLayout(ctx, c, W, H);
  if (c.bg) { ctx.fillStyle = hexToRgba(c.bg_color, c.bg_opacity ?? 0.55); roundRect(ctx, L.box.x, L.box.y, L.box.w, L.box.h, L.px * 0.18); ctx.fill(); }
  ctx.restore(); drawLines(ctx, c, L, alpha);
  return L.box;
}

/** PNG transparan seukuran kanvas output; shape + teks tetap satu layer. */
export function textToPNG(c, W, H) {
  const cv = document.createElement("canvas"); cv.width = W; cv.height = H;
  const raster = { ...c };
  if (c.keyframes?.offset_x?.length) raster.offset_x = 0;
  if (c.keyframes?.offset_y?.length) raster.offset_y = 0;
  drawText(cv.getContext("2d"), raster, W, H, 1);
  return cv.toDataURL("image/png");
}
