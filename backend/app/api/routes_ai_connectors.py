"""Konektor AI lokal/opensource. Tidak mengirim footage ke layanan cloud."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..services import ai_connectors

router = APIRouter(prefix="/api/ai/connectors", tags=["Konektor AI Gratis Lokal"])


class ConnectorSettings(BaseModel):
    mode: str = Field(default="auto", pattern="^(auto|local_only)$")
    ollama_enabled: bool = False
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = Field(default="moondream:latest", max_length=120)
    ollama_timeout_seconds: int = Field(default=75, ge=5, le=240)
    max_semantic_frames: int = Field(default=0, ge=0, le=1500)
    jpeg_quality: int = Field(default=78, ge=55, le=92)



@router.get("")
def status():
    return ai_connectors.connector_status(quick=True)


@router.put("/settings")
def update_settings(body: ConnectorSettings):
    try:
        cfg = ai_connectors.save_config(body.model_dump())
        return {"saved": True, "config": cfg, "status": ai_connectors.connector_status()}
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc))


@router.post("/repair")
def repair_connector():
    result = ai_connectors.repair_ollama_config(enable=True)
    if result.get("ok"):
        return result
    return result


@router.get("/models")
def list_local_vision_models():
    status = ai_connectors.ollama_status(ai_connectors.get_config(), quick=True)
    return {"available": status.get("available", False), "models": status.get("models", []),
            "vision_models": status.get("vision_models", []), "recommended_model": status.get("recommended_model"),
            "error": status.get("error")}


@router.post("/test")
def test_connector():
    cfg = ai_connectors.get_config()
    status = ai_connectors.ollama_status(cfg)
    if not cfg.get("ollama_enabled"):
        return {"ok": False, "message": "Ollama belum diaktifkan pada pengaturan konektor.", "ollama": status}
    if not cfg.get("ollama_model"):
        return {"ok": False, "message": "Isi nama model vision lokal terlebih dahulu.", "ollama": status}
    selected = status.get("selected_model_available", False)
    vision = bool(status.get("selected_model_vision"))
    if not status.get("available"):
        message = f"Server Ollama belum merespons. Periksa alamat {cfg.get('ollama_base_url')} dan pastikan Ollama berjalan."
    elif not selected:
        if status.get("vision_models"):
            message = "Model yang dipilih tidak cocok dengan tag Ollama yang terpasang. Tekan ‘Deteksi & pilih model otomatis’ untuk memperbaiki nama model."
        else:
            message = "Ollama merespons, tetapi belum ditemukan model yang mendukung gambar. Model teks saja tidak dapat memproses frame. Jalankan: ollama pull moondream:latest"
    elif not vision:
        message = "Model ditemukan, tetapi tidak terdeteksi memiliki kemampuan vision. Pilih model vision seperti Qwen2.5-VL atau LLaVA."
    else:
        message = "Konektor vision lokal siap digunakan."
    return {"ok": bool(status.get("available") and selected and vision), "message": message,
            "ollama": status}


