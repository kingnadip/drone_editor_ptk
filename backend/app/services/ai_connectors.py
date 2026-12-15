"""Local-only AI connector registry.

OpenCV remains the deterministic baseline. Optional Ollama vision inference is
strictly restricted to loopback addresses: source frames are never sent to a
remote/cloud host by this connector.
"""
from __future__ import annotations

import base64
import ipaddress
import importlib.metadata
import importlib.util
import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request
import threading
import time
from pathlib import Path
from typing import Any

import cv2

from ..core.config import paths
from ..core.logging_setup import get_logger

log = get_logger("ai_connectors")
DEFAULT_CONFIG = {
    "mode": "auto",
    # Vision multimodal memakai RAM/VRAM cukup besar; jangan aktifkan otomatis
    # sebelum pengguna menyelesaikan instalasi model lokal.
    "ollama_enabled": False,
    "ollama_base_url": "http://127.0.0.1:11434",
    "ollama_model": "moondream:latest",
    "ollama_timeout_seconds": 75,
    "max_semantic_frames": 0,  # 0 = adaptive candidate review budget
    "jpeg_quality": 78,
}
_QUICK_STATUS_CACHE: dict[str, Any] | None = None
_QUICK_STATUS_CACHE_AT = 0.0
_QUICK_STATUS_LOCK = threading.Lock()
_OBSTRUCTION_WORDS = ("tree", "trees", "vegetation", "plant", "building", "house", "roof",
                      "bridge", "pole", "wire", "cable", "tower", "wall", "billboard",
                      "crane", "scaffold", "smoke", "fog", "cloud")


def config_path() -> Path:
    paths.models.mkdir(parents=True, exist_ok=True)
    return paths.models / "ai_connectors.json"


def get_config() -> dict:
    p = config_path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return {**DEFAULT_CONFIG, **(raw if isinstance(raw, dict) else {})}
    except (OSError, ValueError):
        return dict(DEFAULT_CONFIG)


def save_config(values: dict) -> dict:
    cfg = {**get_config(), **values}
    cfg["mode"] = "auto" if cfg.get("mode") not in ("auto", "local_only") else cfg["mode"]
    cfg["ollama_enabled"] = bool(cfg.get("ollama_enabled"))
    cfg["ollama_timeout_seconds"] = max(5, min(180, int(cfg.get("ollama_timeout_seconds", 45))))
    cfg["max_semantic_frames"] = max(0, min(1500, int(cfg.get("max_semantic_frames", 0))))
    cfg["jpeg_quality"] = max(55, min(92, int(cfg.get("jpeg_quality", 78))))
    cfg["ollama_base_url"] = _normalise_loopback_url(str(cfg.get("ollama_base_url") or "http://127.0.0.1:11434"))
    cfg["ollama_model"] = str(cfg.get("ollama_model") or "").strip()[:120]
    p = config_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)
    return cfg


def _normalise_loopback_url(value: str) -> str:
    parsed = urllib.parse.urlparse(value.strip())
    host = (parsed.hostname or "").strip("[]").lower()
    allowed = host == "localhost"
    try:
        allowed = allowed or ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    if parsed.scheme != "http" or not allowed or parsed.username or parsed.password:
        raise ValueError("Konektor AI hanya boleh memakai URL lokal http://127.0.0.1:PORT atau http://localhost:PORT.")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("URL Ollama harus berupa alamat dasar, tanpa path/query tambahan.")
    port = parsed.port or 11434
    if not 1 <= port <= 65535:
        raise ValueError("Port Ollama tidak valid.")
    return f"http://{host}:{port}"


def _request_json(url: str, payload: dict | None = None, timeout: int = 4) -> dict:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Accept": "application/json", **({"Content-Type": "application/json"} if data else {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(8 * 1024 * 1024)
    result = json.loads(raw.decode("utf-8", errors="replace"))
    return result if isinstance(result, dict) else {}


def _ollama_show(base: str, model_name: str) -> dict:
    try:
        return _request_json(base + "/api/show", {"model": model_name}, timeout=5)
    except Exception:
        return {}


def _looks_like_vision_model(name: str) -> bool:
    low = (name or "").casefold().replace("_", "-")
    compact = re.sub(r"[^a-z0-9]", "", low)
    markers = (
        "qwen25vl", "qwen2vl", "qwen3vl", "llava", "minicpmv", "gemma3",
        "moondream", "internvl", "llama32vision", "llamavision", "phi35vision",
        "mistralsmall31", "granite32vision", "llama4",
    )
    return any(marker in compact for marker in markers)


