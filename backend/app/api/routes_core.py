"""Endpoint sistem, template, proyek, pengaturan, model AI."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import uuid
import urllib.parse
import urllib.request
from pathlib import Path

import cv2
from fastapi import APIRouter, Body, File, HTTPException, UploadFile

from ..core.config import (APP_NAME, APP_VERSION, BATCH_STATUS_LABELS, CONCURRENCY_OPTIONS, DEFAULT_SETTINGS,
                           FINAL_DURATIONS, ITEM_STATUS_LABELS, MAX_BATCH_VIDEOS, TRAFFIC_CONDITIONS, paths)
from ..core.templates_config import all_templates, get_template, route_text
from ..database import db
from ..schemas.models import (ModelConfigCreate, ModelConfigUpdate, ProjectCreate, ProjectUpdate,
                              SettingsUpdate, dump)
from ..services import batch_service, hardware_service
from ..workers import batch_worker

router = APIRouter(prefix="/api")


@router.get("/health")
def health():
    """Fast liveness/readiness probe: never launches subprocesses or model probes."""
    from ..main import (APP_FRONTEND_SOURCE_FINGERPRINT, APP_INSTALLATION_ID,
                        admission_runtime_identity, startup_status)
    from ..core.release_identity import RECOVERY_REVISION
    # Hardware detection may invoke FFmpeg, OpenCV and optional runtimes. Use
    # the last completed snapshot only; the probe must remain constant-time.
    hw = getattr(hardware_service, "_cache", None)
    return {
        "status": "ok", "app": APP_NAME, "version": APP_VERSION,
        "installation_id": APP_INSTALLATION_ID,
        "recovery_revision": RECOVERY_REVISION,
        "frontend_source_fingerprint": APP_FRONTEND_SOURCE_FINGERPRINT,
        # The launcher validates this exact module identity on /api/health.
        # Keep it aligned with /api/live; otherwise a healthy backend is rejected
        # and the supervisor tears it down before it can serve traffic.
        "admission_runtime": admission_runtime_identity(),
        "mode": (hw or {}).get("mode", "initializing"),
        "ffmpeg": (hw or {}).get("ffmpeg_available"),
        "ffprobe": (hw or {}).get("ffprobe_available"),
        "active_items": batch_worker.active_items(),
        "data_dir": str(paths.data),
        "startup": startup_status(),
    }


@router.get("/meta")
def meta():
    return {"traffic_conditions": TRAFFIC_CONDITIONS, "final_durations": FINAL_DURATIONS,
            "concurrency_options": [1, 2, 3], "max_batch_videos": MAX_BATCH_VIDEOS,
            "item_status_labels": ITEM_STATUS_LABELS, "batch_status_labels": BATCH_STATUS_LABELS,
            "trip_modes": {"outbound": "Pergi saja", "round_trip": "Pergi dan kembali"}}


# ---------------------------------------------------------------- template
def _tmpl_public(t: dict) -> dict:
    t["route_outbound_text"] = route_text(t["route_outbound"])
    t["route_return_text"] = route_text(t["route_return"])
    return t


@router.get("/templates")
def templates():
    return [_tmpl_public(t) for t in all_templates()]


@router.get("/templates/{code}")
def template(code: str):
    t = get_template(code)
    if not t:
        raise HTTPException(404, "Template tidak ditemukan")
    return _tmpl_public(t)


# ---------------------------------------------------------------- proyek
@router.post("/projects")
def create_project(body: ProjectCreate):
    return batch_service.create_project(body.name, body.template_code, body.description, body.location_name)


@router.get("/projects")
def list_projects():
    return batch_service.list_projects()


@router.get("/projects/{project_id}")
def get_project(project_id: int):
    p = batch_service.get_project(project_id)
    p["batches"] = batch_service.list_batches(project_id, include_groups=False)
    return p


@router.patch("/projects/{project_id}")
def update_project(project_id: int, body: ProjectUpdate):
    return batch_service.update_project(project_id, dump(body))


@router.get("/dashboard")
def dashboard():
    # Dashboard data must not wait for hardware discovery subprocesses.
    hw = hardware_service.dashboard_snapshot()
    return {
        "projects": db.scalar("SELECT COUNT(*) FROM projects"),
        "batches": db.scalar("SELECT COUNT(*) FROM batch_jobs"),
        "batches_running": db.scalar("SELECT COUNT(*) FROM batch_jobs WHERE status IN ('running','queued')"),
        "videos": db.scalar("SELECT COUNT(*) FROM source_videos"),
        "videos_review": db.scalar("SELECT COUNT(*) FROM batch_items WHERE status='review'"),
        "videos_failed": db.scalar("SELECT COUNT(*) FROM batch_items WHERE status='failed'"),
        "final_videos": db.scalar("SELECT COUNT(*) FROM final_videos"),
        "exports_done": db.scalar("SELECT COUNT(*) FROM export_jobs WHERE status='done' AND kind='final'"),
        "recent_batches": batch_service.list_batches(include_groups=False, limit=6),
        "recent_exports": db.query("SELECT e.*, f.location_name FROM export_jobs e JOIN final_videos f "
                                   "ON f.id=e.final_video_id WHERE e.kind<>'preview' ORDER BY e.id DESC LIMIT 6"),
        "hardware": hw,
    }


# ---------------------------------------------------------------- perangkat & pengaturan
@router.get("/hardware")
def hardware(refresh: bool = False):
    info = hardware_service.detect(force=refresh)
    info["usage"] = hardware_service.usage()
    return info


@router.get("/settings")
def get_settings():
    values = db.get_settings()
    if values.get("default_final_duration") not in FINAL_DURATIONS:
        values["default_final_duration"] = 15
    return {"values": values, "defaults": DEFAULT_SETTINGS, "data_dir": str(paths.data),
            "exports_dir": values.get("output_dir") or str(paths.exports)}


@router.patch("/settings")
def update_settings(body: SettingsUpdate):
    vals = dict(body.values)
    if "trimmer_profile" in vals and vals["trimmer_profile"] not in ("operational", "reference"):
        raise HTTPException(400, "Profil Trimmer tidak dikenal.")
    if "default_concurrency" in vals:
        if vals["default_concurrency"] not in CONCURRENCY_OPTIONS:
            raise HTTPException(400, "Concurrency harus 1, 2, atau 3.")
        vals["default_concurrency"] = min(3, int(vals["default_concurrency"]))
        # Older clients still submit default_concurrency. Keep their explicit
        # choice aligned with the new global scheduler target unless they send
        # the new key directly.
        if "global_trimmer_concurrency" not in vals:
            vals["global_trimmer_concurrency"] = vals["default_concurrency"]
    if "global_trimmer_concurrency" in vals:
        try:
            global_target = int(vals["global_trimmer_concurrency"])
        except (TypeError, ValueError):
            raise HTTPException(400, "Target worker global harus 1, 2, atau 3.")
        if global_target not in (1, 2, 3):
            raise HTTPException(400, "Target worker global harus 1, 2, atau 3.")
        vals["global_trimmer_concurrency"] = global_target
        vals["default_concurrency"] = global_target  # keep legacy clients and older DB readers aligned
    if "default_final_duration" in vals and vals["default_final_duration"] not in FINAL_DURATIONS:
        raise HTTPException(400, "Durasi tiap video hasil harus kelipatan 5 detik, antara 15 dan 60 detik.")
    if vals.get("output_dir"):
        try:
            Path(vals["output_dir"]).mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise HTTPException(400, f"Folder output tidak dapat dibuat: {e}")
    try:
        return {"values": db.set_settings(vals)}
    except KeyError as e:
        raise HTTPException(400, f"Pengaturan tidak dikenal: {e}")


# ---------------------------------------------------------------- model AI
@router.get("/models")
def models():
    """Fast, read-only model catalogue snapshot; never loads a detector on page navigation."""
    from types import SimpleNamespace
    cfgs = db.query("SELECT * FROM model_configurations ORDER BY id DESC")
    from ..services import ai_service, pretrained_visual_suite, video_temporal_suite
    detector_bootstrap = ai_service.detector_health_snapshot()
    policy = detector_bootstrap.get("production_detector_policy") or {}
    selected_detector = policy.get("selected")
    ready = bool(detector_bootstrap.get("ready"))
    det = SimpleNamespace(
        name=detector_bootstrap.get("model_name") or "RT-DETRv4-S COCO",
        available=ready,
        validated=ready,
        device="cpu" if ready else None,
        runtime=detector_bootstrap.get("active_runtime"),
        runtime_self_tested=ready,
        model_note=detector_bootstrap.get("error") or "Status berasal dari bootstrap cache; halaman katalog tidak memuat model atau menjalankan forward test.",
        model_source="verified local checkpoint" if ready else "local provisioning registry",
        model_license=detector_bootstrap.get("active_license") or "Apache-2.0",
        domain_validated=False,
        drone_specialized=False,
    )
    from ..services.ai_connectors import connector_status
    connectors = connector_status(quick=True)
    visual_status = pretrained_visual_suite.suite_status(quick=True)
    temporal_status = video_temporal_suite.status(quick=True)
    approved_paths = {str((paths.models / "object_detection_nanodet_2022nov.onnx").resolve()),
                      str((paths.models / "object_detection_yolox_2022nov.onnx").resolve()),
                      str((paths.models / "LibreRTDETRv4s.onnx").resolve())}
    for cfg in cfgs:
        if cfg.get("enabled") and cfg.get("path"):
            try: approved_paths.add(str(Path(str(cfg["path"])).expanduser().resolve()))
            except Exception: continue
    onnx_files = [{"name": p.name, "path": str(p), "size_mb": round(p.stat().st_size / 2**20, 1)}
                  for p in sorted(paths.models.glob("*.onnx")) if str(p.resolve()) in approved_paths]
    ollama_vision_ready = bool(connectors.get("ollama", {}).get("available")
        and connectors.get("ollama", {}).get("selected_model_available")
        and connectors.get("ollama", {}).get("selected_model_vision"))
    model_suite = {"backbone_runtime": visual_status.get("backbone_runtime"),
                   "pretrained_visual": visual_status,
                   "backbone_error": visual_status.get("backbone_error"),
                   "video_temporal": temporal_status}
    return {
        "ai_connectors": connectors, "model_suite": model_suite,
        "configurations": cfgs, "legacy_configurations_ignored": 0,
        "model_files": onnx_files, "models_dir": str(paths.models),
        "active_detector": {"name": det.name, "available": det.available, "validated": det.validated,
            "device": getattr(det, "device", None), "runtime": getattr(det, "runtime", None),
            "runtime_self_tested": bool(getattr(det, "runtime_self_tested", False)),
            "model_note": getattr(det, "model_note", None),
            "model_source": getattr(det, "model_source", None),
            "model_license": getattr(det, "model_license", None),
            "domain_validated": bool(getattr(det, "domain_validated", False)),
            "drone_specialized": bool(getattr(det, "drone_specialized", False)),
            "bootstrap": detector_bootstrap,
            "auto_install_on_first_analysis": not det.available},
        "capabilities": [
            {"name": "Ekstraksi & sampling frame (OpenCV)", "status": "aktif", "requires_model": False},
            {"name": "YOLOX-S COCO (OpenCV Zoo · fallback produksi CPU 16 GB)",
             "status": ("aktif" if selected_detector == "opencv_zoo_yolox_s" and (detector_bootstrap.get("yolox_s") or {}).get("ready") else "siap_sebagai_fallback" if (detector_bootstrap.get("yolox_s") or {}).get("ready") else str((detector_bootstrap.get("yolox_s") or {}).get("state") or "installing_background")),
             "requires_model": True, "note": "Fallback otomatis RT-DETRv4-S bila checkpoint utama tidak tersedia atau gagal self-test; SHA-256 dan forward-test diperiksa. COCO general-view, bukan drone-domain validated."},
            {"name": "RT-DETRv4-S COCO primary (ONNX Runtime CPU)",
             "status": ("aktif" if selected_detector == "libre_rtdetrv4_s_coco" and (detector_bootstrap.get("rtdetrv4_s") or {}).get("ready") else "siap_sebagai_fallback" if (detector_bootstrap.get("rtdetrv4_s") or {}).get("ready") else str((detector_bootstrap.get("rtdetrv4_s") or {}).get("state") or "waiting")),
             "requires_model": True, "note": "Detector utama Apache-2.0 pada profil CPU 16 GB; YOLOX-S tetap menjadi fallback tervalidasi."},
            {"name": "Lighting-aware detection preprocessing", "status": "aktif", "requires_model": False,
             "note": "Klasifikasi luminance/kontras siang, mendung/teduh, senja, malam, gelap dan silau; gamma/CLAHE hanya pada salinan inferensi."},
            {"name": "MobileNetV3-Small pretrained visual embeddings",
             "status": "aktif" if visual_status.get("model_available") else str(visual_status.get("state") or "waiting"),
             "requires_model": True, "note": "ImageNet umum untuk embedding/kemiripan visual; bukan classifier khusus drone."},
            {"name": "S3D Kinetics-400 video temporal context",
             "status": "aktif" if temporal_status.get("available") else str(temporal_status.get("state") or "waiting"),
             "requires_model": True, "note": "Konteks gerak umum advisory; tidak menolak footage dan tidak mengaktifkan auto-cut."},
            {"name": "Kualitas footage (ketajaman, eksposur, kestabilan)", "status": "aktif", "requires_model": False},
            {"name": "Deteksi semantik pohon/gedung/halangan", "status": "aktif" if ollama_vision_ready else "perlu model vision lokal",
             "requires_model": True, "note": "Ollama Vision lokal menilai konteks scene/halangan; bukan bounding-box detector."},
        ],
        "dataset": {"feedback_records": db.scalar("SELECT COUNT(*) FROM operator_feedback"), "dataset_dir": str(paths.dataset)},
        "heuristic_mode": not det.available,
        "default_detector": {"name": detector_bootstrap.get("model_name") or "RT-DETRv4-S COCO", "license": "Apache-2.0", "runtime": detector_bootstrap.get("active_runtime") or "ONNX Runtime CPU",
                             "auto_install_on_first_analysis": not det.available, "bootstrap": detector_bootstrap,
                             "fallback_model": "YOLOX-S OpenCV Zoo", "fallback": "OpenCV temporal/visual metrics when both neural checkpoints are unavailable"},
    }



@router.post("/models/pretrained/retry-install")

def retry_pretrained_install():
    """Retry MobileNetV3 and the shared short-path CPU Torch runtime."""
    from ..services import pretrained_visual_suite
    from ..core.uaip.provisioning import retry_item, config as provisioning_config
    from ..core.uaip.orchestrator import get_orchestrator
    orchestrator = None if str(provisioning_config().get("execution_mode") or "").casefold() == "standalone_worker" else get_orchestrator()
    return {'state':'queued',**retry_item(orchestrator,'torch_mobile_s3d')}



@router.post("/models/detector/retry")
def retry_detector_models():
    from ..services import ai_service
    baseline = ai_service.start_detector_bootstrap(force=False)
    health = ai_service.detector_health_snapshot()
    return {"status": "queued_or_ready", "detectors": baseline,
            "rtdetrv4_s": health.get("rtdetrv4_s"),
            "yolox_s": health.get("yolox_s")}


@router.get("/models/temporal-video")

def temporal_video_models():
    from ..services.video_temporal_suite import status
    return status()



@router.post("/models/temporal-video/retry")

def retry_temporal_video_models():
    from ..services.video_temporal_suite import retry_install
    return retry_install()



@router.post("/models/upload")
async def upload_onnx_model(file: UploadFile = File(...)):
    """Simpan model ONNX ke folder aplikasi dan cek apakah OpenCV dapat membacanya.

    Pemeriksaan ini memvalidasi struktur file/parser, bukan akurasi model maupun
    kesesuaian output YOLO. Validasi deteksi tetap harus dilakukan dengan video uji.
    """
    original = Path(file.filename or "model.onnx").name
    if Path(original).suffix.lower() != ".onnx":
        raise HTTPException(400, "Pilih file berformat .onnx.")
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(original).stem).strip("._-")[:72] or "detector"
    paths.models.mkdir(parents=True, exist_ok=True)
    destination = paths.models / f"{safe_stem}_{uuid.uuid4().hex[:8]}.onnx"
    total = 0
    max_bytes = 512 * 1024 * 1024
    try:
        with destination.open("wb") as target:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise HTTPException(413, "Ukuran model melebihi batas 512 MB.")
                target.write(chunk)
        if total < 1024:
            raise HTTPException(400, "File ONNX kosong atau terlalu kecil.")
        try:
            from ..core.uaip.runtime_paths import activate_runtime
            activate_runtime("onnx")
            import onnxruntime as ort
            opt=ort.SessionOptions(); opt.intra_op_num_threads=1; opt.inter_op_num_threads=1
            session=ort.InferenceSession(str(destination),sess_options=opt,providers=["CPUExecutionProvider"])
            output_names=[x.name for x in session.get_outputs()]; parser="onnxruntime"
        except Exception:
            try:
                net=cv2.dnn.readNetFromONNX(str(destination)); output_names=list(net.getUnconnectedOutLayersNames()); parser="opencv"
                if not output_names: raise ValueError()
            except Exception:
                raise HTTPException(422,"ONNX tidak dapat dimuat oleh ONNX Runtime maupun OpenCV DNN.") from None
        return {"name": original, "stored_name": destination.name, "path": str(destination),
                "size_bytes": total, "size_mb": round(total / 2**20, 2),
                "validation": "parser_ok", "parser":parser,"output_layers": output_names,
                "note": "Parser berhasil; forward-test dan evaluasi domain masih diperlukan."}
    except HTTPException:
        destination.unlink(missing_ok=True)
        raise
    except OSError as exc:
        destination.unlink(missing_ok=True)
        raise HTTPException(500, f"Gagal menyimpan model: {exc}") from exc
    finally:
        await file.close()


@router.post("/models/install-default")
def install_default_onnx(license_acknowledged: bool = Body(False, embed=True)):
    """Download, validate, and activate the official lightweight YOLO11n ONNX model.

    OpenCV validation confirms file/parser compatibility, not detection accuracy.
    The user explicitly acknowledges the model's AGPL-3.0 licensing before download.
    """
    if not license_acknowledged:
        raise HTTPException(400, "Setujui dan tinjau lisensi AGPL-3.0 sebelum mengunduh model.")
    model_url = "https://github.com/ultralytics/assets/releases/download/v8.3.0/yolo11n.onnx"
    allowed_hosts = {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}
    paths.models.mkdir(parents=True, exist_ok=True)
    destination = paths.models / "yolo11n.onnx"
    temporary = paths.models / f".yolo11n_{uuid.uuid4().hex}.download"
    total = 0
    max_bytes = 512 * 1024 * 1024
    try:
        request = urllib.request.Request(model_url, headers={"User-Agent": "DroneVideoPlatform/2.3"})
        with urllib.request.urlopen(request, timeout=90) as response, temporary.open("wb") as target:
            final_host = (urllib.parse.urlparse(response.geturl()).hostname or "").lower()
            if final_host not in allowed_hosts:
                raise HTTPException(502, f"Host unduhan model tidak diizinkan: {final_host}")
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise HTTPException(413, "Ukuran model melebihi batas 512 MB.")
                target.write(chunk)
        if total < 1024:
            raise HTTPException(502, "Unduhan model kosong atau terlalu kecil.")
        try:
            net = cv2.dnn.readNetFromONNX(str(temporary))
            outputs = net.getUnconnectedOutLayersNames()
            if not outputs:
                raise ValueError("Model tidak memiliki output layer.")
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(422, f"File model tidak lolos pemeriksaan OpenCV: {exc}") from exc
        os.replace(temporary, destination)
        db.execute("UPDATE model_configurations SET enabled=0 WHERE kind='detector'")
        model_id = db.insert("model_configurations", {
            "kind": "detector", "name": "YOLO11n COCO (unduhan resmi)", "path": str(destination),
            "enabled": 1, "params_json": {"conf": 0.30, "class_names": [],
                "slice_small_objects": True, "slice_size": 960, "max_tiles": 8,
                "input_size": 640, "runtime": "opencv"},
            "validated": 0, "created_at": db.now_iso(),
        })
        return {"model": db.get("model_configurations", model_id), "path": str(destination),
                "size_bytes": total, "size_mb": round(total / 2**20, 2),
                "validation": "opencv_parser_ok", "output_layers": list(outputs),
                "license": "AGPL-3.0",
                "note": "Model terpasang dan aktif. Akurasi, kualitas deteksi drone, dan kecocokan format output harus diuji dengan footage Anda; kelas pohon/gedung/kabel tidak termasuk COCO."}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Gagal mengunduh model ONNX resmi: {exc}") from exc
    finally:
        temporary.unlink(missing_ok=True)


def _model_preflight(path, params):
    from ..services.ai_service import YoloOnnxDetector
    import numpy as np
    p=dict(params or {}); names=p.get("class_names") or []
    if not isinstance(names,list) or len(names)>1000 or any(not isinstance(n,str) or not n.strip() for n in names) or len(set(n.strip().casefold() for n in names))!=len(names):
        raise HTTPException(422,"Daftar kelas harus unik dan mengikuti urutan ID checkpoint.")
    try:
        size=int(p.get("input_size",640)); conf=float(p.get("conf",.30))
        runtime=p.get("runtime","auto"); layout=p.get("output_layout","raw_xywh"); prep=p.get("preprocessing","stretch")
        if not 320<=size<=1280 or size%32 or not .05<=conf<=.95 or runtime not in {"auto","onnxruntime","opencv"}: raise ValueError()
        if p.get("selection","ensemble") not in {"primary","ensemble"}: raise ValueError()
        detector=YoloOnnxDetector(path,False,conf=conf,input_size=size,class_names=names,runtime=runtime,output_layout=layout,preprocessing=prep,slice_small_objects=False)
        detector._predict_patch(np.full((size,size,3),114,dtype=np.uint8))
        return {"runtime_self_tested":True,"runtime":detector.runtime,"input_size":size,"class_metadata_verified":bool(getattr(detector,"class_metadata_verified",False))}
    except Exception:
        raise HTTPException(422,"Forward-test ONNX gagal. Periksa runtime, resolusi input, urutan/jumlah kelas, preprocessing dan decoder; konfigurasi aktif tidak diubah.") from None

@router.post("/models")
def add_model(body: ModelConfigCreate):
    if not os.path.isfile(body.path) or not body.path.lower().endswith(".onnx"):
        raise HTTPException(400, "File ONNX tidak ditemukan.")
    params=dict(body.params or {})
    if body.kind=="detector":
        tested=_model_preflight(body.path,params)
        params["technical_preflight"]=tested
    with db.transaction():
        if body.enabled: db.execute("UPDATE model_configurations SET enabled=0 WHERE kind=?",(body.kind,))
        mid=db.insert("model_configurations",{"kind":body.kind,"name":body.name,"path":body.path,"enabled":int(body.enabled),"params_json":params,"validated":int(body.validated),"created_at":db.now_iso()})
    return db.get("model_configurations",mid)

@router.patch("/models/{model_id}")
def update_model(model_id: int, body: ModelConfigUpdate):
    m=db.get("model_configurations",model_id)
    if not m: raise HTTPException(404,"Model tidak ditemukan")
    upd={k:v for k,v in dump(body).items() if v is not None}
    if m["kind"]=="detector" and (upd.get("enabled") or "params" in upd):
        params=dict(upd.get("params",m.get("params")) or {})
        params["technical_preflight"]=_model_preflight(m["path"],params)
        upd["params"]=params
    with db.transaction():
        if upd.get("enabled"): db.execute("UPDATE model_configurations SET enabled=0 WHERE kind=?",(m["kind"],))
        if "params" in upd: upd["params_json"]=upd.pop("params")
        db.update("model_configurations",model_id,upd)
    return db.get("model_configurations",model_id)


@router.post("/dataset/export")
def export_dataset():
    """Ekspor koreksi operator sebagai dataset berlabel (JSONL) untuk pelatihan model."""
    rows = db.query("SELECT * FROM operator_feedback ORDER BY id")
    paths.dataset.mkdir(parents=True, exist_ok=True)
    out = paths.dataset / f"operator_feedback_{db.now_iso().replace(':', '').replace('-', '')}.jsonl"
    with open(out, "w", encoding="utf-8") as fh:
        for r in rows:
            v = db.get("source_videos", r["video_id"]) if r.get("video_id") else None
            r["video_path"] = v["path"] if v else None
            r["video_filename"] = v["filename"] if v else None
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    return {"file": str(out), "records": len(rows)}


@router.post("/open-folder")
def open_folder(body: dict):
    target = body.get("path") or str(paths.exports)
    p = Path(target)
    if p.is_file():
        p = p.parent
    if not p.exists():
        raise HTTPException(404, "Folder tidak ditemukan")
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(p))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p)])
    except Exception as e:  # noqa: BLE001
        return {"opened": False, "path": str(p), "error": str(e)}
    return {"opened": True, "path": str(p)}
