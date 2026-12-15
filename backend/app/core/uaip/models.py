from __future__ import annotations
import json
from pathlib import Path
from typing import Any
from . import store

CATALOG_PATH = Path(__file__).with_name("model_catalog.json")
RETIRED_MODEL_IDS = frozenset({"rf_detr_small", "rf_detr_nano", "rf_detr_medium_large", "rf_detr_seg", "depth_anything_v2_small", "dinov2_small", "dinov2_vits14", "pidnet_s", "ddrnet", "places365_resnet18"})


def catalog() -> dict:
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def _verified_manifest_entries() -> dict[str, dict]:
    """Read the existing app's pinned model manifest without inventing hashes."""
    candidates = [Path(__file__).resolve().parents[4] / "config" / "ai_model_manifest.json"]
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        entries = data.get("models", []) if isinstance(data, dict) else []
        if not isinstance(entries, list):
            continue
        by_url = {}
        for entry in entries:
            if isinstance(entry, dict):
                url = entry.get("download_url") or entry.get("model_url") or entry.get("checkpoint_url")
                if url:
                    normalized = dict(entry)
                    normalized["sha256"] = entry.get("sha256") or entry.get("checkpoint_sha256")
                    by_url[str(url)] = normalized
        return by_url
    return {}


def synchronize_catalog() -> int:
    store.init_db()
    items = catalog().get("models", [])
    manifest = _verified_manifest_entries()
    with store.connect() as con:
        for item in items:
            previous = con.execute("SELECT metadata_json FROM uaip_models WHERE model_id=?", (item["model_id"],)).fetchone()
            metadata = {**item, **(store.json_load(previous["metadata_json"], {}) if previous else {})}
            pinned = manifest.get(str(item.get("source_url") or ""), {})
            pinned_sha = pinned.get("sha256") if isinstance(pinned, dict) else None
            checkpoint_license = item.get("checkpoint_license") or (pinned.get("checkpoint_license") if pinned else None)
            con.execute("""INSERT INTO uaip_models(model_id,name,family,role,version,runtime,status,code_license,
                checkpoint_license,source_url,sha256,local_path,metadata_json,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(model_id) DO UPDATE SET
                name=excluded.name,family=excluded.family,role=excluded.role,runtime=excluded.runtime,
                code_license=excluded.code_license,
                source_url=COALESCE(uaip_models.source_url,excluded.source_url),
                sha256=COALESCE(uaip_models.sha256,excluded.sha256),
                checkpoint_license=COALESCE(uaip_models.checkpoint_license,excluded.checkpoint_license),
                metadata_json=excluded.metadata_json,updated_at=excluded.updated_at""",
                (item["model_id"], item["name"], item["family"], item["role"], "catalog",
                 item.get("runtime"), item.get("status", "catalogued"), item.get("code_license"),
                 checkpoint_license, item.get("source_url"), pinned_sha, None,
                 store.json_dump(metadata), store.now()))
    return len(items)


def list_models() -> list[dict[str, Any]]:
    synchronize_catalog()
    with store.connect() as con:
        rows = con.execute("SELECT * FROM uaip_models ORDER BY family,name").fetchall()
    result=[]
    for row in rows:
        if row["model_id"] in RETIRED_MODEL_IDS:
            continue
        result.append({"model_id":row["model_id"],"name":row["name"],"family":row["family"],"role":row["role"],
          "version":row["version"],"runtime":row["runtime"],"status":row["status"],"code_license":row["code_license"],
          "checkpoint_license":row["checkpoint_license"],"source_url":row["source_url"],"sha256":row["sha256"],
          "local_path":row["local_path"],"metadata":store.json_load(row["metadata_json"])})
    return result


def get_model(model_id: str) -> dict | None:
    return next((x for x in list_models() if x["model_id"] == model_id), None)


def update_model_state(model_id: str, status: str, *, local_path: str | None = None,
                       sha256: str | None = None, metadata: dict | None = None) -> dict:
    allowed = {"catalogued", "downloading", "installed", "validated", "production_ready", "quarantined", "license_review", "failed", "managed_by_bootstrap"}
    if status not in allowed: raise ValueError("Status model tidak valid.")
    current = get_model(model_id)
    if not current: raise KeyError(model_id)
    with store.connect() as con:
        con.execute("UPDATE uaip_models SET status=?,local_path=COALESCE(?,local_path),sha256=COALESCE(?,sha256),metadata_json=?,updated_at=? WHERE model_id=?",
                    (status, local_path, sha256, store.json_dump({**current["metadata"], **(metadata or {})}), store.now(), model_id))
    return get_model(model_id)


def installation_preflight(model_id: str) -> dict:
    item = get_model(model_id)
    if not item: raise KeyError(model_id)
    meta = item["metadata"]
    reasons=[]
    if not meta.get("source_url"): reasons.append("Belum ada sumber unduhan publik yang dipatok.")
    if not item.get("sha256"): reasons.append("SHA-256 checkpoint belum dipatok.")
    cp = (item.get("checkpoint_license") or "").casefold()
    if any(x in cp for x in ("unverified", "unknown", "review required", "verify exact", "not verified")):
        reasons.append("Lisensi checkpoint/dataset belum lolos verifikasi spesifik artefak.")
    if meta.get("requires_login") or meta.get("requires_api_key"):
        reasons.append("Model memerlukan autentikasi; tidak akan dilakukan bypass.")
    if not meta.get("auto_install"):
        reasons.append("Model ini terdaftar sebagai kandidat; belum disetujui untuk unduhan otomatis.")
    return {"model_id": model_id, "eligible": not reasons, "reasons": reasons,
            "action": "download_and_validate" if not reasons else "retain_catalogue_and_use_compatible_fallback"}