def ollama_status(cfg: dict | None = None, *, quick: bool = False) -> dict:
    cfg = cfg or get_config()
    try:
        base = _normalise_loopback_url(str(cfg.get("ollama_base_url") or DEFAULT_CONFIG["ollama_base_url"]))
        result = _request_json(base + "/api/tags", timeout=1.25 if quick else 4)
        rows = [x for x in result.get("models", []) if isinstance(x, dict)]
        models = [str(x.get("name") or x.get("model") or "") for x in rows]
        selected = str(cfg.get("ollama_model") or "").strip()
        # Ollama tags are canonical strings (often including a quantization suffix).
        # Resolve an older short alias to an exact installed tag when the base name matches.
        selected_exact_name = next((name for name in models if name.casefold() == selected.casefold()), None)
        if not selected_exact_name and selected and ":" not in selected:
            selected_exact_name = next((name for name in models if name.split(":", 1)[0].casefold() == selected.casefold()), None)
        if not selected_exact_name and selected:
            selected_exact_name = next((name for name in models if name.casefold().startswith(selected.casefold() + "-")), None)
        selected_exact = bool(selected_exact_name)
        selected_details = {}
        if selected_exact_name and not _looks_like_vision_model(selected_exact_name) and not quick:
            selected_details = _ollama_show(base, selected_exact_name)
        elif selected_exact_name and not _looks_like_vision_model(selected_exact_name) and quick:
            try:
                selected_details = _request_json(base + "/api/show", {"model": selected_exact_name}, timeout=1.0)
            except Exception:
                selected_details = {}
        selected_caps = selected_details.get("capabilities") or []
        selected_vision = ("vision" in [str(x).casefold() for x in selected_caps]) or _looks_like_vision_model(selected_exact_name or selected)
        vision_models = []
        for name in models:
            if _looks_like_vision_model(name):
                vision_models.append({"name": name, "capabilities": ["vision (name heuristic)"],
                                      "parameter_size": None})
            elif not quick:
                details = _ollama_show(base, name)
                caps = [str(x).casefold() for x in (details.get("capabilities") or [])]
                if "vision" in caps:
                    vision_models.append({"name": name, "capabilities": caps,
                                          "parameter_size": (details.get("details") or {}).get("parameter_size")})
        return {
            "available": True, "base_url": base, "models": models,
            "selected_model": selected_exact_name or selected, "selected_model_configured": selected,
            "selected_model_available": bool(selected_exact),
            "selected_model_vision": bool(selected_exact and selected_vision),
            "selected_model_capabilities": [str(x) for x in selected_caps],
            "vision_models": vision_models,
            "recommended_model": next((x["name"] for x in vision_models if x["name"].split(":")[0].casefold() == "moondream"),
                                       next((x["name"] for x in vision_models if x["name"].split(":")[0].casefold() == "qwen2.5vl"),
                                            vision_models[0]["name"] if vision_models else None)),
            "note": ("Fast status: /api/tags dan nama model; self-test/daftar capability lengkap tersedia melalui aksi uji konektor." if quick else "Daftar model berasal dari /api/tags; kemampuan vision diperiksa melalui /api/show bila tersedia."),
            "probe_mode": "quick" if quick else "full",
        }
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "base_url": cfg.get("ollama_base_url"), "models": [],
                "selected_model": cfg.get("ollama_model"), "selected_model_available": False,
                "selected_model_vision": False, "vision_models": [], "error": str(exc)[:300]}


def repair_ollama_config(enable: bool = True) -> dict:
    """Choose the exact installed local vision model and persist its canonical tag."""
    cfg = get_config()
    status = ollama_status(cfg)
    if not status.get("available"):
        return {"ok": False, "message": "Server Ollama belum merespons pada alamat lokal. Pastikan Ollama sedang berjalan.", "status": status}
    choices = status.get("vision_models") or []
    if not choices:
        return {"ok": False, "message": "Ollama berjalan, tetapi tidak ada model vision terpasang. Model teks biasa tidak dapat menerima frame gambar. Jalankan: ollama pull moondream:latest", "status": status}
    preferred = str(status.get("recommended_model") or choices[0]["name"])
    updated = save_config({"ollama_model": preferred, "ollama_enabled": bool(enable), "ollama_base_url": status.get("base_url")})
    return {"ok": True, "message": f"Model vision lokal terdeteksi dan dipilih: {preferred}",
            "model": preferred, "config": updated, "status": ollama_status(updated)}


