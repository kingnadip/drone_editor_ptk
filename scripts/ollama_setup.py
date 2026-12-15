"""Detect and auto-select an already installed Ollama vision model.

Uses only Python's standard library; never downloads a model. Model pulls remain
an explicit one-time choice because they may consume several GB of storage/RAM.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_ROOT = Path(os.environ.get("DVP_DATA_DIR") or os.environ.get("ADT_DATA_DIR") or (ROOT / "data"))
CONFIG = DATA_ROOT / "models" / "ai_connectors.json"
BASE = "http://127.0.0.1:11434"


def request(path: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data,
        headers={"Accept": "application/json", **({"Content-Type": "application/json"} if data else {})})
    with urllib.request.urlopen(req, timeout=4) as response:
        return json.loads(response.read(4 * 1024 * 1024).decode("utf-8", "replace"))


def looks_vision(name: str) -> bool:
    import re
    compact = re.sub(r"[^a-z0-9]", "", name.casefold())
    return any(x in compact for x in ("qwen25vl", "qwen2vl", "qwen3vl", "llava", "minicpmv", "gemma3", "moondream", "internvl", "llama32vision", "phi35vision", "granite32vision", "llama4"))


def main() -> int:
    try:
        tags = request("/api/tags")
    except (OSError, ValueError, urllib.error.URLError) as exc:
        print(f"[INFO] Ollama API belum tersedia di {BASE}: {exc}")
        return 3
    models = [str(row.get("name") or row.get("model") or "") for row in tags.get("models", []) if isinstance(row, dict)]
    if not models:
        print("[INFO] Ollama berjalan, tetapi belum ada model yang terpasang.")
        print("       Perintah satu kali: ollama pull moondream:latest")
        return 2
    vision: list[str] = []
    for name in models:
        try:
            detail = request("/api/show", {"model": name})
            capabilities = [str(x).casefold() for x in detail.get("capabilities", [])]
            has_vision = ("vision" in capabilities) or looks_vision(name)
        except Exception:
            has_vision = looks_vision(name)
        if has_vision:
            vision.append(name)
    if not vision:
        print("[INFO] Ollama aktif. Model terpasang: " + ", ".join(models))
        print("[INFO] Tidak ditemukan model vision. Model teks biasa tidak dapat membaca frame gambar.")
        print("       Perintah satu kali bila ingin vision: ollama pull moondream:latest")
        return 2
    preferred = next((x for x in vision if x.split(":")[0].casefold() == "moondream"), next((x for x in vision if x.split(":")[0].casefold() == "qwen2.5vl"), vision[0]))
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    try:
        current = json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}
    except (OSError, ValueError):
        current = {}
    current.update({"ollama_base_url": BASE, "ollama_model": preferred, "ollama_enabled": True})
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CONFIG)
    print(f"[OK] Ollama vision terdeteksi: {preferred}")
    print("[OK] Nama model dan konektor lokal diselaraskan otomatis. Tidak ada model yang diunduh ulang.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