def connector_status(*, quick: bool = False) -> dict:
    """Return connector readiness; quick mode is safe for routine module navigation."""
    global _QUICK_STATUS_CACHE, _QUICK_STATUS_CACHE_AT
    cfg = get_config()
    cache_key = json.dumps({"base": cfg.get("ollama_base_url"), "model": cfg.get("ollama_model"),
                            "enabled": bool(cfg.get("ollama_enabled"))}, sort_keys=True)
    if quick:
        with _QUICK_STATUS_LOCK:
            if _QUICK_STATUS_CACHE is not None and time.monotonic() - _QUICK_STATUS_CACHE_AT < 5:
                cached = dict(_QUICK_STATUS_CACHE)
                cached["config"] = {k: v for k, v in cfg.items() if k not in ("api_key", "token")}
                return cached

    if quick:
        ort_installed = importlib.util.find_spec("onnxruntime") is not None
        try:
            ort_version = importlib.metadata.version("onnxruntime") if ort_installed else None
        except importlib.metadata.PackageNotFoundError:
            ort_version = None
        ort_status = {"installed": ort_installed, "version": ort_version, "providers": [],
                      "note": "Provider lengkap diperiksa pada diagnosis runtime; quick status tidak mengimpor ONNX Runtime."}
    else:
        try:
            import onnxruntime as ort
            ort_status = {"installed": True, "version": ort.__version__,
                          "providers": list(ort.get_available_providers())}
        except Exception:
            ort_status = {"installed": False, "version": None, "providers": [],
                          "note": "ONNX Runtime belum terpasang di environment backend; jalankan start.bat untuk runtime inti atau SETUP_AI_STACK.bat untuk profil ONNX opsional."}

    # Routine GET never repairs/writes connector configuration. Repair remains an explicit POST action.
    ollama = ollama_status(cfg, quick=quick)
    if quick:
        if ollama.get("available") and ollama.get("vision_models") and not (
                ollama.get("selected_model_available") and ollama.get("selected_model_vision")):
            ollama["repair_suggested"] = True
        elif ollama.get("available") and not ollama.get("vision_models"):
            ollama["recommended_model"] = "moondream:latest"
            ollama["setup_command"] = "ollama pull moondream:latest"
    else:
        if ollama.get("available") and ollama.get("vision_models") and (
                not cfg.get("ollama_enabled") or not (ollama.get("selected_model_available") and ollama.get("selected_model_vision"))):
            repaired = repair_ollama_config(enable=True)
            if repaired.get("ok"):
                cfg = get_config()
                ollama = repaired.get("status") or ollama_status(cfg)
        elif ollama.get("available") and not ollama.get("vision_models"):
            ollama["recommended_model"] = "moondream:latest"
            ollama["setup_command"] = "ollama pull moondream:latest"

    opencv_dnn_available = hasattr(cv2, "dnn") and hasattr(cv2.dnn, "readNetFromONNX")
    onnx_runtime_available = bool(ort_status.get("installed"))
    onnx_files = sorted(p.name for p in paths.models.glob("*.onnx"))
    result = {
        "profile": cfg.get("mode", "auto"),
        "privacy": "local_only",
        "cloud_enabled": False,
        "connectors": [
            {"id": "opencv", "name": "OpenCV Visual Engine", "available": True, "active": True,
             "cost": "gratis", "offline": True, "role": "ketajaman, blur, eksposur, gerak, stabilitas, frame similarity"},
            {"id": "onnx", "name": "ONNX Runtime CPU + OpenCV DNN fallback", "available": bool(onnx_runtime_available or opencv_dnn_available),
             "active": bool(onnx_files and (onnx_runtime_available or opencv_dnn_available)),
             "cost": "gratis", "offline": True,
             "role": "RT-DETRv4-S menggunakan ONNX Runtime CPU; YOLOX-S OpenCV DNN menjadi fallback lokal",
             "details": {**ort_status, "opencv_dnn_supported": opencv_dnn_available,
                         "registered_model_files": onnx_files,
                         "runtime_selection": "RT-DETRv4-S ONNX Runtime CPU -> YOLOX-S OpenCV DNN fallback"}},
            {"id": "ollama", "name": "Ollama Vision (loopback)", "available": ollama.get("available", False),
             "active": bool(cfg.get("ollama_enabled") and ollama.get("available") and ollama.get("selected_model_vision")),
             "cost": "gratis", "offline": True, "role": "pemeriksaan semantik pohon/gedung/halangan, fase take-off, dan keterbacaan angle", "details": ollama},
            {"id": "reference_bank", "name": "Bank referensi & feedback", "available": True, "active": True,
             "cost": "gratis", "offline": True, "role": "membandingkan lokasi/area, angle, warna, pencahayaan, ketajaman, dan karakter gerak"},
        ],
        "ollama": ollama,
        "config": {k: v for k, v in cfg.items() if k not in ("api_key", "token")},
        "probe_mode": "quick" if quick else "full",
        "notice": "Inferensi lokal tanpa API berbayar. RT-DETRv4-S ONNX Runtime CPU adalah detektor utama sesuai profil perangkat keras; YOLOX-S COCO dari OpenCV Zoo tetap tersedia sebagai fallback yang divalidasi SHA-256 dan forward pass; NanoDet tetap opsional. MobileNetV3/S3D adalah evidence suite opsional; tidak dipasang pada baseline CPU-only 16 GB dan hanya disiapkan melalui profil temporal_vision dengan syarat RAM/disk/CPU, sedangkan Ollama Vision hanya memakai model lokal pada loopback. Model aerial dengan syarat lisensi/dataset khusus tidak dipasang otomatis.",
    }
    if quick:
        with _QUICK_STATUS_LOCK:
            _QUICK_STATUS_CACHE = dict(result)
            _QUICK_STATUS_CACHE_AT = time.monotonic()
    return result

def _extract_json(text: str) -> dict:
    text = (text or "").strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else {"items": obj if isinstance(obj, list) else []}
    except ValueError:
        pass
    match = re.search(r"\{[\s\S]*\}", text)
    if match:
        try:
            obj = json.loads(match.group(0))
            return obj if isinstance(obj, dict) else {"items": []}
        except ValueError:
            pass
    return {"items": []}


def _frame_b64(path: str, seconds: float, quality: int) -> str | None:
    cap = cv2.VideoCapture(path)
    try:
        cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, float(seconds)) * 1000)
        ok, frame = cap.read()
        if not ok or frame is None:
            return None
        h, w = frame.shape[:2]
        scale = min(1.0, 512.0 / max(h, w))
        if scale < 1.0:
            frame = cv2.resize(frame, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
        ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
        return base64.b64encode(encoded.tobytes()).decode("ascii") if ok else None
    finally:
        cap.release()


def semantic_review_limit(candidates: list[dict], max_semantic_frames: int = 0) -> int:
    """Return an adaptive Vision review count; explicit budgets are five frames/shot."""
    if not candidates:
        return 0
    budget = max(0, int(max_semantic_frames or 0))
    if budget > 0:
        return min(len(candidates), budget // 5)
    point_keys = {(str(row.get("point_code") or ""), str(row.get("direction") or ""))
                  for row in candidates if row.get("point_code")}
    adaptive_budget = max(len(point_keys), min(36, max(6, int(math.ceil(math.sqrt(len(candidates)) * 4)))))
    return min(len(candidates), adaptive_budget)


def analyze_candidate_frames(path: str, candidates: list[dict], cfg: dict | None = None) -> list[dict]:
    """Review five ordered frames per candidate using local Ollama Vision.

    Five ordered frames per candidate provide limited temporal context for take-off,
    obstruction persistence and camera-view usability. This is not a full video model.
    """
    cfg = cfg or get_config()
    if not cfg.get("ollama_enabled") or not cfg.get("ollama_model") or not candidates:
        return []
    status = ollama_status(cfg)
    if not status.get("available") or not status.get("selected_model_available") or not status.get("selected_model_vision"):
        return []
    max_frames = max(0, int(cfg.get("max_semantic_frames", 0)))
    quality_ranked = sorted(enumerate(candidates), key=lambda x: float(x[1].get("quality_score") or 0), reverse=True)
    # Automatic review scales with the candidate pool and unique template slots.
    # Explicit budgets are frame counts (five frames per reviewed candidate).
    limit = semantic_review_limit(candidates, max_frames)
    if limit <= 0:
        return []
    # Ensure semantic review is distributed across different monitoring points,
    # instead of repeatedly checking several clips from the same area.
    ranked = []
    used_points = set()
    selected_indexes = set()
    for row in quality_ranked:
        # Same point in outbound and return is a separate scene check.
        point_key = (str(row[1].get("point_code") or ""), str(row[1].get("direction") or ""))
        if point_key[0] and point_key not in used_points:
            ranked.append(row); used_points.add(point_key); selected_indexes.add(row[0])
            if len(ranked) >= limit:
                break
    if len(ranked) < limit:
        for row in quality_ranked:
            if row[0] not in selected_indexes:
                ranked.append(row); selected_indexes.add(row[0])
                if len(ranked) >= limit:
                    break
    cap = cv2.VideoCapture(path)
    frame_groups: list[tuple[int, list[str]]] = []
    try:
        for original_index, candidate in ranked:
            start = float(candidate.get("start", 0))
            end = float(candidate.get("end", 0))
            if end <= start:
                continue
            pad = min(0.25, max(0.0, (end - start) * 0.08))
            span = max(0.0, end - start)
            sample_times = [start + span * frac for frac in (0.08, 0.29, 0.50, 0.71, 0.92)]
            encoded = []
            for seconds in sample_times:
                cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, seconds) * 1000)
                ok, frame = cap.read()
                if not ok or frame is None:
                    continue
                h, w = frame.shape[:2]
                scale = min(1.0, 512.0 / max(h, w))
                if scale < 1.0:
                    frame = cv2.resize(frame, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
                ok, image_jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, int(cfg.get("jpeg_quality", 78))])
                if ok:
                    encoded.append(base64.b64encode(image_jpeg.tobytes()).decode("ascii"))
            if len(encoded) >= 4:
                frame_groups.append((original_index, encoded))
    finally:
        cap.release()
    if not frame_groups:
        return []
    base = _normalise_loopback_url(str(cfg.get("ollama_base_url") or DEFAULT_CONFIG["ollama_base_url"]))
    timeout = int(cfg.get("ollama_timeout_seconds", 45))
    results: list[dict] = []
    # Two five-frame sequences per inference keep payloads manageable on low-RAM PCs.
    for start_idx in range(0, len(frame_groups), 2):
        block = frame_groups[start_idx:start_idx + 2]
        images: list[str] = []
        mapping: list[str] = []
        for group_index, (original_index, group) in enumerate(block):
            first = len(images)
            images.extend(group)
            mapping.append(f"candidate_index {original_index}: images {first}..{len(images)-1} in chronological order")
        candidate_context = []
        for original_index, candidate in block:
            candidate_context.append({
                "candidate_index": original_index,
                "monitoring_point": candidate.get("point_name") or candidate.get("point_code") or "unknown",
                "point_description": candidate.get("point_description") or "",
                "point_code": candidate.get("point_code"),
                "direction": candidate.get("direction"),
                "required_visual_targets": candidate.get("target_cues") or [],
                "exclude_if_only": candidate.get("exclude_cues") or [],
                "available_monitoring_points": candidate.get("_available_template_points") or [],
            })
        prompt = (
            "You are a strict aerial-drone footage quality and monitoring-area reviewer. Each candidate is represented by "
            "FIVE chronologically ordered frames sampled at 8%, 29%, 50%, 71% and 92% of the candidate. Compare ALL frames; "
            "never judge from a single thumbnail. Candidate mapping: "
            + json.dumps(candidate_context, ensure_ascii=False) + ". Frame groups: " + "; ".join(mapping) + ". "
            "For EACH candidate, compare visible scene with its required_visual_targets and point_description. "
            "A ship by itself, open sea, mountain, clouds, grass or scenic landscape is NOT evidence of a road, gate, "
            "parking yard, terminal forecourt or dock/loading area. Require visible evidence of the actual monitoring area. "
            "Estimate visible weather only when the sky/precipitation is directly observable; allowed values are sunny, cloudy, overcast, rain, fog, unknown. "
            "Do not infer weather from road wetness alone, do not infer a precise temperature, and use unknown when the sky is not visible. "
            "Measure framing and temporal movement explicitly. A usable view must show the target at a readable scale, "
            "not as a tiny distant patch. Flag if target shrinks across the ordered frames or the drone moves away, "
            "even if the final frame looks scenic. Do not reward a distant retreating view. "
            "Estimate what share of the REQUIRED TARGET AREA is blocked by trees, buildings, poles, wires, birds, roofs, "
            "bridges, smoke or fog; do not count ordinary vehicles as obstruction. "
            "Also compare every candidate against available_monitoring_points. Return a point code only when evidence is strong; "
            "otherwise null. Do not invent a new point code. "
            "Return strict JSON only: {\"items\":[{\"candidate_index\":0,\"target_match\":0.0,"
            "\"matched_point_code\":null,\"best_point_match_score\":0.0,\"scene_labels\":[\"road\"],"
            "\"target_notes\":\"visible evidence vs target\",\"obstruction_fraction\":0.0,"
            "\"obstruction_types\":[\"tree\"],\"flight_phase\":\"stable|takeoff|landing|uncertain\","
            "\"view_quality\":0.0,\"framing_distance\":\"usable|too_far|too_close|unknown\","
            "\"target_coverage_fraction\":0.0,\"target_visibility\":0.0,"
            "\"camera_motion\":\"approaching|retreating|lateral|hover|orbit|ascent|descent|takeoff|landing|uncertain\","
            "\"target_scale_trend\":\"growing|stable|shrinking|unknown\","
            "\"composition_score\":0.0,\"notes\":\"short reason\"}]}. "
            "target_match is 0..1 for the specified monitoring point, not general visual quality. "
            "framing_distance is about whether the requested target is actually inspectable: too_far when tiny/low-detail; "
            "usable only when sufficient context and detail are visible. target_coverage_fraction is the image fraction "
            "occupied by the target AREA, not the whole landscape. target_visibility is the visible share of that target. "
            "camera_motion and target_scale_trend compare the full sequence. If target gets smaller or loses detail, "
            "use retreating/shrinking. composition_score is 0..1 for a stable, readable, unobstructed inspection shot. "
            "If uncertain, use unknown and low scores; never guess. Do not invent unseen details."
        )
        payload = {"model": cfg["ollama_model"], "prompt": prompt, "images": images,
                   "stream": False, "format": "json", "options": {"temperature": 0, "num_predict": 700}}
        try:
            try:
                response = _request_json(base + "/api/generate", payload, timeout=timeout)
            except urllib.error.HTTPError as exc:
                if exc.code != 400:
                    raise
                payload.pop("format", None)
                response = _request_json(base + "/api/generate", payload, timeout=timeout)
            parsed = _extract_json(response.get("response", ""))
            items = parsed.get("items", [])
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    try:
                        ci = int(item.get("candidate_index"))
                    except (TypeError, ValueError):
                        continue
                    item["candidate_index"] = ci
                    item["obstruction_fraction"] = max(0.0, min(1.0, float(item.get("obstruction_fraction", 0))))
                    item["view_quality"] = max(0.0, min(1.0, float(item.get("view_quality", 0.5))))
                    item["obstruction_types"] = [str(x).lower()[:40] for x in (item.get("obstruction_types") or [])][:12]
                    item["target_match"] = max(0.0, min(1.0, float(item.get("target_match", 0.0))))
                    item["best_point_match_score"] = max(0.0, min(1.0, float(item.get("best_point_match_score", item["target_match"]))))
                    def norm_score(key):
                        try: return max(0.0, min(1.0, float(item.get(key, 0))))
                        except (TypeError, ValueError): return 0.0
                    for key in ("target_coverage_fraction", "target_visibility", "composition_score", "weather_confidence"):
                        item[key] = norm_score(key)
                    weather_value = str(item.get("weather_condition") or "unknown").casefold()
                    item["weather_condition"] = weather_value if weather_value in {"sunny", "cloudy", "overcast", "rain", "fog", "unknown"} else "unknown"
                    item["framing_distance"] = str(item.get("framing_distance") or "unknown").lower()[:24]
                    item["camera_motion"] = str(item.get("camera_motion") or "uncertain").lower()[:24]
                    item["target_scale_trend"] = str(item.get("target_scale_trend") or "unknown").lower()[:24]
                    matched_code = item.get("matched_point_code")
                    item["matched_point_code"] = str(matched_code)[:12] if matched_code not in (None, "", "null") else None
                    item["scene_labels"] = [str(x).lower()[:40] for x in (item.get("scene_labels") or [])][:15]
                    item["target_notes"] = str(item.get("target_notes") or "")[:500]
                    item["connector"] = "Ollama local"
                    item["model"] = cfg["ollama_model"]
                    item["frames_reviewed"] = len(next((g for ix, g in block if ix == ci), []))
                    results.append(item)
        except Exception as exc:  # noqa: BLE001
            log.warning("Ollama vision inference dilewati pada kandidat %s: %s", mapping, exc)
    return results



def classify_aerial_transport_monitoring(path: str, cfg: dict | None = None) -> dict:
    """Classify authorized preview footage for aerial-drone transport monitoring.

    This optional path uses a configured loopback Ollama vision model only. It
    requires BOTH an aerial-UAV viewpoint and a visible transport monitoring
    area; a ship, sea, landscape, or generic aerial image alone is insufficient.
    It never treats an unavailable model as a negative classification.
    """
    cfg = cfg or get_config()
    if not cfg.get("ollama_enabled") or not cfg.get("ollama_model"):
        return {"available": False, "relevant": None, "confidence": 0.0,
                "reason": "Ollama Vision lokal belum diaktifkan.", "method": "not_run"}
    status = ollama_status(cfg)
    if (not status.get("available") or not status.get("selected_model_available")
            or not status.get("selected_model_vision")):
        return {"available": False, "relevant": None, "confidence": 0.0,
                "reason": "Model Vision lokal belum siap atau tidak mendukung gambar.", "method": "not_run"}
    cap = cv2.VideoCapture(str(path))
    images: list[str] = []
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
        count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        duration = count / fps if fps > 0 and count > 0 else 0.0
        if duration <= 0:
            return {"available": False, "relevant": None, "confidence": 0.0,
                    "reason": "Durasi video preview tidak dapat dibaca.", "method": "not_run"}
        for fraction in (0.08, 0.24, 0.40, 0.58, 0.76, 0.92):
            cap.set(cv2.CAP_PROP_POS_MSEC, duration * fraction * 1000.0)
            ok, frame = cap.read()
            if not ok or frame is None or not frame.size:
                continue
            h, w = frame.shape[:2]
            scale = min(1.0, 512.0 / max(h, w))
            if scale < 1.0:
                frame = cv2.resize(frame, (max(1, round(w * scale)), max(1, round(h * scale))), interpolation=cv2.INTER_AREA)
            ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, int(cfg.get("jpeg_quality", 78))])
            if ok:
                images.append(base64.b64encode(encoded.tobytes()).decode("ascii"))
    finally:
        cap.release()
    if len(images) < 3:
        return {"available": False, "relevant": None, "confidence": 0.0,
                "reason": "Minimal tiga frame representatif tidak tersedia.", "method": "not_run"}

    prompt = (
        "Review these chronologically sampled video frames for source identity. "
        "Decide two separate facts: (1) whether the CAMERA VIEWPOINT is a drone/UAV flying aerial view, "
        "not ground CCTV, dashcam, handheld, fixed rooftop, passenger aircraft, or an image containing a drone; "
        "(2) whether the aerial view visibly covers a transport-monitoring area such as a road/highway, toll gate, "
        "vehicle queue, parking/terminal access, ferry-port vehicle lanes, bridge traffic, or transport interchange. "
        "A ship alone, open sea, beach, skyline, clouds, fields, or a scenic aerial view is NOT a transport monitoring area. "
        "Require visible road/vehicle/queue/terminal access evidence, not just the word port or a ship. "
        "Return strict JSON only: {\"camera_view\":\"aerial_drone|ground|uncertain\","
        "\"transport_scene\":\"road|highway|toll_gate|vehicle_queue|parking|ferry_port_access|bridge|other|none|uncertain\","
        "\"drone_confidence\":0.0,\"transport_confidence\":0.0,"
        "\"relevant\":false,\"reason\":\"brief evidence from visible frames\"}. "
        "relevant may be true only when camera_view is aerial_drone AND transport_scene is a valid transport area. "
        "Do not infer unseen camera movement or location. When ambiguous, use uncertain and low confidence."
    )
    base = _normalise_loopback_url(str(cfg.get("ollama_base_url") or DEFAULT_CONFIG["ollama_base_url"]))
    payload = {"model": cfg["ollama_model"], "prompt": prompt, "images": images,
               "stream": False, "format": "json", "options": {"temperature": 0, "num_predict": 220}}
    try:
        try:
            response = _request_json(base + "/api/generate", payload, timeout=int(cfg.get("ollama_timeout_seconds", 45)))
        except urllib.error.HTTPError as exc:
            if exc.code != 400:
                raise
            payload.pop("format", None)
            response = _request_json(base + "/api/generate", payload, timeout=int(cfg.get("ollama_timeout_seconds", 45)))
        parsed = _extract_json(response.get("response", ""))
        camera = str(parsed.get("camera_view") or "uncertain").casefold()
        scene = str(parsed.get("transport_scene") or "uncertain").casefold()
        try:
            drone_conf = max(0.0, min(1.0, float(parsed.get("drone_confidence") or 0)))
            transport_conf = max(0.0, min(1.0, float(parsed.get("transport_confidence") or 0)))
        except (TypeError, ValueError):
            drone_conf = transport_conf = 0.0
        valid_scene = scene in {"road", "highway", "toll_gate", "vehicle_queue", "parking", "ferry_port_access", "bridge"}
        affirmative = bool(parsed.get("relevant")) and camera == "aerial_drone" and valid_scene
        negative = (camera == "ground" or scene == "none")
        confidence = min(drone_conf, transport_conf)
        relevant = True if affirmative and confidence >= 0.82 else False if negative and confidence >= 0.92 else None
        return {"available": True, "relevant": relevant, "confidence": round(confidence, 3),
                "camera_view": camera, "transport_scene": scene,
                "drone_confidence": round(drone_conf, 3), "transport_confidence": round(transport_conf, 3),
                "reason": str(parsed.get("reason") or "Penilaian multimodal lokal selesai.")[:500],
                "frames_reviewed": len(images), "model": cfg["ollama_model"],
                "method": "Ollama Vision local · aerial transport identity"}
    except Exception as exc:
        log.warning("Identifikasi aerial-transport Vision lokal gagal: %s", exc)
        return {"available": False, "relevant": None, "confidence": 0.0,
                "reason": str(exc)[:400], "method": "failed"}

def assess_visual_weather(path: str, cfg: dict | None = None) -> dict:
    """Optional local-only weather impression from video frames; never meteorological truth."""
    cfg = cfg or get_config()
    if not cfg.get("ollama_enabled") or not cfg.get("ollama_model"):
        return {"available": False, "weather_condition": "unknown",
                "reason": "Ollama Vision tidak diaktifkan; cuaca visual tidak dinilai.",
                "method": "not_run"}
    status = ollama_status(cfg)
    if not status.get("available") or not status.get("selected_model_available") or not status.get("selected_model_vision"):
        return {"available": False, "weather_condition": "unknown",
                "reason": "Model vision lokal belum tersedia atau tidak memiliki kemampuan gambar.",
                "method": "not_run"}
    cap = cv2.VideoCapture(str(path))
    images = []
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 0
        count = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
        duration = count / fps if fps > 0 and count > 0 else 0
        if duration <= 0:
            return {"available": False, "weather_condition": "unknown", "reason": "Durasi video tidak dapat dibaca.", "method": "not_run"}
        for fraction in (0.10, 0.30, 0.50, 0.70, 0.90):
            cap.set(cv2.CAP_PROP_POS_MSEC, duration * fraction * 1000)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            h, w = frame.shape[:2]
            scale = min(1.0, 512.0 / max(h, w))
            if scale < 1:
                frame = cv2.resize(frame, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
            ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, int(cfg.get("jpeg_quality", 78))])
            if ok:
                images.append(base64.b64encode(encoded.tobytes()).decode("ascii"))
    finally:
        cap.release()
    if len(images) < 2:
        return {"available": False, "weather_condition": "unknown", "reason": "Frame representatif tidak cukup.", "method": "not_run"}
    prompt = (
        "Assess only directly visible weather evidence in these chronologically sampled outdoor frames. "
        "Allowed weather_condition values: sunny, cloudy, overcast, rain, fog, unknown. "
        "Do not infer weather from a wet road, water reflections, color grading, or season. "
        "Use unknown when the sky/precipitation is not clearly visible. Do not estimate temperature or forecast. "
        "Return strict JSON: {\"weather_condition\":\"unknown\",\"confidence\":0.0,"
        "\"evidence\":\"brief directly visible cues\",\"sky_visible\":false,\"precipitation_visible\":false}."
    )
    base = _normalise_loopback_url(str(cfg.get("ollama_base_url") or DEFAULT_CONFIG["ollama_base_url"]))
    payload = {"model": cfg["ollama_model"], "prompt": prompt, "images": images,
               "stream": False, "format": "json", "options": {"temperature": 0, "num_predict": 120}}
    try:
        try:
            response = _request_json(base + "/api/generate", payload, timeout=max(5, min(15, int(cfg.get("ollama_timeout_seconds", 15)))))
        except urllib.error.HTTPError as exc:
            if exc.code != 400:
                raise
            payload.pop("format", None)
            response = _request_json(base + "/api/generate", payload, timeout=max(5, min(15, int(cfg.get("ollama_timeout_seconds", 15)))))
        parsed = _extract_json(response.get("response", ""))
        condition = str(parsed.get("weather_condition") or "unknown").casefold()
        if condition not in {"sunny", "cloudy", "overcast", "rain", "fog", "unknown"}:
            condition = "unknown"
        try:
            confidence = max(0.0, min(1.0, float(parsed.get("confidence", 0))))
        except (TypeError, ValueError):
            confidence = 0.0
        return {"available": True, "weather_condition": condition, "confidence": round(confidence, 3),
                "evidence": str(parsed.get("evidence") or "")[:500],
                "sky_visible": bool(parsed.get("sky_visible")),
                "precipitation_visible": bool(parsed.get("precipitation_visible")),
                "frames_reviewed": len(images), "model": cfg["ollama_model"],
                "method": "Ollama Vision local", "qualification": "Estimasi visual, bukan observasi stasiun meteorologi atau prakiraan resmi."}
    except Exception as exc:
        log.warning("Penilaian cuaca visual lokal gagal: %s", exc)
        return {"available": False, "weather_condition": "unknown", "reason": str(exc)[:300], "method": "failed"}
