from __future__ import annotations

"""Persistent, resumable first-run provisioning for UAIP.

The Global Orchestrator runs this as a low-priority background workflow.  The
manifest is declarative; SQLite is the durable source of progress.  A completed
runtime is reused across application restarts and is not reinstalled just because
the application process starts again.
"""

import hashlib
from contextlib import contextmanager
import logging
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import venv
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from . import datasets, models, store
from ..storage_layout import resolve_storage_layout
from ..console_progress import ConsoleDownloadProgress

ROOT_DIR = Path(__file__).resolve().parents[4]
MANIFEST_PATH = ROOT_DIR / "bootstrap" / "uaip_provision_manifest.json"
CONFIG_PATH = ROOT_DIR / "config" / "uaip" / "provisioning.json"
_HANDLER = "uaip.provision_item"
_PROVISION_WORKFLOW = "uaip_first_run_provisioning"
_DOWNLOAD_LOCK = threading.RLock()
_RESOURCE_SUPERVISOR_LOCK = threading.RLock()
_RESOURCE_SUPERVISOR_STOP = threading.Event()
_RESOURCE_SUPERVISOR_THREAD: threading.Thread | None = None
_LOG = logging.getLogger(__name__)


def _read_json(path: Path, fallback: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return fallback


def manifest() -> dict[str, Any]:
    data = _read_json(MANIFEST_PATH, {})
    return data if isinstance(data, dict) else {}


def config() -> dict[str, Any]:
    data = _read_json(CONFIG_PATH, {})
    return data if isinstance(data, dict) else {}


def launch_standalone_worker(*, profile: str | None = None) -> dict[str, Any]:
    """Start the independent provisioning worker without waiting for API/frontend."""
    from ..config import paths
    worker = ROOT_DIR / "scripts" / "ops" / "ai_provision_worker.py"
    if not worker.is_file():
        return {"state": "failed", "error": f"Standalone worker tidak ditemukan: {worker}"}
    control_python = str(Path(os.environ.get("DVP_CONTROL_PYTHON") or sys.executable).expanduser())
    command = [control_python, str(worker)]
    if profile:
        command.extend(["--profile", str(profile)])
    env = os.environ.copy()
    env["DVP_CONTROL_PYTHON"] = control_python
    log_path = Path(paths.logs) / "uaip-standalone-provisioning-launch.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if os.name == "nt":
        flags |= getattr(subprocess, "DETACHED_PROCESS", 0)
        flags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
    try:
        with log_path.open("a", encoding="utf-8", errors="replace") as output:
            output.write(f"\n[LAUNCH] {store.now()} standalone worker request: {command!r}\n")
            output.flush()
            process = subprocess.Popen(command, cwd=str(ROOT_DIR), env=env, stdin=subprocess.DEVNULL,
                                       stdout=output, stderr=subprocess.STDOUT, creationflags=flags)
        return {"state": "requested", "pid": process.pid, "profile": profile or "auto/resume",
                "mode": "standalone_worker", "log": str(log_path)}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"state": "failed", "error": f"{type(exc).__name__}: {exc}", "log": str(log_path)}


_OPERATOR_SELECTION_LOCK = threading.RLock()
_OPERATOR_PROFILES: dict[str, list[str] | None] = {
    "core": ["rtdetrv4_s_primary", "yolox_s_baseline", "onnx_runtime_cpu", "openvino_cpu_runtime"],
    # None means all manifest items, with all normal licence/resource gates retained.
    "full": None,
    # Dynamic manifest selector: all non-AGPL components, including core detector runtimes.
    "all_safe": [],
    "temporal_vision": ["torch_mobile_s3d", "s3d_temporal_checkpoint"],
    "training": ["training_tools"],
    "ocr": ["paddle_ocr_runtime"],
    "local_vision": ["ollama_moondream_vision"],
    "yolo11": ["yolo11n_agpl"],
}


def _operator_preferences_path() -> Path:
    """Persist explicit operator selections outside the release folder."""
    from ..config import paths
    data_root = Path(os.environ.get("ADT_DATA_DIR") or os.environ.get("DVP_DATA_DIR") or paths.data).expanduser()
    return data_root / "uaip" / "operator_provisioning.json"


def _load_operator_preferences() -> dict[str, Any]:
    value = _read_json(_operator_preferences_path(), {})
    if not isinstance(value, dict): value = {}
    enabled = value.get("enabled_item_ids", [])
    profiles = value.get("enabled_profiles", [])
    return {
        "schema_version": 1,
        "enabled_item_ids": sorted({str(x) for x in enabled if isinstance(x, str)}),
        "enabled_profiles": sorted({str(x) for x in profiles if isinstance(x, str)}),
        "license_acknowledgements": value.get("license_acknowledgements", {}) if isinstance(value.get("license_acknowledgements", {}), dict) else {},
        "updated_at": value.get("updated_at"),
    }


def _save_operator_preferences(value: dict[str, Any]) -> None:
    path = _operator_preferences_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def operator_enabled_item_ids() -> set[str]:
    with _OPERATOR_SELECTION_LOCK:
        persisted = set(_load_operator_preferences().get("enabled_item_ids", []))
    configured = config().get("optional_provisioning_enabled", [])
    if isinstance(configured, list): persisted.update(str(x) for x in configured)
    return persisted


def _operator_item_requires_agpl(spec: dict[str, Any]) -> bool:
    license_profile = str(spec.get("license_profile") or "").casefold()
    license_text = str(spec.get("license") or "").casefold()
    return (license_profile == "agpl_compatible"
            or "agpl-3.0" in license_text
            or "agpl 3.0" in license_text)


def operator_profile_item_ids(profile: str, specs: dict[str, dict[str, Any]] | None = None) -> set[str]:
    """Resolve an operator profile against the current manifest.

    ``all_safe`` is dynamic so newly added non-AGPL components are not silently
    omitted from the one-click profile. Both license metadata fields are checked.
    """
    name = str(profile or "").strip().lower()
    if name not in _OPERATOR_PROFILES:
        raise ValueError("Profil provisioning tidak dikenal: " + name)
    current = specs or {
        str(item.get("item_id")): item
        for item in manifest().get("items", [])
        if isinstance(item, dict) and item.get("item_id")
    }
    if name == "all_safe":
        return {str(item_id) for item_id, spec in current.items()
                if not _operator_item_requires_agpl(spec)
                and spec.get("all_safe", True) is not False}
    configured = _OPERATOR_PROFILES[name]
    return set(current) if configured is None else set(configured)


def operator_profile_catalog() -> dict[str, Any]:
    specs = {str(x.get("item_id")): x for x in manifest().get("items", []) if isinstance(x, dict) and x.get("item_id")}
    result = []
    for profile in _OPERATOR_PROFILES:
        selected = sorted(operator_profile_item_ids(profile, specs))
        result.append({"profile": profile, "item_ids": selected,
                       "requires_agpl_acknowledgement": any(_operator_item_requires_agpl(specs.get(x, {})) for x in selected),
                       "titles": [specs[x].get("title", x) for x in selected if x in specs]})
    return {"profiles": result, "operator_enabled_item_ids": sorted(operator_enabled_item_ids()),
            "storage_path": str(_operator_preferences_path())}


def _expand_operator_item_dependencies(item_ids: set[str], specs: dict[str, dict[str, Any]]) -> set[str]:
    expanded = set(item_ids)
    pending = list(item_ids)
    while pending:
        current = pending.pop()
        spec = specs.get(current)
        if not spec:
            raise ValueError(f"Komponen tidak tercantum dalam manifest: {current}")
        required = list(spec.get("requires_items") or ([spec["requires_item"]] if spec.get("requires_item") else []))
        for dependency in required:
            dependency = str(dependency)
            if dependency not in specs:
                raise ValueError(f"Dependensi {dependency} dari {current} tidak tersedia dalam manifest.")
            if dependency not in expanded:
                expanded.add(dependency)
                pending.append(dependency)
    return expanded


def enable_operator_profile(profile: str, *, acknowledge_agpl: bool = False, orchestrator=None) -> dict[str, Any]:
    """Persist an explicit install selection and queue its dependency-ordered DAG.

    This does not weaken resource, network, checksum, platform, or licence gates.
    """
    profile = str(profile or "").strip().lower()
    if profile not in _OPERATOR_PROFILES:
        raise ValueError("Profil provisioning tidak dikenal: " + profile)
    specs = {str(x.get("item_id")): x for x in manifest().get("items", []) if isinstance(x, dict) and x.get("item_id")}
    selected = operator_profile_item_ids(profile, specs)
    missing = selected - set(specs)
    if missing:
        raise ValueError("Item profile tidak ada dalam manifest: " + ", ".join(sorted(missing)))
    expanded = _expand_operator_item_dependencies(selected, specs)
    agpl_items = sorted(x for x in expanded if _operator_item_requires_agpl(specs[x]))
    if agpl_items and not acknowledge_agpl:
        raise PermissionError("Profil memerlukan persetujuan eksplisit atas AGPL-3.0: " + ", ".join(agpl_items))
    if agpl_items and not bool(config().get("allow_agpl_models", False)):
        raise PermissionError("Model AGPL-3.0 diblokir oleh config/uaip/provisioning.json (allow_agpl_models=false).")
    from datetime import datetime, timezone
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _OPERATOR_SELECTION_LOCK:
        prefs = _load_operator_preferences()
        enabled = set(prefs.get("enabled_item_ids", [])) | expanded
        prefs["enabled_item_ids"] = sorted(enabled)
        prefs["enabled_profiles"] = sorted(set(prefs.get("enabled_profiles", [])) | {profile})
        acknowledgements = dict(prefs.get("license_acknowledgements", {}))
        for item_id in agpl_items:
            acknowledgements[item_id] = {"license": "AGPL-3.0", "acknowledged_at": timestamp,
                                         "profile": profile, "explicit_operator_acknowledgement": True}
        prefs["license_acknowledgements"] = acknowledgements
        prefs["updated_at"] = timestamp
        _save_operator_preferences(prefs)
    if str(config().get("execution_mode") or "").casefold() == "standalone_worker":
        job = launch_standalone_worker()
    else:
        job = ensure_provisioning_job(orchestrator, retry_failed=True, include_item_ids=expanded)
    status = provisioning_status()
    by_id = {x["item_id"]: x for x in status.get("items", [])}
    selected_states = {item_id: by_id.get(item_id, {}).get("state", "not_registered") for item_id in sorted(expanded)}
    return {"state": ("worker_started" if isinstance(job, dict) and job.get("state") == "requested" else "worker_start_failed") if str(config().get("execution_mode") or "").casefold() == "standalone_worker" else "scheduled" if job else "deferred_or_already_ready", "profile": profile,
            "selected_item_ids": sorted(selected), "dependency_item_ids": sorted(expanded - selected),
            "agpl_acknowledged_item_ids": agpl_items, "job": job,
            "item_states": selected_states, "provisioning": status,
            "note": "Pekerjaan berjalan melalui satu DAG persisten. Resource/network/license gate tetap aktif; item yang belum memenuhi syarat akan ditunda dan dicoba kembali."}


def runtime_root() -> Path:
    return resolve_storage_layout().ai_runtime


def cache_root() -> Path:
    return resolve_storage_layout().ai_cache


def model_root() -> Path:
    from ..config import paths
    return Path(paths.models)


def dataset_root() -> Path:
    from ..config import paths
    return Path(paths.dataset)


def _env_python(env_path: Path) -> Path:
    return env_path / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _disk_free(path: Path) -> int:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free


def _record_event(item_id: str, event_type: str, message: str, detail: dict[str, Any] | None = None) -> None:
    with store.connect() as con:
        con.execute("INSERT INTO uaip_provisioning_events(item_id,event_type,message,detail_json,created_at) VALUES(?,?,?,?,?)",
                    (item_id, event_type, message[:1000], store.json_dump(detail or {}), store.now()))


def _upsert_item(item: dict[str, Any]) -> None:
    item_id = str(item["item_id"])
    with store.connect() as con:
        row = con.execute("SELECT item_id,title,kind,manifest_json FROM uaip_provisioning_items WHERE item_id=?", (item_id,)).fetchone()
        if row:
            fields = (item.get("title", item_id), item.get("kind", "unknown"), store.json_dump(item))
            if fields != (row["title"], row["kind"], row["manifest_json"]):
                con.execute("UPDATE uaip_provisioning_items SET title=?,kind=?,manifest_json=? WHERE item_id=?", (*fields,item_id))
        else:
            ts = store.now()
            con.execute("""INSERT INTO uaip_provisioning_items
                (item_id,title,kind,state,phase,progress,manifest_json,created_at,updated_at)
                VALUES(?,?,?,'pending','queued',0,?,?,?)""",
                (item_id, item.get("title", item_id), item.get("kind", "unknown"), store.json_dump(item), ts, ts))


def manifest_revision() -> str:
    data = manifest()
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def sync_manifest() -> int:
    """Register an immutable manifest snapshot, then reconcile runtime rows.

    Provisioning state (attempt/progress/error/path) is stored separately and is
    never used to rewrite the historical manifest snapshot. Re-running this on
    restart/retry is idempotent for an identical manifest hash.
    """
    store.init_db()
    data = manifest()
    items = data.get("items", [])
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    revision = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    version = str(data.get("manifest_version") or "unversioned")
    with store.connect() as con:
        con.execute("INSERT OR IGNORE INTO uaip_manifest_revisions(revision_hash,manifest_version,payload_json,created_at) VALUES(?,?,?,?)",
                    (revision, version, raw, store.now()))
        for item in items:
            if not isinstance(item, dict) or not item.get("item_id"):
                continue
            con.execute("INSERT OR IGNORE INTO uaip_manifest_item_revisions(item_id,revision_hash,payload_json,created_at) VALUES(?,?,?,?)",
                        (str(item["item_id"]), revision, store.json_dump(item), store.now()))
    count = 0
    for item in items:
        if not isinstance(item, dict) or not item.get("item_id"):
            continue
        _upsert_item(item)
        count += 1
    return count


def _update_item(item_id: str, *, state: str | None = None, phase: str | None = None,
                 progress: float | None = None, downloaded_bytes: int | None = None,
                 total_bytes: int | None = None, local_path: str | None = None,
                 sha256: str | None = None, error: str | None = None,
                 result: dict[str, Any] | None = None, increment_attempt: bool = False,
                 finished: bool = False) -> None:
    fields: list[str] = ["updated_at=?"]
    values: list[Any] = [store.now()]
    if state is not None:
        fields.append("state=?"); values.append(state)
    if phase is not None:
        fields.append("phase=?"); values.append(phase)
    if progress is not None:
        fields.append("progress=?"); values.append(max(0.0, min(100.0, float(progress))))
    if downloaded_bytes is not None:
        fields.append("downloaded_bytes=?"); values.append(max(0, int(downloaded_bytes)))
    if total_bytes is not None:
        fields.append("total_bytes=?"); values.append(max(0, int(total_bytes)))
    if local_path is not None:
        fields.append("local_path=?"); values.append(local_path)
    if sha256 is not None:
        fields.append("sha256=?"); values.append(sha256)
    if error is not None:
        fields.append("error=?"); values.append(error[:1600])
    elif state in {"running", "ready", "pending"}:
        fields.append("error=NULL")
    if result is not None:
        fields.append("result_json=?"); values.append(store.json_dump(result))
    if increment_attempt:
        fields.append("attempt=attempt+1")
    if state == "running" and increment_attempt:
        fields.append("started_at=?"); values.append(store.now())
        fields.append("finished_at=NULL")
    if finished:
        fields.append("finished_at=?"); values.append(store.now())
    values.append(item_id)
    with store.connect() as con:
        con.execute(f"UPDATE uaip_provisioning_items SET {','.join(fields)} WHERE item_id=?", values)


def list_items(*, sync: bool = True, readonly: bool = False) -> list[dict[str, Any]]:
    if sync:
        sync_manifest()
    try:
        with store.connect(readonly=readonly) as con:
            rows = con.execute("SELECT * FROM uaip_provisioning_items ORDER BY created_at,item_id").fetchall()
    except sqlite3.OperationalError as exc:
        # A read-only status request against an older/empty ledger must not
        # create or migrate schema just to render an empty status panel.
        if readonly and "no such table" in str(exc).casefold():
            return []
        raise
    active_ids = {i["item_id"] for i in manifest().get("items", [])}
    return [{"item_id": r["item_id"], "title": r["title"], "kind": r["kind"], "state": r["state"],
             "phase": r["phase"], "progress": r["progress"], "downloaded_bytes": r["downloaded_bytes"],
             "total_bytes": r["total_bytes"], "local_path": r["local_path"], "sha256": r["sha256"],
             "attempt": r["attempt"], "error": r["error"], "result": store.json_load(r["result_json"]),
             "manifest": store.json_load(r["manifest_json"]), "updated_at": r["updated_at"],
             "started_at": r["started_at"], "finished_at": r["finished_at"]} for r in rows if r["item_id"] in active_ids]


def _admission_status(*, include_capacity: bool = True):
    from .admission import admission_status
    return admission_status(include_capacity=include_capacity)


def _resource_retry_delay(row):
    settings=config()
    item_id=str(row.get("item_id") or "")
    phase=str(row.get("phase") or "")
    # OCR/Vision assets may move from the 70% checkpoint to the generic
    # waiting_for_resource_headroom phase after a failed admission attempt.
    # Keep both phases on the short retry lane; the full runtime RAM/CPU/disk
    # gates are re-evaluated every time and are never bypassed.
    if item_id in {"paddle_ocr_runtime", "ollama_moondream_vision"}:
        return min(max(60, int(settings.get("asset_validation_retry_seconds", 60))), 120)
    if phase == "assets_cached_waiting_validation":
        return min(max(60, int(settings.get("asset_validation_retry_seconds", 60))), 300)
    if phase in {"waiting_for_production_slot", "yielded_to_resource_guard"}:
        return max(30,int(settings.get("production_slot_retry_seconds",60)))
    return max(60,int(settings.get("deferred_resource_retry_seconds",300)))


# Preserve all capabilities and caches; avoid provisioning duplicate/advisory stacks by default.
CORE_PRODUCTION_ITEMS={"yolox_s_baseline","onnx_runtime_cpu","openvino_cpu_runtime"}
LIGHT_OPTIONAL={
 "classical_ml_runtime":"NumPy/OpenCV dan SQLite untuk statistik produksi",
 "training_tools":"training on-demand, bukan inferensi rutin",
 "yolo11_runtime":"YOLOX-S existing", "yolo11n_agpl":"YOLOX-S existing",
 "s3d_temporal_checkpoint":"tracking, motion dan temporal evidence Trimmer",
 "coco_val2017_dataset":"evaluasi/training on-demand; anotasi saja tidak menambah kualitas produksi",
}

def _light_policy(item,settings):
    ident=item.get('item_id')
    explicitly_enabled = ident in operator_enabled_item_ids()
    configured_enabled = ident in settings.get('optional_provisioning_enabled',[])
    if settings.get('lightweight_production_profile',False) and ident in LIGHT_OPTIONAL and not (explicitly_enabled or configured_enabled):
        return ('skipped','optional_lightweight_policy','Opsional; '+LIGHT_OPTIONAL[ident]+'. Pilih profil melalui SETUP_AI_STACK.bat untuk mengaktifkannya secara persisten.')
    return None

def _policy_block(item):
    """Pure policy preflight, independent of resource admission."""
    settings=config()
    if item.get("legacy_excluded") and settings.get("restricted_datasets_retired",False):
        return "skipped","retired_dataset_policy","Dataset dibatasi lisensi; diganti dataset CC BY 4.0. File lama dipertahankan."
    if item.get("license_profile")=="agpl_compatible" and not settings.get("allow_agpl_models",False):
        return "blocked_license","agpl_profile_not_enabled","Profil AGPL belum diaktifkan."
    light=_light_policy(item,settings)
    if light:return light
    if item.get("requires_windows") and os.name!="nt":
        return "blocked_platform","unsupported_platform","Komponen ini hanya didukung pada Windows."
    if settings.get("offline_mode",False) and item.get("requires_network",True):
        return "deferred_offline","waiting_for_network_enabled","Offline mode aktif; instalasi baru ditunda."
    return None


def _unready_dependencies(item):
    required=list(item.get("requires_items") or ([item["requires_item"]] if item.get("requires_item") else []))
    if not required: return []
    with store.connect() as con:
        states={r["item_id"]:r["state"] for r in con.execute("SELECT item_id,state FROM uaip_provisioning_items")}
    return [key for key in required if states.get(key)!="ready"]


def _manifest_history_count(*, readonly: bool = False) -> int:
    try:
        with store.connect(readonly=readonly) as con:
            row = con.execute("SELECT COUNT(*) AS n FROM uaip_manifest_revisions").fetchone()
            return int(row["n"] or 0)
    except Exception:
        return 0

def provisioning_status(*, read_only: bool = False) -> dict[str, Any]:
    """Return provisioning status; read_only avoids manifest sync and DB writes."""
    all_items = list_items(sync=False, readonly=True) if read_only else list_items()
    # Historical/disabled geographic entries are not required for initial preparation.
    retired = [x for x in all_items if x.get('manifest',{}).get('legacy_excluded') and config().get('restricted_datasets_retired')]
    excluded = {x['item_id'] for x in retired}
    items = [x for x in all_items if x.get('item_id') not in excluded]
    for x in items:
        x['assets_prepared'] = x['state']=='ready' or (bool(x.get('manifest',{}).get('asset_stage')) and _asset_prepared(x['manifest']))
    states: dict[str, int] = {}
    for item in items:
        states[item["state"]] = states.get(item["state"], 0) + 1
    finished_states = {"ready", "degraded", "blocked_license", "blocked_platform", "deferred_resource", "deferred_offline", "skipped"}
    complete = sum(1 for x in items if x["state"] in finished_states)
    ready_count = states.get("ready", 0)
    total = len(items)
    active = next((x for x in items if x["state"] == "running"), None)
    overall_progress = round(100.0 * ready_count / max(1, total), 1)
    jobs = []
    try:
        with store.connect(readonly=read_only) as con:
            jobs = [dict(row) for row in con.execute("SELECT job_id,workflow_id,status,created_at,updated_at FROM uaip_jobs WHERE workflow_id=? ORDER BY created_at DESC LIMIT 3", (_PROVISION_WORKFLOW,))]
    except Exception:
        pass
    operator_prefs = _load_operator_preferences()
    operator_enabled = set(operator_prefs.get("enabled_item_ids", []))
    for item in items:
        item["operator_enabled"] = item.get("item_id") in operator_enabled
    settings = config()
    worker_status_path = Path(os.environ.get("DVP_LOG_DIR") or (resolve_storage_layout().logs)) / "uaip-standalone-provisioning.json"
    worker_status = _read_json(worker_status_path, {})
    return {"workflow_id": _PROVISION_WORKFLOW, "enabled": bool(settings.get("automatic_provisioning", True)),
            "execution_mode": str(settings.get("execution_mode") or "api_orchestrator"),
            "auto_start_profile": str(settings.get("auto_start_profile") or "all_safe"),
            "worker_status_path": str(worker_status_path), "worker": worker_status,
            "operator_enabled_item_ids": sorted(operator_enabled), "operator_enabled_profiles": operator_prefs.get("enabled_profiles", []),
            "operator_preferences_path": str(_operator_preferences_path()),
            "progress": overall_progress, "ready": ready_count, "assets_prepared": sum(bool(x.get("assets_prepared")) for x in items), "excluded_items": retired, "excluded_count":len(excluded), "baseline_ready": sum(x["state"]=="ready" and x.get("item_id") in CORE_PRODUCTION_ITEMS for x in items), "baseline_total": len(CORE_PRODUCTION_ITEMS), "optional_count": sum(x.get("phase")=="optional_lightweight_policy" for x in items), "completed_or_deferred": complete,
            "pending": sum(states.get(k,0) for k in ("pending","interrupted")), "total": total, "by_state": states,
            "waiting_total": sum(states.get(k,0) for k in ("pending","interrupted","deferred_resource","deferred_offline")),
            "admission": _admission_status(include_capacity=not read_only), "resource_retry_seconds": _resource_retry_delay({"phase":"waiting_for_production_slot"}),
            "active_item": active, "items": items, "jobs": jobs[:3],
            "runtime_root": str(runtime_root()), "cache_root": str(cache_root()),
            "manifest_revision": manifest_revision(),
            "manifest_history_count": _manifest_history_count(readonly=read_only),
            "note": "Definisi manifest tersimpan sebagai snapshot content-addressed; status provisioning dan retry tersimpan terpisah dan tidak mengubah snapshot."}


def _application_data_environment(env: dict[str, str] | None = None) -> dict[str, str]:
    """Point child scripts at the exact data directory selected by the application."""
    child_env = dict(env or _clean_environment())
    from ..config import paths
    child_env["DVP_DATA_DIR"] = str(Path(paths.data).resolve())
    return child_env


def _clean_environment() -> dict[str, str]:
    env = os.environ.copy()
    # Never inherit vendor credentials into unattended public-model downloads.
    for name in ("HF_TOKEN", "HUGGINGFACE_HUB_TOKEN", "KAGGLE_USERNAME", "KAGGLE_KEY", "ROBOFLOW_API_KEY", "DVP_TELEGRAM_TOKEN", "DVP_TELEGRAM_CHAT_ID"):
        env.pop(name, None)
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PIP_NO_INPUT"] = "1"
    for key in ("OMP_NUM_THREADS","MKL_NUM_THREADS","OPENBLAS_NUM_THREADS","NUMEXPR_NUM_THREADS"):
        env[key]="2"
    env["HF_HUB_DISABLE_TELEMETRY"] = "1"
    env["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"
    return env


def _lower_process_priority(process: subprocess.Popen) -> None:
    """Best-effort background priority for package installers on desktop PCs."""
    try:
        if os.name == "nt":
            import ctypes
            # BELOW_NORMAL_PRIORITY_CLASS; do not alter the priority of the parent app.
            ctypes.windll.kernel32.SetPriorityClass(int(process._handle), 0x00004000)
        elif hasattr(os, "setpriority") and hasattr(os, "PRIO_PROCESS"):
            os.setpriority(os.PRIO_PROCESS, int(process.pid), 10)
    except Exception:
        # Lack of permission or an unsupported platform must not abort provisioning.
        pass


class ResourceDeferred(RuntimeError):
    pass


def _stop_owned_process(process):
    # Only this installer tree; never terminate unrelated Windows processes.
    try:
        import psutil
        children=psutil.Process(process.pid).children(recursive=True)
        for child in reversed(children):
            try: child.kill()
            except psutil.Error: pass
    except Exception: pass
    if process.poll() is None: process.kill()
    try: process.wait(timeout=10)
    except subprocess.TimeoutExpired: pass


def _run_process(command: list[str], *, item_id: str, cwd: Path | None = None,
                 env: dict[str, str] | None = None, timeout: int = 6 * 60 * 60,
                 progress: float = 10.0, log_name: str | None = None) -> dict[str, Any]:
    """Run an installer without blocking the watchdog on a silent stdout pipe."""
    from ..config import paths
    import queue
    Path(paths.logs).mkdir(parents=True, exist_ok=True)
    log_path = Path(paths.logs) / (log_name or f"uaip-provision-{item_id}.log")
    started = time.monotonic()
    line_queue: queue.Queue[bytes | None] = queue.Queue(maxsize=256)
    with log_path.open("a", encoding="utf-8", errors="replace") as log_stream:
        log_stream.write("\n\n=== " + time.strftime("%Y-%m-%d %H:%M:%S") + " ===\n")
        log_stream.write("COMMAND: " + subprocess.list2cmdline(command) + "\n")
        log_stream.flush()
        process = subprocess.Popen(command, cwd=str(cwd) if cwd else str(ROOT_DIR),
                                   env=env or _clean_environment(), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=False,
                                   bufsize=0,
                                   creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0)
                                                  | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)))
        _lower_process_priority(process)
        assert process.stdout is not None
        abort_reader=threading.Event()

        def pump_output() -> None:
            try:
                # Read raw chunks so tqdm carriage returns remain carriage returns
                # when forwarded to CMD; text-mode readline would turn them into
                # separate newline records and destroy the live one-line progress bar.
                while True:
                    chunk = process.stdout.read(8192)
                    if not chunk:
                        break
                    while True:
                        try: line_queue.put(chunk,timeout=.5); break
                        except queue.Full:
                            if abort_reader.is_set(): return
            finally:
                while not abort_reader.is_set():
                    try: line_queue.put(None,timeout=.5);break
                    except queue.Full: continue

        reader = threading.Thread(target=pump_output, name=f"uaip-log-{item_id}", daemon=True)
        reader.start()
        last_update = 0.0
        sentinel_seen = False
        last_guard=0.; low_count=0; production_since=None
        while process.poll() is None or not sentinel_seen:
            elapsed = time.monotonic() - started
            if process.poll() is None and elapsed-last_guard>=5:
                last_guard=elapsed
                from .resources import resource_snapshot
                from .admission import production_waiting, shutdown_requested
                snap=resource_snapshot(force=True); available=snap['summary']['available_ram_gb']
                low_count=low_count+1 if available<1.5 else 0
                waiting=production_waiting()
                production_since=(production_since if production_since is not None else elapsed) if waiting else None
                over_budget=production_since is not None and elapsed-production_since>=300
                if shutdown_requested() or low_count>=2 or over_budget:
                    abort_reader.set(); _stop_owned_process(process); reader.join(timeout=2)
                    raise ResourceDeferred('Installer ditunda: RAM kritis atau produksi menunggu; artefak valid dan unduhan parsial dipertahankan.')
            if elapsed > timeout:
                abort_reader.set(); _stop_owned_process(process); reader.join(timeout=2)
                raise TimeoutError(f"Proses melewati batas {timeout // 60} menit. Log: {log_path}")
            try:
                line = line_queue.get(timeout=0.25)
            except queue.Empty:
                line = ""
            if line is None:
                sentinel_seen = True
            elif line:
                decoded = line.decode("utf-8", errors="replace")
                log_stream.write(decoded)
                log_stream.flush()
                if os.environ.get("DVP_CLI_PROGRESS", "0") == "1":
                    try:
                        output_buffer = getattr(sys.stdout, "buffer", None)
                        if output_buffer is not None:
                            output_buffer.write(line)
                        else:
                            sys.stdout.write(decoded)
                        sys.stdout.flush()
                    except (OSError, UnicodeError):
                        pass
                if time.monotonic() - last_update > 2.0:
                    _update_item(item_id, progress=progress)
                    last_update = time.monotonic()
            elif process.poll() is not None and sentinel_seen:
                break
            if time.monotonic() - last_update > 5.0 and process.poll() is None:
                # Keep the persisted item heartbeat fresh even when pip/installer
                # emits no output for a long time. Progress does not move without
                # evidence; the UI simply knows the worker is still alive.
                _update_item(item_id, progress=progress)
                last_update = time.monotonic()
        code = process.wait()
        reader.join(timeout=2)
    if code != 0:
        tail = ""
        try:
            with log_path.open("rb") as f:
                f.seek(max(0,log_path.stat().st_size-16384)); tail=f.read().decode("utf-8",errors="replace")
        except OSError: pass
        raise RuntimeError(f"Command gagal (exit {code}). Log: {log_path}\n{tail[-4000:]}")
    return {"exit_code": code, "log_path": str(log_path), "duration_seconds": round(time.monotonic() - started, 2)}


def _shared_torch_site() -> str:
    # Must match pretrained_visual_suite._torch_site_dir exactly.
    return str(resolve_storage_layout().torch_site)


def _runtime_environment(spec: dict[str, Any]) -> dict[str, str]:
    env = _clean_environment()
    if spec.get("use_shared_torch"):
        shared = _shared_torch_site()
        env["DVP_TORCH_SITE"] = shared
        env.pop("PYTHONPATH", None)
    return env


def _probe_environment(python: Path, imports: list[str], env: dict[str, str] | None = None) -> tuple[bool, str | None]:
    code = "import importlib; [importlib.import_module(n) for n in " + repr(imports) + "]"
    try:
        result = subprocess.run([str(python), "-c", code], capture_output=True, text=True,
                                timeout=90, env=env or _clean_environment(), check=False)
        if result.returncode != 0:
            return False, (result.stdout + "\n" + result.stderr)[-1600:]
        return True, None
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _ensure_python_environment(item: dict[str, Any], item_id: str) -> dict[str, Any]:
    spec = item.get("environment") or {}
    runtime_id = str(spec.get("runtime_id") or item_id)
    packages = list(spec.get("packages") or [])
    imports = list(spec.get("imports") or [])
    env_path = runtime_root() / runtime_id
    python = _env_python(env_path)
    marker = env_path / ".uaip-provision-ready.json"
    spec_hash = hashlib.sha256(store.json_dump({"packages": packages, "imports": imports,
                                                 "runtime": spec.get("python", "current"),
                                                 "preinstall": spec.get("preinstall", []),
                                                 "index_url": spec.get("index_url", "https://pypi.org/simple"),
                                                 "extra_index_urls": spec.get("extra_index_urls", []),
                                                 "no_deps_packages": spec.get("no_deps_packages", []),
                                                 "system_site_packages": bool(spec.get("system_site_packages", False)),
                                                 "use_shared_torch": bool(spec.get("use_shared_torch", False)), **({"shared_site_policy": 2} if spec.get("use_shared_torch") else {})}).encode("utf-8")).hexdigest()
    marker_data = _read_json(marker, {})
    if marker_data.get("spec_hash") == spec_hash and python.is_file():
        okay, reason = _probe_environment(python, imports, _runtime_environment(spec))
        if okay:
            _update_item(item_id, state="ready" if item.get("kind")=="python_environment" and not item.get("requires_items") and item_id != "paddle_ocr_runtime" else "running", phase="already_installed", progress=100,
                         local_path=str(env_path), result={"runtime_id": runtime_id, "reused": True,
                         "python": str(python), "packages": packages})
            return {"state": "ready", "reused": True, "path": str(env_path)}
        _record_event(item_id, "environment_repair", "Environment tersimpan tidak lolos import probe; memperbaiki paket secara idempoten.", {"reason": reason})
    env_path.parent.mkdir(parents=True, exist_ok=True)
    cache_root().mkdir(parents=True, exist_ok=True)
    if python.is_file():
        cfg_path = env_path / "pyvenv.cfg"
        cfg_text = cfg_path.read_text(encoding="utf-8", errors="replace") if cfg_path.is_file() else ""
        has_system_site = any(line.strip().lower() == "include-system-site-packages = true" for line in cfg_text.splitlines())
        wants_system_site = bool(spec.get("system_site_packages", False))
        if has_system_site != wants_system_site:
            _record_event(item_id, "environment_rebuild", "Mode system-site-packages berubah; venv dibuat ulang dengan pip cache persisten.",
                          {"previous": has_system_site, "requested": wants_system_site})
            env_path.rename(env_path.with_name(env_path.name+".previous-"+str(time.time_ns())))
            python = _env_python(env_path)
    if not python.is_file():
        _update_item(item_id, phase="creating_virtual_environment", progress=5)
        env_path.mkdir(parents=True, exist_ok=True)
        venv.EnvBuilder(with_pip=True, clear=False, symlinks=False,
                        system_site_packages=bool(spec.get("system_site_packages", False))).create(env_path)
        python = _env_python(env_path)
    if not python.is_file():
        raise RuntimeError(f"Python runtime environment tidak berhasil dibuat: {python}")
    _update_item(item_id, phase="installing_packages", progress=12)
    pip_common = [str(python), "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
                  "--progress-bar", "on", "--retries", "5", "--timeout", "45",
                  "--prefer-binary", "--cache-dir", str(cache_root() / "pip")]
    timeout_seconds = int(spec.get("timeout_seconds", 6 * 60 * 60))
    runtime_env = _runtime_environment(spec)
    if spec.get("use_shared_torch"):
        site_result = subprocess.run([str(python), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], capture_output=True, text=True, check=True, env=_clean_environment())
        site_dir = Path(site_result.stdout.strip())
        (site_dir / "dvp-shared-torch.pth").write_text(_shared_torch_site()+"\n",encoding="utf-8")
        runtime_env.pop("PYTHONPATH", None)
    for preinstall in spec.get("preinstall", []):
        command = list(pip_common)
        if preinstall.get("index_url"):
            command += ["--index-url", str(preinstall["index_url"])]
        command += list(preinstall.get("packages") or [])
        if len(command) > len(pip_common):
            _run_process(command, item_id=item_id, env=runtime_env, progress=18, timeout=timeout_seconds)
    if packages:
        cmd = list(pip_common)
        cmd += ["--index-url", str(spec.get("index_url") or "https://pypi.org/simple")]
        for index_url in spec.get("extra_index_urls", []):
            cmd += ["--extra-index-url", str(index_url)]
        cmd += packages
        _run_process(cmd, item_id=item_id, env=runtime_env, progress=25, timeout=timeout_seconds)
    for package in spec.get("no_deps_packages", []):
        cmd = list(pip_common) + ["--no-deps", "--index-url", str(spec.get("index_url") or "https://pypi.org/simple"), str(package)]
        _run_process(cmd, item_id=item_id, env=runtime_env, progress=65, timeout=timeout_seconds)
    _update_item(item_id, phase="validating_environment", progress=88)
    _run_process([str(python), "-m", "pip", "check"], item_id=item_id, env=runtime_env, progress=90, timeout=300)
    okay, reason = _probe_environment(python, imports, runtime_env)
    if not okay:
        raise RuntimeError("Environment gagal import self-test: " + str(reason))
    installed = subprocess.run([str(python), "-m", "pip", "freeze"], capture_output=True, text=True,
                               timeout=120, env=_clean_environment(), check=False)
    freeze = installed.stdout.splitlines() if installed.returncode == 0 else []
    marker_tmp = marker.with_suffix(".tmp")
    marker_tmp.write_text(json.dumps({"spec_hash": spec_hash, "runtime_id": runtime_id,
        "python": sys.version, "packages_requested": packages, "packages_installed": freeze,
        "validated_at": store.now()}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(marker_tmp, marker)
    _update_item(item_id, state="ready" if item.get("kind")=="python_environment" and not item.get("requires_items") and item_id != "paddle_ocr_runtime" else "running", phase="validated", progress=100, local_path=str(env_path),
                 result={"runtime_id": runtime_id, "reused": False, "python": str(python),
                         "packages": packages, "installed_count": len(freeze)})
    return {"state": "ready", "reused": False, "path": str(env_path), "installed_count": len(freeze)}


def _download_file(url: str, target: Path, item_id: str, *, expected_sha256: str | None = None,
                   expected_md5: str | None = None, minimum_bytes: int = 1, maximum_bytes: int = 20 * 1024**3,
                   progress_start: float = 5, progress_end: float = 80) -> dict[str, Any]:
    if not url.startswith("https://"):
        raise ValueError("Download otomatis hanya menerima URL HTTPS publik.")
    if expected_sha256 and (len(expected_sha256) != 64 or any(c not in "0123456789abcdefABCDEF" for c in expected_sha256)):
        raise ValueError("SHA-256 manifest harus berupa 64 karakter heksadesimal.")
    def md5_ok(path):
        if not expected_md5: return True
        h=hashlib.md5(usedforsecurity=False)
        with path.open('rb') as f:
            for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
        return h.hexdigest()==expected_md5.lower()
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    sidecar = target.with_name(target.name + ".part.json")
    done_meta = target.with_name(target.name + ".verified.json")
    if target.is_file():
        digest = _sha256(target)
        size = target.stat().st_size
        if minimum_bytes <= size <= maximum_bytes and md5_ok(target) and (not expected_sha256 or digest.casefold() == expected_sha256.casefold()):
            verified = _read_json(done_meta, {})
            if expected_sha256 or expected_md5 or verified.get("sha256") == digest:
                return {"path": str(target), "sha256": digest, "size_bytes": size, "reused": True}
    if _disk_free(target.parent) < max(512 * 1024**2, minimum_bytes):
        raise RuntimeError("Ruang penyimpanan bebas tidak cukup untuk mengunduh artefak.")
    with _DOWNLOAD_LOCK:
        offset = part.stat().st_size if part.exists() else 0
        saved = _read_json(sidecar, {})
        request_headers = {"User-Agent": "DroneVideoPlatform-UAIP/Rev133.2 (local-first public artifact bootstrap)",
                           "Accept-Encoding": "identity"}
        if offset and saved.get("url") == url:
            request_headers["Range"] = f"bytes={offset}-"
            if saved.get("etag"):
                request_headers["If-Range"] = str(saved["etag"])
        else:
            offset = 0
        request = urllib.request.Request(url, headers=request_headers)
        try:
            response = urllib.request.urlopen(request, timeout=45)
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and part.exists():
                offset = 0
                part.unlink(missing_ok=True)
                response = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": request_headers["User-Agent"]}), timeout=45)
            else:
                raise
        final_url = response.geturl() if hasattr(response, "geturl") else url
        if not str(final_url).startswith("https://"):
            response.close()
            raise RuntimeError("Redirect unduhan keluar dari HTTPS; artefak ditolak.")
        status_code = getattr(response, "status", response.getcode())
        if offset and status_code != 206:
            response.close(); offset = 0; part.unlink(missing_ok=True)
            response = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": request_headers["User-Agent"], "Accept-Encoding": "identity"}), timeout=45)
        if offset and not str(response.headers.get("Content-Range", "")).startswith(f"bytes {offset}-"):
            response.close()
            raise RuntimeError("Invalid Content-Range; partial retained for diagnosis")
        remote_length = response.headers.get("Content-Length")
        remote_length = int(remote_length) if remote_length and remote_length.isdigit() else None
        total = (offset + remote_length) if remote_length is not None else None
        if total is not None and total > maximum_bytes:
            response.close()
            raise RuntimeError(f"Ukuran file melebihi batas manifest ({total} bytes).")
        if total is not None:
            required_remaining = max(0, total - offset) + 64 * 1024**2
            free_disk = _disk_free(target.parent)
            if free_disk < required_remaining + 10 * 1024**3:
                response.close()
                raise RuntimeError(
                    f"Ruang disk tidak cukup untuk menyelesaikan unduhan: sisa perlu {required_remaining} bytes, tersedia {free_disk}."
                )
        etag = response.headers.get("ETag")
        last_modified = response.headers.get("Last-Modified")
        sidecar_tmp = sidecar.with_suffix(".tmp")
        sidecar_tmp.write_text(json.dumps({"url": url, "etag": etag, "last_modified": last_modified,
                                           "expected_sha256": expected_sha256}, indent=2), encoding="utf-8")
        os.replace(sidecar_tmp, sidecar)
        _update_item(item_id, phase="downloading", downloaded_bytes=offset, total_bytes=total,
                     progress=progress_start)
        mode = "ab" if offset else "wb"
        downloaded = offset
        last_report = time.monotonic()
        production_since = None
        console_progress = ConsoleDownloadProgress(final_url, str(target), total,
                                                   initial_bytes=offset, label=item_id)
        console_progress.start()
        transfer_complete = False
        try:
            with response, part.open(mode) as output:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > maximum_bytes:
                        raise RuntimeError("Unduhan melewati batas ukuran maksimum manifest.")
                    output.write(chunk)
                    console_progress.update(downloaded, total)
                    if time.monotonic() - last_report >= 1.0:
                        ratio = min(1.0, downloaded / total) if total else min(0.85, downloaded / max(minimum_bytes, 1) / 2)
                        progress = progress_start + (progress_end - progress_start) * ratio
                        _update_item(item_id, progress=progress, downloaded_bytes=downloaded, total_bytes=total)
                        last_report = time.monotonic()
                        from .admission import production_waiting, shutdown_requested
                        waiting=production_waiting()
                        production_since=(production_since if production_since is not None else last_report) if waiting else None
                        if shutdown_requested() or (production_since is not None and last_report-production_since>=300):
                            output.flush(); os.fsync(output.fileno())
                            raise ResourceDeferred('Unduhan ditunda untuk produksi atau STOP; partial dipertahankan.')
                output.flush()
                os.fsync(output.fileno())
            transfer_complete = True
        finally:
            if transfer_complete:
                console_progress.finish()
            else:
                console_progress.close()
        size = part.stat().st_size
        if total is not None and size != total:
            raise RuntimeError(f"Incomplete download: expected {total}, received {size}")
        if size < minimum_bytes:
            raise RuntimeError(f"Unduhan terlalu kecil/tidak lengkap ({size} bytes; minimum {minimum_bytes}).")
        digest = _sha256(part)
        if not md5_ok(part) or (expected_sha256 and digest.casefold() != expected_sha256.casefold()):
            quarantine = part.with_name(part.name + f".bad-{int(time.time())}")
            os.replace(part, quarantine)
            raise RuntimeError(f"Checksum penerbit tidak cocok; file dipindahkan ke karantina: {quarantine.name}")
        os.replace(part, target)
        verified_tmp = done_meta.with_suffix(".tmp")
        verified_tmp.write_text(json.dumps({"url": url, "sha256": digest, "size_bytes": size,
                                             "expected_sha256": expected_sha256, "expected_md5": expected_md5,
                                             "verified_at": store.now(), "integrity_method": "pinned_sha256" if expected_sha256 else "https_tls_plus_zip_crc_and_first_download_hash"}, indent=2), encoding="utf-8")
        os.replace(verified_tmp, done_meta)
        sidecar.unlink(missing_ok=True)
        _update_item(item_id, downloaded_bytes=size, total_bytes=size, progress=progress_end)
        return {"path": str(target), "sha256": digest, "size_bytes": size, "reused": False,
                "integrity_method": "pinned_sha256" if expected_sha256 else "https_tls_plus_recorded_sha256"}


def _extracted_tree_stats(destination: Path) -> tuple[int, int]:
    files = [path for path in destination.rglob("*") if path.is_file() and path.name not in {".uaip-extracted.json", ".uaip-extracted.tmp"}]
    return len(files), sum(path.stat().st_size for path in files)


def _safe_extract_zip(archive: Path, destination: Path, *, max_unpacked: int) -> dict[str, Any]:
    import zlib
    marker=destination/'.uaip-extracted.json'; archive_sha=_sha256(archive)
    prior=_read_json(marker,{})
    if prior.get('archive_sha256')==archive_sha and destination.is_dir():
        actual=_extracted_tree_stats(destination)
        if actual==(prior.get('extracted_files'),prior.get('extracted_bytes')):
            return {'path':str(destination),'reused':True,'files':actual[0],'bytes':actual[1]}
    # A partial stage is not a dataset. A prior usable tree is left untouched
    # until all entries have passed CRC and the new marker is complete.
    stage=destination.with_name(destination.name+'.stage-'+archive_sha[:16]);stage.mkdir(parents=True,exist_ok=True)
    with zipfile.ZipFile(archive) as zf:
        infos=zf.infolist(); total=sum(x.file_size for x in infos)
        if total>max_unpacked or _disk_free(stage)<total+512*1024**2:raise RuntimeError('Disk atau ukuran ekstraksi melewati batas.')
        base=stage.resolve(); seen=set()
        for info in infos:
            rel=PurePosixPath(info.filename)
            if rel.is_absolute() or '..' in rel.parts or not rel.parts or '\\' in info.filename or any(':' in part for part in rel.parts):raise RuntimeError('Arsip memiliki path traversal.')
            if (info.external_attr>>16)&0o170000==0o120000:raise RuntimeError('Symlink di dalam arsip tidak diizinkan.')
            target=(stage/Path(*rel.parts)).resolve()
            try:target.relative_to(base)
            except ValueError:raise RuntimeError('Entri arsip keluar dari direktori tujuan.')
            ident=str(target).casefold()
            if ident in seen:raise RuntimeError('Nama file arsip duplikat.')
            seen.add(ident)
        for info in infos:
            from .admission import shutdown_requested
            if shutdown_requested():raise ResourceDeferred('Ekstraksi ditunda untuk STOP; arsip dipertahankan.')
            target=stage/Path(*PurePosixPath(info.filename).parts)
            if info.is_dir():target.mkdir(parents=True,exist_ok=True);continue
            if target.is_file() and target.stat().st_size==info.file_size:
                crc=0
                with target.open('rb') as f:
                    for block in iter(lambda:f.read(1024*1024),b''):crc=zlib.crc32(block,crc)
                if crc==info.CRC:continue
            target.parent.mkdir(parents=True,exist_ok=True)
            # Staging files are installer-owned; the old published dataset is never modified.
            with zf.open(info) as src,target.open('wb') as dst:shutil.copyfileobj(src,dst,1024*1024)
    actual=_extracted_tree_stats(stage)
    (stage/'.uaip-extracted.json').write_text(json.dumps({'archive_sha256':archive_sha,'extracted_files':actual[0],'extracted_bytes':actual[1],'completed_at':store.now()}),encoding='utf-8')
    if destination.exists():destination.rename(destination.with_name(destination.name+'.previous-'+str(time.time_ns())))
    stage.rename(destination)
    return {'path':str(destination),'reused':False,'files':actual[0],'bytes':actual[1]}



def _install_coco_val(item_id: str, item: dict[str, Any]) -> dict[str, Any]:
    root = dataset_root() / "coco2017_val"
    archives = item.get("archives", [])
    archive_results = []
    total_archives = max(1, len(archives))
    for index, archive_spec in enumerate(archives):
        target = root / "archives" / archive_spec["filename"]
        start = 5 + index * (70 / total_archives)
        end = 5 + (index + 1) * (70 / total_archives)
        result = _download_file(archive_spec["url"], target, item_id,
                                expected_sha256=archive_spec.get("sha256"),
                                minimum_bytes=int(archive_spec.get("minimum_bytes", 1024)),
                                maximum_bytes=int(archive_spec.get("maximum_bytes", 4 * 1024**3)),
                                progress_start=start, progress_end=end)
        archive_results.append(result)
        _update_item(item_id, phase=f"extracting_{index + 1}_of_{total_archives}", progress=end + 2)
        max_unpack = int(archive_spec.get("max_unpacked_bytes", 5 * 1024**3))
        extract_dir = root / str(archive_spec["extract_dir"])
        _safe_extract_zip(Path(result["path"]), extract_dir, max_unpacked=max_unpack)
    # Do not delete source archives; they are useful for recovery and integrity checks.
    dataset_meta = {"local_path": str(root), "archives": archive_results,
        "purpose": "general-purpose COCO annotation metadata; not a self-contained image benchmark or drone-domain dataset",
        "images_included": False,
        "images_rights": "COCO images are not auto-downloaded: copyright remains with individual owners and Flickr terms apply.",
        "annotations_license": "CC BY 4.0", "local_only": True}
    datasets.update_dataset_state("coco", "2017", "installed", local_path=str(root),
                                  sha256=hashlib.sha256("".join(x["sha256"] for x in archive_results).encode()).hexdigest(),
                                  metadata=dataset_meta)
    _update_item(item_id, state="ready", phase="dataset_validated", progress=100,
                 local_path=str(root), sha256=dataset_meta["sha256"], result=dataset_meta)
    return {"state": "ready", "path": str(root), "archives": archive_results}


def _recover_ollama_service(item):
    from .admission import maintenance_slot
    ident=item['item_id']
    with maintenance_slot(provisioning=True) as reserved:
        if not reserved:return {'state':'deferred_resource','reason':'service recovery waiting for slot'}
        try:
            _run_process([sys.executable,str(ROOT_DIR/'scripts/ops/bootstrap_uaip.py'),'--start-service-only'],item_id=ident,env=_application_data_environment(_clean_environment()),timeout=180,progress=100)
            healthy,reason=_probe_ready_item(item)
            if healthy:_update_item(ident,state='ready',phase='revalidated',progress=100)
            else:
                if not _transient_probe_failure(item,reason):_update_item(ident,state='degraded',phase='restart_health_probe_failed',error=reason)
                else:_update_item(ident,phase='validated_recheck_deferred',error=reason)
            return {'state':'ready' if healthy else 'deferred_resource'}
        except Exception as exc:
            _update_item(ident,phase='validated_recheck_deferred',error=str(exc));return {'state':'deferred_resource'}


def _run_ollama(item_id: str) -> dict[str, Any]:
    if os.environ.get("DVP_DISABLE_OLLAMA_AUTO_BOOTSTRAP", "0") == "1":
        _update_item(item_id, state="skipped", phase="disabled_by_environment", progress=100,
                     result={"reason": "DVP_DISABLE_OLLAMA_AUTO_BOOTSTRAP=1"}, finished=True)
        return {"state": "skipped"}
    from ..config import paths
    status_path = Path(paths.models) / "ollama_bootstrap_status.json"
    saved = _read_json(status_path, {})
    if saved.get("state") == "ready" and saved.get("self_test") == "passed":
        healthy, _reason = _probe_ready_item({"item_id": item_id, "kind": "ollama_model"})
        if healthy:
            _update_item(item_id, state="ready", phase="already_validated_and_service_healthy", progress=100,
                         local_path=str(status_path), result=saved)
            return {"state": "ready", "reused": True}
        # Service may have stopped while the model remains cached. The installer
        # is intentionally re-run to start/repair the local daemon, not to re-pull
        # a model whose digest is already present.
    script = ROOT_DIR / "scripts" / "ops" / "bootstrap_uaip.py"
    if not script.is_file():
        raise FileNotFoundError(script)
    _update_item(item_id, phase="installing_ollama_and_pulling_vision_model", progress=5)
    log_path = Path(paths.logs) / "ollama-bootstrap.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        command = [sys.executable, str(script)]
    else:
        ollama = shutil.which("ollama")
        if not ollama:
            _update_item(item_id, state="blocked_platform", phase="ollama_installer_windows_only", progress=0,
                         error="Installer otomatis paket Ollama dalam ZIP ini memakai WinGet/Windows; pada platform ini instalasi ditunda.",
                         result={"platform": platform.platform()}, finished=True)
            return {"state": "blocked_platform"}
        command = [sys.executable, str(script)]
    _run_process(command,item_id=item_id,env=_application_data_environment(_clean_environment()),timeout=10800,progress=75,log_name='ollama-bootstrap.log')
    saved=_read_json(status_path,{})
    healthy,reason=_probe_ready_item({'item_id':item_id,'kind':'ollama_model'})
    if not healthy:raise RuntimeError(reason or 'Ollama vision self-test not confirmed')
    digest=str(saved.get('model_digest') or '').removeprefix('sha256:')
    models.update_model_state('moondream_vision','validated',local_path='ollama://moondream:latest',sha256=digest if len(digest)==64 else None,metadata=saved)
    _update_item(item_id,state='ready',phase='vision_self_test_passed',progress=100,local_path='ollama://moondream:latest',result=saved,finished=True)
    return {'state':'ready','model_digest':digest}


def _run_torch_suites(item_id: str) -> dict[str, Any]:
    """Provision shared CPU Torch from the standalone control-plane interpreter.

    The AI Manager must not import pretrained_visual_suite here: that production
    service imports OpenCV/NumPy from the backend runtime. The isolated installer
    owns pip, the staging directory, the Torch probe and the pretrained cache.
    S3D remains separately prefetched and on-demand.
    """
    if os.environ.get("DVP_DISABLE_OPTIONAL_NEURAL", "0") == "1":
        _update_item(item_id, state="skipped", phase="disabled_by_environment", progress=100,
                     result={"reason": "DVP_DISABLE_OPTIONAL_NEURAL=1"}, finished=True)
        return {"state": "skipped"}
    healthy, _reason = _probe_ready_item({"item_id": item_id, "kind": "torch_suites"})
    if healthy:
        _update_item(item_id, state="ready", phase="cached_pretrained_forward_test_passed", progress=100,
                     result={"runtime_probe": "passed", "loaded_into_backend": False}, finished=True)
        return {"state": "ready", "loaded": False}
    env = _application_data_environment(_clean_environment())
    layout = resolve_storage_layout()
    env["DVP_TORCH_SITE"] = str(layout.torch_site)
    env["TORCH_HOME"] = str(layout.ai_cache / "torch")
    env["DVP_TORCH_PROBE_TRACEBACK"] = "1"
    _update_item(item_id, phase="standalone_torch_mobilenet_install", progress=15)
    _run_process([sys.executable, str(ROOT_DIR / "scripts/ops/ai_install_torch_standalone.py")],
                 item_id=item_id, env=env, timeout=3600, progress=55,
                 log_name="ai-torch-standalone-install.log")
    healthy, reason = _probe_ready_item({"item_id": item_id, "kind": "torch_suites"})
    if not healthy:
        raise RuntimeError(reason or "MobileNet cached pretrained self-test failed")
    _update_item(item_id, state="ready", phase="cached_pretrained_forward_test_passed", progress=100,
                 result={"runtime_probe": "passed", "pretrained_checkpoint": "sha256_prefix_validated",
                         "activation": "on_demand", "loaded_into_backend": False}, finished=True)
    return {"state": "ready", "loaded": False, "activation": "on_demand"}


def _record_verified_yolox(item_id: str, status: dict[str, Any]) -> dict[str, Any]:
    from ...services.opencv_zoo_yolox import MODEL_SHA256
    path = status.get("model_path")
    sha = status.get("weights_sha256")
    if not status.get("ready") or not path or sha != MODEL_SHA256 or not Path(path).is_file() or not status.get("self_test", {}).get("passed"):
        raise RuntimeError("YOLOX-S readiness lacks verified path/hash/forward test")
    size = Path(path).stat().st_size
    models.update_model_state("opencv_zoo_yolox_s", "validated", local_path=path, sha256=sha,
                              metadata={"runtime_self_test": True, "active_runtime": status.get("runtime")})
    _update_item(item_id, state="ready", phase="sha256_and_forward_test_passed", progress=100,
                 local_path=path, sha256=sha, total_bytes=size, result=status, finished=True)
    return {"state": "ready", "path": path, "sha256": sha}


def _run_yolox(item_id: str) -> dict[str, Any]:
    """Download and hash-verify YOLOX-S without importing backend inference services.

    The runtime forward pass is intentionally left to ai_service during backend
    startup. This makes menu option 2/3 and SETUP_AI_STACK.bat independent from
    OpenCV/NumPy/FastAPI being installed in the system control-plane Python.
    """
    spec = next((row for row in manifest().get("items", []) if row.get("item_id") == item_id), {})
    source_url = str(spec.get("source_url") or "")
    expected_sha256 = str(spec.get("sha256") or "").casefold()
    if not source_url.startswith("https://") or len(expected_sha256) != 64:
        raise RuntimeError("Manifest YOLOX-S tidak memiliki URL HTTPS/SHA-256 yang valid.")
    destination = model_root() / "object_detection_yolox_2022nov.onnx"
    _update_item(item_id, state="running", phase="standalone_download_sha256", progress=5,
                 result={"source": source_url, "runtime_forward_test": "pending_backend_startup"})
    asset = _download_file(source_url, destination, item_id, expected_sha256=expected_sha256,
                           minimum_bytes=10 * 1024**2, maximum_bytes=80 * 1024**2,
                           progress_start=5, progress_end=90)
    digest = str(asset.get("sha256") or "")
    size = int(asset.get("size_bytes") or 0)
    if digest.casefold() != expected_sha256 or not destination.is_file():
        raise RuntimeError("SHA-256 YOLOX-S tidak valid setelah unduhan control-plane.")
    result = {
        "state": "ready", "model_path": str(destination), "weights_sha256": digest,
        "total_bytes": size, "asset_sha256_validated": True,
        "runtime_forward_test": "pending_backend_startup",
        "runtime": "not_loaded_by_ai_manager",
        "license": "Apache-2.0",
        "note": "Backend akan menjalankan ONNX/OpenCV forward test ketika runtime aplikasi aktif.",
    }
    models.update_model_state("opencv_zoo_yolox_s", "installed", local_path=str(destination),
                              sha256=digest, metadata=result)
    _update_item(item_id, state="ready", phase="asset_sha256_validated_runtime_probe_pending",
                 progress=100, local_path=str(destination), sha256=digest, total_bytes=size,
                 result=result, finished=True)
    return result




def _run_rtdetrv4_model(item_id: str, item: dict[str, Any]) -> dict[str, Any]:
    """Download, SHA-256 verify, ONNX-check and CPU-forward-test RT-DETRv4-S."""
    spec = next((row for row in manifest().get("items", []) if row.get("item_id") == item_id), {})
    source_url = str(spec.get("source_url") or "")
    expected_sha256 = str(spec.get("sha256") or "").casefold()
    expected_size = int(spec.get("size_bytes") or 0)
    if not source_url.startswith("https://") or len(expected_sha256) != 64 or expected_size <= 0:
        raise RuntimeError("Manifest RT-DETRv4-S tidak memiliki URL HTTPS, ukuran, dan SHA-256 yang valid.")
    destination = model_root() / "LibreRTDETRv4s.onnx"
    _update_item(item_id, state="running", phase="standalone_download_sha256", progress=5,
                 result={"source": source_url, "runtime_forward_test": "pending"})
    asset = _download_file(source_url, destination, item_id, expected_sha256=expected_sha256,
                           minimum_bytes=35 * 1024**2, maximum_bytes=80 * 1024**2,
                           progress_start=5, progress_end=75)
    digest = str(asset.get("sha256") or "").casefold()
    size = int(asset.get("size_bytes") or 0)
    if digest != expected_sha256 or size != expected_size or not destination.is_file():
        raise RuntimeError("RT-DETRv4-S tidak lolos validasi SHA-256/ukuran setelah unduhan.")

    python = _env_python(runtime_root() / "onnx")
    if not python.is_file():
        raise RuntimeError("Runtime ONNX terisolasi belum tersedia; provisioning menunggu onnx_runtime_cpu.")
    probe = r"""
import json, sys
import numpy as np
import onnx
import onnxruntime as ort
path = sys.argv[1]
model = onnx.load(path)
onnx.checker.check_model(model)
options = ort.SessionOptions()
options.intra_op_num_threads = 2
options.inter_op_num_threads = 1
options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
session = ort.InferenceSession(path, sess_options=options, providers=["CPUExecutionProvider"])
inputs = session.get_inputs()
if len(inputs) != 1:
    raise RuntimeError(f"Expected one ONNX input, found {len(inputs)}")
shape = [int(d) if isinstance(d, int) and d > 0 else 1 for d in inputs[0].shape]
if len(shape) != 4:
    raise RuntimeError(f"Expected NCHW input, got {shape}")
shape = [1, 3, 640, 640]
sample = np.zeros(shape, dtype=np.float32)
outputs = session.run(None, {inputs[0].name: sample})
if not outputs:
    raise RuntimeError("ONNX forward returned no outputs")
for output in outputs:
    if not np.isfinite(output).all():
        raise RuntimeError("ONNX forward returned NaN/Inf")
print(json.dumps({"self_test":"passed","provider":session.get_providers()[0],
                  "input_shape":shape,"output_shapes":[list(value.shape) for value in outputs]}))
"""
    probe_result = _run_process([str(python), "-c", probe, str(destination)],
                                item_id=item_id, env=_clean_environment(),
                                timeout=900, progress=85,
                                log_name=f"uaip-{item_id}-onnx-forward.log")
    ready = {
        "model_id": "libre_rtdetrv4_s_coco", "model_path": str(destination),
        "sha256": digest, "size_bytes": size, "self_test": "passed",
        "runtime": "onnxruntime-cpu", "runtime_id": "onnx",
        "source_url": source_url, "validated_at": store.now(),
        "probe_log": probe_result.get("log_path"),
    }
    ready_path = destination.with_suffix(".ready.json")
    ready_tmp = ready_path.with_suffix(".tmp")
    ready_tmp.write_text(json.dumps(ready, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(ready_tmp, ready_path)
    models.update_model_state("libre_rtdetrv4_s_coco", "installed",
                              local_path=str(destination), sha256=digest, metadata=ready)
    result = {"state": "ready", **ready, "reused": bool(asset.get("reused"))}
    _update_item(item_id, state="ready", phase="sha256_and_onnx_cpu_forward_test_passed",
                 progress=100, local_path=str(destination), sha256=digest,
                 total_bytes=size, result=result, finished=True)
    return result


def _run_yolo11(item_id: str, item: dict[str, Any]) -> dict[str, Any]:
    output_path = model_root() / "yolo11" / "ready.json"
    existing = _read_json(output_path, {})
    weight_path = Path(existing.get("weights_path") or "") if existing.get("weights_path") else None
    if existing.get("self_test") == "passed" and weight_path and weight_path.is_file():
        if not existing.get("weights_sha256") or _sha256(weight_path) == existing.get("weights_sha256"):
            _update_item(item_id, state="ready", phase="existing_checkpoint_hash_validated", progress=100,
                         local_path=str(output_path), sha256=existing.get("weights_sha256"), result=existing, finished=True)
            models.update_model_state("yolo11", "validated", local_path=str(output_path),
                                      sha256=existing.get("weights_sha256"), metadata=existing)
            return {"state": "ready", "reused": True, **existing}
    runtime = runtime_root() / str(item.get("runtime_id") or "yolo11")
    python = _env_python(runtime)
    if not python.is_file():
        raise RuntimeError("Runtime training_tools belum tersedia; YOLO11 menunggu dependency PyTorch/Ultralytics.")
    script = ROOT_DIR / "scripts" / "ops" / "provision_yolo11.py"
    if not script.is_file():
        raise FileNotFoundError(script)
    env = _application_data_environment(_runtime_environment({"use_shared_torch": True}))
    env["YOLO_CONFIG_DIR"] = str(cache_root() / "ultralytics")
    env["YOLO_AUTOINSTALL"] = "false"
    _update_item(item_id, phase="download_public_yolo11n_checkpoint_and_cpu_self_test", progress=8)
    run = _run_process([str(python), str(script)], item_id=item_id, env=env,
                       timeout=3 * 60 * 60, progress=70)
    payload = _read_json(output_path, {})
    if payload.get("self_test") != "passed":
        raise RuntimeError("YOLO11 belum lolos forward inference self-test.")
    models.update_model_state("yolo11", "validated", local_path=str(output_path),
                              sha256=payload.get("weights_sha256"), metadata=payload)
    _update_item(item_id, state="ready", phase="pretrained_detection_self_test_passed", progress=100,
                 local_path=str(output_path), sha256=payload.get("weights_sha256"),
                 result={"run": run, **payload}, finished=True)
    return {"state": "ready", "run": run, **payload}


def _run_paddle_ocr(item_id: str, item: dict[str, Any], env_result: dict[str, Any]) -> dict[str, Any]:
    env_path = runtime_root() / str((item.get("environment") or {}).get("runtime_id", "paddle"))
    python = _env_python(env_path)
    script = ROOT_DIR / "scripts" / "ops" / "provision_paddle_ocr.py"
    env = _application_data_environment(_clean_environment())
    env["PADDLE_HOME"] = str(cache_root() / "paddle")
    env["PADDLE_PDX_CACHE_HOME"] = str(cache_root() / "paddle" / "paddlex")
    env["PADDLEOCR_HOME"] = str(cache_root() / "paddle" / "paddleocr")
    _update_item(item_id, phase="downloading_ocr_pretrained_models", progress=55)
    run = _run_process([str(python), str(script)], item_id=item_id, env=env,
                       timeout=3 * 60 * 60, progress=75)
    result_path = model_root() / "paddleocr" / "english" / "ready.json"
    result = _read_json(result_path, {})
    if result.get("self_test") != "passed":
        raise RuntimeError("PaddleOCR runtime tersedia tetapi pretrained model belum lolos self-test.")
    _update_item(item_id, state="ready", phase="ocr_pretrained_models_validated", progress=100,
                 local_path=str(result_path), sha256=result.get("model_manifest_sha256"),
                 result={"environment": env_result, "run": run, **result}, finished=True)
    return {"state": "ready", "environment": env_result, **result}




def _run_model_package(item_id: str, item: dict[str, Any]) -> dict[str, Any]:
    env_result = _ensure_python_environment(item, item_id)
    if item_id == "paddle_ocr_runtime":
        return _run_paddle_ocr(item_id, item, env_result)
    return env_result


def _run_torch_checkpoint(item_id: str, item: dict[str, Any]) -> dict[str, Any]:
    """Prefetch a TorchVision checkpoint without importing Torch or loading a model."""
    filename = str(item.get("filename") or "").strip()
    if not filename or Path(filename).name != filename:
        raise ValueError("Nama checkpoint tidak valid pada manifest.")
    url = str(item.get("source_url") or "")
    target = cache_root() / "hub" / "checkpoints" / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    result = _download_file(
        url, target, item_id,
        expected_sha256=item.get("sha256"),
        minimum_bytes=int(item.get("minimum_bytes") or 1),
        maximum_bytes=int(item.get("maximum_bytes") or 2 * 1024**3),
        progress_start=5, progress_end=95,
    )
    verified = _read_json(target.with_name(target.name + ".verified.json"), {})
    if not target.is_file() or not verified.get("sha256") or verified.get("sha256") != _sha256(target):
        raise RuntimeError("Checkpoint temporal tidak memiliki bukti integritas yang valid.")
    _update_item(item_id, state="ready", phase="checkpoint_cached_not_loaded", progress=100,
                 local_path=str(target), sha256=verified.get("sha256"),
                 result={**result, "loaded": False, "activation": "on_demand", "verified": True}, finished=True)
    return {"state": "ready", "path": str(target), "sha256": verified.get("sha256"),
            "size_bytes": target.stat().st_size, "loaded": False, "activation": "on_demand"}


def _asset_marker(item):
    return cache_root()/'provision-stages'/f"{item['item_id']}.json"


def _asset_prepared(item):
    if not item.get('asset_stage'):return False
    marker=_read_json(_asset_marker(item),{})
    if marker.get('version')!=1:return False
    # Existence of the staged artifacts is checked cheaply; self-test is separate.
    try:return bool(marker.get('files')) and all(Path(p).is_file() and Path(p).stat().st_size>0 for p in marker['files'])
    except OSError:return False


def _preparation_spec(item):
    if item.get('asset_stage') and not _asset_prepared(item):
        return {**item,'min_ram_gb':item.get('prepare_min_ram_gb',3),'max_cpu_percent_before_start':item.get('prepare_max_cpu_percent',75),'requires_heavy_model_headroom':False}
    return item


def _prepare_assets(item):
    ident=item['item_id']; files=[]
    if ident=='yolo11n_agpl':
        target=model_root()/'yolo11'/'yolo11n.pt'
        _download_file('https://github.com/ultralytics/assets/releases/download/v8.3.0/yolo11n.pt',target,ident,minimum_bytes=4000000,maximum_bytes=30000000);files=[target]
    elif ident == 'paddle_ocr_runtime':
        # Package stage only; the pretrained inference helper runs later.
        _ensure_python_environment(item,ident)
        runtime=runtime_root()/item['environment']['runtime_id']; files=[runtime/'.uaip-provision-ready.json',_env_python(runtime)]
    elif ident=='ollama_moondream_vision':
        from ..config import paths
        _run_process([sys.executable,str(ROOT_DIR/'scripts/ops/bootstrap_uaip.py'),'--download-only'],item_id=ident,env=_application_data_environment(_clean_environment()),timeout=10800,progress=45)
        files=[paths.models/'ollama_bootstrap_status.json']
        if _read_json(files[0],{}).get('state') not in ('assets_cached','ready'):raise RuntimeError('Ollama model cache not confirmed')
    marker=_asset_marker(item);marker.parent.mkdir(parents=True,exist_ok=True)
    tmp=marker.with_suffix('.tmp');tmp.write_text(json.dumps({'version':1,'files':[str(x) for x in files]}),encoding='utf-8');os.replace(tmp,marker)
    _update_item(ident,state='deferred_resource',phase='assets_cached_waiting_validation',progress=70,error='Aset dipersiapkan; self-test menunggu dependensi dan resource yang sesuai.',finished=True)
    return {'state':'deferred_resource','assets_prepared':True}


def _resource_gate(item: dict[str, Any]) -> tuple[bool, str | None, dict[str, Any]]:
    """Check platform, CPU and RAM before scheduling expensive background work."""
    from .resources import resource_snapshot
    snapshot = resource_snapshot(force=True)
    if item.get("requires_windows") and os.name != "nt":
        return False, "Komponen ini hanya didukung pada Windows.", snapshot
    required_vendors = item.get("requires_cpu_vendor") or []
    actual_vendor = str((snapshot.get("cpu") or {}).get("identity", {}).get("vendor") or "unknown")
    if required_vendors and actual_vendor not in required_vendors:
        return False, f"CPU vendor {actual_vendor} tidak memenuhi persyaratan {required_vendors}.", snapshot
    available = int((snapshot.get("memory") or {}).get("available_bytes") or 0)
    # Check configured volumes even for the download-only stage.
    if item.get('asset_stage') and not _asset_prepared(item):
        needed=max(10.0,float(item.get('min_free_disk_gb') or 0))*1024**3
        for root in (runtime_root(),cache_root(),model_root()):
            if _disk_free(root)<needed:return False,'Disk untuk persiapan aset tidak mencukupi.',snapshot
    min_ram = max(3.0, float(item.get("min_ram_gb") or 0))
    if (snapshot.get("storage", {}).get("free_bytes") or 0) < 10 * 1024**3:
        return False, "Disk headroom below 10 GiB; provisioning deferred.", snapshot
    if min_ram and available < min_ram * 1024**3:
        return False, f"RAM tersedia {available / 1024**3:.1f} GB; komponen memerlukan {min_ram:.1f} GB.", snapshot
    cpu_value = (snapshot.get("cpu") or {}).get("percent")
    core = not item.get("item_id") or item.get("item_id") in {"yolox_s_baseline", "onnx_runtime_cpu", "openvino_cpu_runtime"}
    max_cpu = min(85 if core else 75, float(item.get("max_cpu_percent_before_start", 75)))
    if max_cpu is not None and cpu_value is not None and float(cpu_value) > float(max_cpu):
        return False, f"CPU sedang sibuk ({float(cpu_value):.1f}%); batas mulai komponen {float(max_cpu):.0f}%.", snapshot
    if item.get("requires_heavy_model_headroom") and not snapshot.get("resource_state", {}).get("heavy_model_installation_allowed"):
        recommendations=snapshot.get("recommendations") or {}
        required_ram=float(recommendations.get("heavy_model_load_min_available_ram_gb") or 5.5)
        cpu_limit=float(recommendations.get("heavy_model_load_cpu_below_percent") or 75)
        return False, f"Model berat menunggu minimal {required_ram:.1f} GB RAM tersedia dan CPU di bawah {cpu_limit:.0f}%.", snapshot
    return True, None, snapshot


def _reusable_cache_hint(item):
    ident=item.get('item_id')
    kind=item.get('kind')
    if kind=='python_environment':
        runtime=runtime_root()/str(item.get('environment',{}).get('runtime_id') or ident)
        return (runtime/'.uaip-provision-ready.json').is_file() and _env_python(runtime).is_file()
    if kind=='dinov2_model':return (model_root()/'dinov2'/'dinov2_vits14.ready.json').is_file()
    if kind=='depth_anything_model':return (model_root()/'depth_anything_v2'/'small'/'ready.json').is_file()
    if kind=='torch_checkpoint':return (cache_root()/'hub'/'checkpoints'/str(item.get('filename') or '')).is_file()
    if kind=='coco_dataset':return (dataset_root()/'coco2017_val'/'annotations'/'.uaip-extracted.json').is_file()
    if ident=='torch_mobile_s3d':
        layout = resolve_storage_layout()
        site = layout.torch_site
        checkpoints = layout.ai_cache / "torch" / "hub" / "checkpoints"
        return site.is_dir() and any(checkpoints.glob("mobilenet_v3_small-*.pth"))
    if ident=='yolo11_runtime':
        return (runtime_root()/'yolo11'/'.uaip-provision-ready.json').is_file()
    if ident=='yolo11n_agpl':
        return (model_root()/'yolo11'/'ready.json').is_file()
    if ident=='ollama_moondream_vision':
        from ..config import paths
        marker=_read_json(paths.models/'ollama_bootstrap_status.json',{})
        return marker.get('self_test')=='passed' and marker.get('state')=='ready'
    return False


def _adopt_cached(item):
    """Restore validated cached capability before full installation admission.
    Cache probes are serialized and still resource gated; no package downloads here.
    """
    if not _reusable_cache_hint(item):return False
    from .admission import maintenance_slot,capacity
    if not capacity():return False
    ident=item['item_id']
    if ident=='torch_mobile_s3d' and os.getenv('DVP_DISABLE_OPTIONAL_NEURAL')=='1':return False
    if ident=='ollama_moondream_vision' and os.getenv('DVP_DISABLE_OLLAMA_AUTO_BOOTSTRAP')=='1':return False
    from .resources import resource_snapshot
    r=resource_snapshot()['summary']
    if r['available_ram_gb']<3.5 or r['cpu_load_percent']>=75:return False
    with maintenance_slot() as idle:
        if not idle:return False
        healthy,_=_probe_ready_item_cached(item)
        if not healthy:return False
        _update_item(ident,state='ready',phase='reused_validated_cache',progress=100,error=None,finished=True)
        return True


@contextmanager
def _provisioning_process_lock():
    """One installer across app workers and standalone BAT/PowerShell runs."""
    lock_path = store.db_path().parent / "provisioning.install.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    acquired = False
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0"); handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                acquired = False
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                acquired = False
        yield acquired
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0); msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def _execute_item(payload: dict[str, Any]) -> dict[str, Any]:
    """Process one item under a cross-process lock; the app/API is optional."""
    with _provisioning_process_lock() as acquired:
        if not acquired:
            item_id = str(payload.get("item_id") or "")
            if item_id:
                _update_item(item_id, state="deferred_resource", phase="waiting_for_installer_lock",
                             error="Installer AI lain sedang menggunakan environment bersama. Komponen akan dicoba kembali setelah slot instalasi bebas.", finished=True)
            return {"state": "deferred_resource", "reason": "another_installer_process"}
        return _execute_item_unlocked(payload)


def _execute_item_unlocked(payload: dict[str, Any]) -> dict[str, Any]:
    from .admission import maintenance_slot, admission_status
    item_id=str(payload.get("item_id") or "")
    sync_manifest()
    if item_id in RETIRED_GEO_AERIAL_ITEMS:
        reason = "Dataset/runtime GIS, OSM, Aerial Takeout, dan dataset drone berlisensi yang dipensiunkan tidak dapat diprovision ulang."
        _update_item(item_id, state="skipped", phase="retired_rev13310", error=reason, finished=True)
        return {"state": "skipped", "reason": reason, "retired": True}
    item=next((x for x in manifest().get("items",[]) if x.get("item_id")==item_id),None)
    if not item:
        raise KeyError(item_id)
    with store.connect() as con:
        current=con.execute('SELECT state FROM uaip_provisioning_items WHERE item_id=?',(item_id,)).fetchone()
    if current and current['state']=='ready':
        if item_id=='ollama_moondream_vision' and payload.get('recover_service'):
            return _recover_ollama_service(item)
        return {'state':'ready','reused':True}
    # Report true policy/dependency/resource blockers before competing for a slot.
    blocked=_policy_block(item)
    if blocked:
        state,phase,reason=blocked
        _update_item(item_id,state=state,phase=phase,error=reason,finished=True)
        return {"state":state,"reason":reason}
    if _adopt_cached(item):return {"state":"ready","reused":True}
    if item.get('asset_stage') and not _asset_prepared(item) and (item_id!='rfdetr_small' or not _unready_dependencies(item)):
        allowed,reason,snapshot=_resource_gate(_preparation_spec(item))
        if not allowed:
            _update_item(item_id,state='deferred_resource',phase='waiting_for_resource_headroom',error=reason,finished=True);return {'state':'deferred_resource'}
        with maintenance_slot(provisioning=True) as reserved:
            if not reserved:
                _update_item(item_id,state='deferred_resource',phase='waiting_for_production_slot',error='Slot sedang digunakan; retry otomatis.',finished=True);return {'state':'deferred_resource'}
            try:
                _update_item(item_id,state='running',phase='preparing_assets',increment_attempt=True)
                return _prepare_assets(item)
            except ResourceDeferred as exc:
                _update_item(item_id,state='deferred_resource',phase='yielded_to_resource_guard',error=str(exc),finished=True);return {'state':'deferred_resource'}
            except Exception as exc:
                _update_item(item_id,state='failed',phase='asset_preparation_failed',error=f'{type(exc).__name__}: {exc}',finished=True);return {'state':'failed'}
    unavailable=_unready_dependencies(item)
    if unavailable:
        reason="Menunggu komponen prasyarat: "+", ".join(unavailable)
        _update_item(item_id,state="deferred_resource",phase="waiting_for_dependency",error=reason,result={"required_items":unavailable},finished=True)
        return {"state":"deferred_resource","required_items":unavailable}
    allowed,reason,snapshot=_resource_gate(item)
    if not allowed:
        state="blocked_platform" if item.get("requires_cpu_vendor") and (snapshot.get("cpu") or {}).get("identity",{}).get("vendor") not in item["requires_cpu_vendor"] else "deferred_resource"
        _update_item(item_id,state=state,phase="unsupported_platform" if state=="blocked_platform" else "waiting_for_resource_headroom",error=reason,result={"resource_snapshot":snapshot.get("summary")},finished=True)
        return {"state":state,"reason":reason}
    # Only an eligible item participates in ageing; full national build is idle-only.
    with maintenance_slot(provisioning=True) as reserved:
        if not reserved:
            status=admission_status()
            reason=("Slot komputasi aktif/menunggu; retry otomatis pada batas pekerjaan. "
                    f"Aktif={status['active_slots']}, produksi menunggu={status['production_waiters']}, "
                    f"background menunggu={status['background_waiters']}.")
            _update_item(item_id,state="deferred_resource",phase="waiting_for_production_slot",error=reason,result={"admission":status},finished=True)
            return {"state":"deferred_resource","reason":"shared slot busy"}
        return _execute_item_reserved(payload)

def _execute_item_reserved(payload: dict[str, Any]) -> dict[str, Any]:
    item_id = str(payload.get("item_id") or "")
    if not item_id:
        raise ValueError("Provisioning item_id tidak tersedia.")
    store.init_db()
    sync_manifest()
    item = next((x for x in manifest().get("items", []) if x.get("item_id") == item_id), None)
    if item is None:
        raise KeyError(f"Provisioning item tidak terdaftar: {item_id}")
    kind = item.get("kind")
    # Even rows previously marked ready are re-probed idempotently. Healthy
    # environments/checkpoints are reused; missing or corrupt installations are repaired.
    _update_item(item_id, state="running", phase="preparing", progress=1, error=None,
                 increment_attempt=True, finished=False)
    _record_event(item_id, "started", "Provisioning item mulai diproses.")
    try:
        # License/platform policy is evaluated before hardware scheduling so a
        # restricted component is reported as blocked for the correct reason.
        if item.get("license_profile") == "agpl_compatible" and not bool(config().get("allow_agpl_models", False)):
            _update_item(item_id, state="blocked_license", phase="agpl_profile_not_enabled", progress=0,
                         error="Model ini menggunakan AGPL-3.0 dan profil AGPL belum diaktifkan.",
                         result={"license": "AGPL-3.0", "requires_profile": True}, finished=True)
            return {"state": "blocked_license", "reason": "AGPL profile not enabled"}
        allowed, gate_reason, resource_state = _resource_gate(item)
        if not allowed:
            if item.get("requires_windows") and os.name != "nt":
                state, phase = "blocked_platform", "unsupported_platform"
            else:
                state, phase = "deferred_resource", "waiting_for_resource_headroom"
            _update_item(item_id, state=state, phase=phase, progress=0, error=gate_reason,
                         result={"resource_snapshot": resource_state.get("summary"),
                                 "retry": "resource_supervisor_or_next_start"}, finished=True)
            return {"state": state, "reason": gate_reason}
        required_items = list(item.get("requires_items") or ([] if not item.get("requires_item") else [item.get("requires_item")]))
        unavailable = []
        for required_item in required_items:
            if required_item == "torch_mobile_s3d":
                torch_ok, _torch_reason = _probe_environment(Path(sys.executable), ["torch", "torchvision"],
                                                              {**_clean_environment(), "PYTHONPATH": _shared_torch_site()})
                if not torch_ok:
                    unavailable.append(required_item)
                continue
            with store.connect() as con:
                dependency = con.execute("SELECT state FROM uaip_provisioning_items WHERE item_id=?", (required_item,)).fetchone()
            if not dependency or dependency["state"] != "ready":
                unavailable.append(required_item)
        if unavailable:
            _update_item(item_id, state="deferred_resource", phase="waiting_for_dependency",
                         progress=0, error="Menunggu komponen prasyarat: " + ", ".join(unavailable),
                         result={"required_items": unavailable, "retry": "next_provisioning_cycle"}, finished=True)
            return {"state": "deferred_resource", "required_items": unavailable}
        if bool(config().get("offline_mode", False)) and item.get("requires_network", True):
            _update_item(item_id, state="deferred_offline", phase="waiting_for_network_enabled", progress=0,
                         error="Offline mode aktif; file baru tidak diunduh. Instalasi tervalidasi tetap dipakai.",
                         result={"retry": "disable_offline_mode_then_start_provisioning"}, finished=True)
            return {"state": "deferred_offline"}
        # Avoid starting a model/runtime install when the device cannot safely hold it.
        min_ram_gb = float(item.get("min_ram_gb") or 0)
        min_disk_gb = float(item.get("min_free_disk_gb") or 0)
        try:
            import psutil
            available_ram = int(psutil.virtual_memory().available)
        except Exception:
            available_ram = 0
        if min_ram_gb and available_ram and available_ram < min_ram_gb * 1024**3:
            result = {"required_ram_bytes": int(min_ram_gb * 1024**3), "available_ram_bytes": available_ram,
                      "retry": "next_start_or_manual"}
            _update_item(item_id, state="deferred_resource", phase="waiting_for_available_ram", progress=0,
                         error=f"RAM tersedia {available_ram / 1024**3:.1f} GB; komponen memerlukan setidaknya {min_ram_gb:.1f} GB.", result=result, finished=True)
            return {"state": "deferred_resource", **result}
        if min_disk_gb:
            # Check every persistent storage root, including package/model download
            # caches. Custom cache/data roots may live on a different drive from
            # the application runtime, especially on Windows.
            disk_paths = [runtime_root(), cache_root()]
            if kind == "ollama_model":
                disk_paths.append(Path.home() / ".ollama")
            if kind == "coco_dataset":
                disk_paths.append(dataset_root())
            if kind == "torch_checkpoint":
                disk_paths.append(cache_root())
            if kind in {"yolox_model", "yolo11_model", "rtdetrv4_model"} or item_id == "paddle_ocr_runtime":
                disk_paths.append(model_root())
            # Check every actual storage volume touched by the component (runtime,
            # checkpoint/cache, dataset). Repeated paths on the same volume are safe.
            checked = {}
            for disk_path in disk_paths:
                usage = shutil.disk_usage(next((p for p in [disk_path, *disk_path.parents] if p.exists()), disk_path.parent))
                checked[str(disk_path)] = usage.free
            insufficient = [(path, free) for path, free in checked.items() if free < min_disk_gb * 1024**3]
            if insufficient:
                worst_path, free_disk = min(insufficient, key=lambda row: row[1])
                result = {"required_disk_bytes": int(min_disk_gb * 1024**3), "free_disk_bytes": free_disk,
                          "checked_paths": checked, "insufficient_path": worst_path,
                          "retry": "next_start_or_manual"}
                _update_item(item_id, state="deferred_resource", phase="waiting_for_disk_space", progress=0,
                             error=f"Ruang disk pada {worst_path} tersedia {free_disk / 1024**3:.1f} GB; komponen memerlukan setidaknya {min_disk_gb:.1f} GB.", result=result, finished=True)
                return {"state": "deferred_resource", **result}
        if kind == "python_environment":
            result = _run_model_package(item_id, item)
        elif kind == "coco_dataset":
            result = _install_coco_val(item_id, item)
        elif kind == "yolox_model":
            result = _run_yolox(item_id)
        elif kind == "rtdetrv4_model":
            result = _run_rtdetrv4_model(item_id, item)
        elif kind == "torch_suites":
            result = _run_torch_suites(item_id)
        elif kind == "torch_checkpoint":
            result = _run_torch_checkpoint(item_id, item)
        elif kind == "ollama_model":
            result = _run_ollama(item_id)
        elif kind == "yolo11_model":
            result = _run_yolo11(item_id, item)
        else:
            raise ValueError(f"Provisioning kind tidak dikenal: {kind}")
        # Helpers may have recorded a final state already. Preserve it.
        with store.connect() as con:
            final = con.execute("SELECT state FROM uaip_provisioning_items WHERE item_id=?", (item_id,)).fetchone()
        if final and final["state"] == "running":
            _update_item(item_id, state=str((result or {}).get("state") or "ready"), phase="completed", progress=100,
                         result=result if isinstance(result, dict) else {"value": str(result)}, finished=True)
        _record_event(item_id, "completed", "Provisioning task selesai.", result if isinstance(result, dict) else {})
        return result if isinstance(result, dict) else {"result": str(result)}
    except ResourceDeferred as exc:
        _update_item(item_id,state='deferred_resource',phase='yielded_to_resource_guard',error=str(exc),finished=True)
        return {'state':'deferred_resource','reason':str(exc)}
    except Exception as exc:
        message = f"{type(exc).__name__}: {str(exc)[:1400]}"
        _update_item(item_id, state="failed", phase="failed_retryable", error=message,
                     result={"retryable": True, **({"shared_site_policy": 2} if item_id == "yolo11_runtime" else {})}, finished=True)
        _record_event(item_id, "failed", message)
        # Failure stays local to this optional component. Return a value instead of
        # failing the DAG so other models, packages and datasets can continue.
        return {"state": "failed", "error": message, "retryable": True}


RETIRED_GEO_AERIAL_ITEMS = {
    "geospatial_runtime", "indonesia_osm_index", "indonesia_osm_priority_poi",
    "colmap_runtime", "alicevision_runtime", "meshroom_runtime", "opendronemap_runtime",
    "openmvs_runtime", "photogrammetry_runtime", "gdal_runtime", "rasterio_runtime",
    "geopandas_runtime", "shapely_runtime", "pyproj_runtime", "osmnx_runtime",
    "hagdavs_aerial_dataset", "drone_road_aerial_dataset", "uav_road_vehicles_voc",
    "visdrone_det", "visdrone_mot", "visdrone_official", "visdrone2019_det_dataset", "visdrone2019_mot_dataset", "uavdt", "dronevehicle",
    "dota", "jatayu", "vaid", "uavid", "deepglobe", "indonesia_drone_local",
    "songdo_vision_v2", "songdo_vision_v2_train", "songdo_vision_v2_test", "rfdetr_small",
    "dinov2_vits14", "dinov2_small", "depth_anything_v2_small", "rf_detr_nano", "rf_detr_medium_large", "rf_detr_seg", "pidnet_s", "ddrnet", "places365_resnet18",
}

def retire_removed_manifest_tasks() -> int:
    """Cancel persisted tasks for retired GIS/OSM/Aerial Takeout provisioning IDs idempotently."""
    store.init_db()
    now = store.now()
    changed = 0
    with store.connect() as con:
        for item_id in sorted(RETIRED_GEO_AERIAL_ITEMS):
            cur = con.execute(
                "UPDATE uaip_tasks SET status='cancelled', error=?, updated_at=?, finished_at=? "
                "WHERE task_key=? AND status IN ('queued','retry_pending','running','preparing')",
                ('Retired from Rev133.10 GIS/OSM/Aerial Takeout feature set', now, now, item_id),
            )
            changed += max(0, cur.rowcount or 0)
            con.execute(
                "UPDATE uaip_provisioning_items SET state='skipped', phase='retired_rev13310', progress=0, "
                "error='Retired from Rev133.10 GIS/OSM/Aerial Takeout feature set', updated_at=?, finished_at=? WHERE item_id=?",
                (now, now, item_id),
            )
        # Close only provisioning jobs whose tasks are all terminal.
        con.execute(
            "UPDATE uaip_jobs SET status='completed', updated_at=? WHERE workflow_id=? "
            "AND status IN ('queued','running','preparing') AND NOT EXISTS "
            "(SELECT 1 FROM uaip_tasks t WHERE t.job_id=uaip_jobs.job_id "
            "AND t.status IN ('queued','retry_pending','running','preparing'))",
            (now, _PROVISION_WORKFLOW),
        )
    return changed


def replan_pending_provisioning():
    specs={x['item_id']:x for x in manifest().get('items',[])}
    with store.connect() as con:
        for job in con.execute("SELECT job_id FROM uaip_jobs WHERE workflow_id=? AND cancel_requested=0 AND status IN ('queued','running','preparing')",(_PROVISION_WORKFLOW,)).fetchall():
            rows=con.execute("SELECT task_id,task_key,payload_json FROM uaip_tasks WHERE job_id=? AND status IN ('queued','retry_pending')",(job[0],)).fetchall()
            known=[(r,specs.get(store.json_load(r['payload_json'],{}).get('item_id'))) for r in rows]
            if any(spec is None for _,spec in known): continue
            previous=None
            for r,spec in sorted(known,key=lambda pair:int(pair[1].get('priority',50))):
                con.execute('UPDATE uaip_tasks SET depends_json=? WHERE task_id=?',(store.json_dump([previous] if previous else []),r['task_id']))
                previous=r['task_key']


def register_handler(orchestrator) -> None:
    orchestrator.register_handler(_HANDLER, _execute_item)


def _probe_ready_item(item: dict[str, Any]) -> tuple[bool, str | None]:
    """Cheap restart health check; validates persisted assets without reinstalling them."""
    item_id = str(item.get("item_id") or "")
    kind = item.get("kind")
    try:


        if kind == "python_environment":
            spec = item.get("environment") or {}
            runtime_id = str(spec.get("runtime_id") or item_id)
            env_path = runtime_root() / runtime_id
            marker = _read_json(env_path / ".uaip-provision-ready.json", {})
            packages = list(spec.get("packages") or [])
            imports = list(spec.get("imports") or [])
            expected = hashlib.sha256(store.json_dump({"packages": packages, "imports": imports,
                "runtime": spec.get("python", "current"), "preinstall": spec.get("preinstall", []),
                "index_url": spec.get("index_url", "https://pypi.org/simple"),
                "extra_index_urls": spec.get("extra_index_urls", []),
                "no_deps_packages": spec.get("no_deps_packages", []),
                "system_site_packages": bool(spec.get("system_site_packages", False)),
                "use_shared_torch": bool(spec.get("use_shared_torch", False)), **({"shared_site_policy": 2} if spec.get("use_shared_torch") else {})}).encode("utf-8")).hexdigest()
            python = _env_python(env_path)
            if marker.get("spec_hash") != expected or not python.is_file():
                return False, "Runtime marker atau executable hilang/berubah."
            okay, reason = _probe_environment(python, imports, _runtime_environment(spec))
            if not okay:
                return False, reason
            # These composite items include both an environment and pretrained assets.
            # A healthy venv alone is insufficient: if a checkpoint is deleted or
            # corrupted, only this component must be provisioned again.
            if item_id == "paddle_ocr_runtime":
                ready = _read_json(model_root() / "paddleocr" / "english" / "ready.json", {})
                paths = [Path(row.get("path")) for row in ready.get("pretrained_files", []) if row.get("path")]
                valid = ready.get("self_test") == "passed" and bool(paths) and all(p.is_file() for p in paths)
                if valid:
                    valid = all(not row.get("sha256") or _sha256(Path(row["path"])) == row["sha256"]
                                for row in ready.get("pretrained_files", []) if row.get("path"))
                return valid, None if valid else "PaddleOCR environment tersedia, tetapi pretrained assets/manifest tidak valid."
            return True, None
        if kind == "yolo11_model":
            ready = _read_json(model_root() / "yolo11" / "ready.json", {})
            path = Path(ready.get("weights_path") or "")
            valid = ready.get("self_test") == "passed" and path.is_file()
            if valid and ready.get("weights_sha256"):
                valid = _sha256(path) == ready["weights_sha256"]
            return valid, None if valid else "YOLO11 weights/manifest tidak valid."
        if item_id == "rfdetr_small":
            ready = _read_json(model_root() / "rfdetr" / "small" / "ready.json", {})
            checkpoint = Path(ready.get("checkpoint_path") or "")
            valid = ready.get("self_test") == "passed" and checkpoint.is_file()
            if valid and ready.get("model_asset_sha256"):
                valid = _sha256(checkpoint) == ready["model_asset_sha256"]
            return valid, None if valid else "RF-DETR checkpoint/manifest tidak valid."
        if kind == "torch_checkpoint":
            filename = str(item.get("filename") or "")
            if not filename or Path(filename).name != filename:
                return False, "Nama checkpoint tidak valid."
            target = cache_root() / "hub" / "checkpoints" / filename
            verified = _read_json(target.with_name(target.name + ".verified.json"), {})
            valid = target.is_file() and target.stat().st_size >= int(item.get("minimum_bytes") or 1)
            if valid:
                valid = bool(verified.get("sha256")) and _sha256(target) == verified.get("sha256")
            return valid, None if valid else "Checkpoint temporal belum tersedia atau integritasnya berubah."

        if kind == "coco_dataset":
            root = dataset_root() / "coco2017_val"
            archive = root / "archives" / "annotations_trainval2017.zip"
            extracted = root / "annotations"
            marker = _read_json(extracted / ".uaip-extracted.json", {})
            valid = archive.is_file() and bool(marker.get("archive_sha256")) and extracted.is_dir()
            if valid:
                valid = _sha256(archive) == marker.get("archive_sha256")
            if valid:
                actual_files, actual_bytes = _extracted_tree_stats(extracted)
                valid = actual_files == int(marker.get("extracted_files", -1)) and actual_bytes == int(marker.get("extracted_bytes", -1))
            return valid, None if valid else "COCO annotations archive atau extraction tree tidak lengkap/tidak valid."
        if kind == "yolox_model":
            spec = next((row for row in manifest().get("items", []) if row.get("item_id") == item_id), {})
            expected = str(spec.get("sha256") or "").casefold()
            path = model_root() / "object_detection_yolox_2022nov.onnx"
            valid = path.is_file() and len(expected) == 64 and _sha256(path).casefold() == expected
            return valid, None if valid else "YOLOX-S asset belum tersedia atau SHA-256 tidak cocok; runtime forward test dilakukan oleh backend."
        if kind == "rtdetrv4_model":
            spec = next((row for row in manifest().get("items", []) if row.get("item_id") == item_id), {})
            expected = str(spec.get("sha256") or "").casefold()
            path = model_root() / "LibreRTDETRv4s.onnx"
            ready = _read_json(path.with_suffix(".ready.json"), {})
            runtime_python = _env_python(runtime_root() / "onnx")
            valid = (path.is_file() and len(expected) == 64 and _sha256(path).casefold() == expected
                     and int(path.stat().st_size) == int(spec.get("size_bytes") or 0)
                     and ready.get("self_test") == "passed"
                     and ready.get("sha256") == expected
                     and runtime_python.is_file())
            return valid, None if valid else "RT-DETRv4-S belum lolos SHA-256, marker self-test, atau runtime ONNX."
        if kind == "torch_suites":
            layout = resolve_storage_layout()
            env = _clean_environment()
            env["DVP_TORCH_SITE"] = str(layout.torch_site)
            env["TORCH_HOME"] = str(layout.ai_cache / "torch")
            env["DVP_TORCH_PROBE_TRACEBACK"] = "1"
            run = subprocess.run([sys.executable, str(ROOT_DIR / "scripts/ops/torch_runtime_probe.py"), "--cached-pretrained"],
                                 capture_output=True, text=True, timeout=240, env=env)
            valid = run.returncode == 0
            detail = (run.stdout + "\n" + run.stderr)[-1800:]
            return valid, None if valid else detail
        if kind == "ollama_model":
            request = urllib.request.Request("http://127.0.0.1:11434/api/tags", headers={"Accept": "application/json"})
            with urllib.request.urlopen(request, timeout=2) as response:
                body = json.loads(response.read(1024 * 1024).decode("utf-8", errors="replace"))
            from ..config import paths
            saved=_read_json(paths.models/'ollama_bootstrap_status.json',{})
            digest=str(saved.get('model_digest') or '').removeprefix('sha256:')
            valid=bool(saved.get('self_test')=='passed' and saved.get('state')=='ready' and digest and any(str(row.get('name') or row.get('model') or '').split(':')[0]=='moondream' and str(row.get('digest') or '').removeprefix('sha256:')==digest for row in body.get('models',[])))
            return valid, None if valid else "Ollama aktif tetapi Moondream belum terdaftar pada local model store."
        return True, None
    except Exception as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:500]}"


def _transient_probe_failure(item,reason):
    text=str(reason or '').lower()
    # A stopped service does not erase the last validated artifact. Runtime availability is separate.
    return any(x in text for x in ('timeoutexpired','timed out','timeout','memoryerror','out of memory','paging file','winerror 1455','temporarily unavailable','connection refused','winerror 10061','urlerror')) and not any(x in text for x in ('hash mismatch','corrupt','marker missing'))


_READY_PROBE_CACHE = {}

def _probe_ready_item_cached(item):
    key=(str(store.db_path()), str(item.get("item_id")), store.json_dump(item))
    cached=_READY_PROBE_CACHE.get(key)
    if cached and time.monotonic()-cached[0]<1800:
        return cached[1]
    result=_probe_ready_item(item)
    if result[0]:
        if len(_READY_PROBE_CACHE)>100: _READY_PROBE_CACHE.clear()
        _READY_PROBE_CACHE[key]=(time.monotonic(),result)
    return result


_SCHEDULE_LOCK=threading.RLock()

def ensure_provisioning_job(orchestrator=None, *, retry_failed: bool = False, include_item_ids: set[str] | None = None, check_ready: bool = True):
    with _SCHEDULE_LOCK:
        return _ensure_provisioning_job(orchestrator,retry_failed=retry_failed,include_item_ids=include_item_ids,check_ready=check_ready)

def _ensure_provisioning_job(orchestrator=None, *, retry_failed: bool = False,
                            include_item_ids: set[str] | None = None, check_ready: bool = True) -> dict[str, Any] | None:
    """Queue a resumable low-priority DAG exactly once; called on app startup/API action."""
    settings = config()
    if str(settings.get("execution_mode") or "").casefold() == "standalone_worker":
        # The independent control-plane process owns all install/retry work. Do not
        # create a second API-hosted DAG that could race the same environments.
        return None
    if not bool(settings.get("automatic_provisioning", True)) and include_item_ids is None:
        return None
    sync_manifest()
    if orchestrator is None:
        from .orchestrator import get_orchestrator
        orchestrator = get_orchestrator()
    register_handler(orchestrator)
    existing = [j for j in orchestrator.list_jobs(100) if j.get("workflow_id") == _PROVISION_WORKFLOW
                and j.get("status") in {"queued", "running", "preparing", "cancelling"}]
    if existing and not retry_failed and include_item_ids is None:
        return existing[0]  # supervisor waits; explicit retry may append behind all live tasks
    rows = list_items()
    manifest_by_id = {x["item_id"]: x for x in manifest().get("items", [])}
    selected = []
    for row in rows:
        spec = manifest_by_id.get(row["item_id"])
        if spec is None:
            continue  # preserve catalog entries from other revisions; never schedule unknown items
        if include_item_ids is not None and row["item_id"] not in include_item_ids:
            continue
        if row["state"] == "ready":
            if not check_ready:continue
            if _light_policy(spec,config()):continue
            if retry_failed and include_item_ids is None:
                continue  # manual retry incomplete must not re-probe ready components in the API thread
            from .resources import resource_snapshot
            if resource_snapshot()['summary']['available_ram_gb']<3.5: continue
            from .admission import maintenance_slot
            with maintenance_slot() as idle:
                if not idle: continue
                healthy, reason = (_probe_ready_item(spec) if retry_failed else _probe_ready_item_cached(spec))
            if healthy:
                if row.get("phase")=="validated_recheck_deferred":_update_item(row["item_id"],state="ready",phase="revalidated",progress=100)
                continue
            if _transient_probe_failure(spec,reason):
                _record_event(row['item_id'],'health_recheck_deferred',str(reason or 'Temporary probe failure'))
                # A ready row remains last-validated. A separate service restart task
                # must not replace the validation marker or pull the model again.
                due=row.get('phase')!='validated_recheck_deferred' or time.time()-float(row.get('updated_at') or 0)>=300
                if due:
                    _update_item(row['item_id'],phase='validated_recheck_deferred',error=str(reason or 'Temporary probe failure'))
                    if spec.get('kind')=='ollama_model':selected.append({**spec,'recover_service':True})
                continue
            _update_item(row["item_id"], state="degraded", phase="restart_health_probe_failed",
                         error=str(reason or "Health probe gagal; komponen dijadwalkan untuk repair."),
                         result={"repair_on_restart": True}, finished=False)
            row["state"] = "degraded"
        if include_item_ids is not None and row["item_id"] not in include_item_ids:
            continue
        policy=_policy_block(spec)
        if policy and policy[1] in {"optional_lightweight_policy","retired_dataset_policy"} and row["state"]!="ready":
            if row.get("phase")!=policy[1]:_update_item(row["item_id"],state=policy[0],phase=policy[1],error=policy[2],finished=True)
            continue
        if not spec.get("automatic", True) and row["item_id"] not in operator_enabled_item_ids():
            continue
        if row["state"] == "ready":
            continue
        if row["state"] == "blocked_license" and not retry_failed:
            continue
        if row["state"] == "deferred_offline" and not bool(config().get("offline_mode", False)):
            selected.append(spec)
            continue
        if row["state"] == "skipped" and not retry_failed:
            env_disabled = (row["item_id"] == "ollama_moondream_vision" and os.environ.get("DVP_DISABLE_OLLAMA_AUTO_BOOTSTRAP", "0") == "1") or (row["item_id"] == "torch_mobile_s3d" and os.environ.get("DVP_DISABLE_OPTIONAL_NEURAL", "0") == "1")
            if not env_disabled:
                selected.append(spec)
            continue
        if row["state"] == "blocked_platform" and not retry_failed:
            continue
        if row["state"] == "degraded" and not retry_failed:
            # A degraded optional runtime gets another chance on the next app start.
            selected.append(spec)
            continue
        if row["state"] == "deferred_resource":
            retry_after = _resource_retry_delay(row)
            if time.time() - float(row.get("updated_at") or 0) < retry_after:
                continue
            if not _policy_block(spec):
                missing=[] if spec.get("asset_stage") and spec.get("item_id")!="rfdetr_small" and not _asset_prepared(spec) else _unready_dependencies(spec)
                if missing:
                    if row.get("phase")!="waiting_for_dependency":
                        _update_item(row["item_id"],phase="waiting_for_dependency",error="Menunggu komponen prasyarat: "+", ".join(missing),result={"required_items":missing})
                    continue
                eligible, reason, snapshot = _resource_gate(_preparation_spec(spec))
                if not eligible and not _reusable_cache_hint(spec):
                    if row.get("phase")!="waiting_for_resource_headroom":
                        _update_item(row["item_id"],phase="waiting_for_resource_headroom",error=reason,result={"resource_snapshot":snapshot.get("summary")})
                    continue
            selected.append(spec)
            continue
        if row["state"] == "failed":
            if row["item_id"] == "yolo11_runtime" and not (row.get("result") or {}).get("shared_site_policy"):
                selected.append(spec)
                continue
            if retry_failed:
                selected.append(spec)
                continue
            retry_delay = _transient_failure_retry_delay(row, config())
            if retry_delay is not None and time.time() - float(row.get("updated_at") or 0) >= retry_delay:
                selected.append(spec)
            continue
        if row["state"] in {"interrupted", "pending"}:
            selected.append(spec)
            continue
        selected.append(spec)
    if not selected:
        return existing[0] if existing else None
    existing_task_states = {t.get("task_key"): t.get("status") for t in existing[0].get("tasks", [])} if existing else {}
    tasks = []
    previous = None
    live_dependencies = [t["task_key"] for t in existing[0].get("tasks",[]) if t.get("status") in {"queued","retry_pending","running"}] if existing else []
    for item in sorted(selected, key=lambda x: int(x.get("priority",50))):
        base_key = item["item_id"]
        prior_task_state = existing_task_states.get(base_key)
        if prior_task_state in {"queued", "retry_pending", "running"} or any(t.get("payload", {}).get("item_id") == base_key and t.get("status") in {"queued", "retry_pending", "running"} for j in existing for t in j.get("tasks", [])):
            # This component is already represented by a live task in the current
            # DAG; do not create a duplicate download or install process.
            continue
        key = base_key
        if prior_task_state is not None:
            # A failed/degraded component may have a completed task in the live DAG.
            # Use a unique task key while retaining canonical item_id in the payload.
            key = f"{base_key}__retry_{store.new_id('attempt')}"
        deps = [previous] if previous else live_dependencies
        tasks.append({"task_key": key, "title": item["title"], "handler": _HANDLER,
                      "worker_pool": item.get("worker_pool", "io"), "depends_on": deps,
                      "payload": {"item_id": item["item_id"], **({"recover_service":True} if item.get("recover_service") else {})}, "max_attempts": 1})
        previous = key
    if not tasks:
        return existing[0] if existing else None
    if existing:
        if existing[0].get("status") == "cancelling":
            raise RuntimeError("Provisioning workflow sedang dibatalkan. Ulangi setelah pembatalan selesai.")
        return orchestrator.append_tasks(existing[0]["job_id"], tasks)
    return orchestrator.create_job(_PROVISION_WORKFLOW, "UAIP automatic first-run provisioning", tasks,
        payload={"manifest_version": manifest().get("manifest_version"), "mode": "retry" if retry_failed else "startup"},
        priority=int(manifest().get("workflow_priority", 65)), source_module="uaip_provisioning")




def _transient_failure_retry_delay(row: dict[str, Any], settings: dict[str, Any]) -> int | None:
    """Return retry delay only for likely transient network failures.

    Permanent failures (checksum, license, unsupported platform, invalid model,
    dependency conflict) remain visible and are not blindly retried forever.
    """
    if not bool(settings.get("automatic_transient_failure_retries", True)):
        return None
    if not bool((row.get("result") or {}).get("retryable", False)):
        return None
    error = str(row.get("error") or "").casefold()
    if any(x in error for x in ("certificate_verify_failed", "hostname mismatch", "certificate verify failed")):
        return None  # TLS identity errors require verified source/network repair
    transient_markers = (
        "urlerror", "timeout", "timed out", "connectionreset", "connection reset",
        "connectionaborted", "connection aborted", "connectionrefused", "connection refused",
        "temporary failure", "name or service not known", "getaddrinfo failed",
        "remote end closed", "remotedisconnected", "http error 408", "http error 425",
        "http error 429", "http error 500", "http error 502", "http error 503",
        "http error 504", "sslwantread", "network is unreachable", "no route to host",
        "eai_again", "dns"
    )
    if not any(marker in error for marker in transient_markers):
        return None
    attempt = max(1, int(row.get("attempt") or 1))
    base = max(300, int(settings.get("transient_failure_retry_seconds", 300)))
    maximum = max(base, int(settings.get("transient_failure_retry_max_seconds", 28800)))
    return min(maximum, base * (2 ** min(attempt - 1, 8)))


def start_resource_supervisor(orchestrator=None, *, interval_seconds: int | None = None) -> None:
    """Retry resource-deferred and transient network failures in background.

    It never retries license/integrity/platform failures blindly, and the
    orchestrator deduplicates each component against already-live DAG tasks.
    """
    global _RESOURCE_SUPERVISOR_THREAD
    with _RESOURCE_SUPERVISOR_LOCK:
        if _RESOURCE_SUPERVISOR_THREAD is not None and _RESOURCE_SUPERVISOR_THREAD.is_alive():
            return
        _RESOURCE_SUPERVISOR_STOP.clear()
        settings = config()
        interval = max(30, int(interval_seconds or settings.get("resource_watch_interval_seconds", 60)))
        def watch() -> None:
            while not _RESOURCE_SUPERVISOR_STOP.wait(interval):
                try:
                    rows = list_items()
                    now = time.time()
                    overdue_ids = {
                        str(row["item_id"]) for row in rows
                        if row.get("state") == "deferred_resource"
                        and now - float(row.get("updated_at") or 0) >= _resource_retry_delay(row)
                    }
                    live_settings = config()
                    for row in rows:
                        if row.get("state") != "failed":
                            continue
                        delay = _transient_failure_retry_delay(row, live_settings)
                        if delay is not None and now - float(row.get("updated_at") or 0) >= delay:
                            overdue_ids.add(str(row["item_id"]))
                    overdue_ids.update(str(row["item_id"]) for row in rows if row.get("state") in {"pending","interrupted"} or (row.get("state")=="skipped" and row.get("phase")=="optional_lightweight_policy" and not _light_policy(row["manifest"],live_settings)))
                    if overdue_ids:
                        ensure_provisioning_job(orchestrator, retry_failed=False,
                            include_item_ids=overdue_ids)
                    elif not any(_admission_status()[k] for k in ("active_slots","production_waiters","background_waiters")):
                        # Startup may have skipped health probes while production was busy.
                        # Probe at idle only; successful probes are cached.
                        ensure_provisioning_job(orchestrator)
                except Exception:
                    _LOG.exception("Provisioning supervisor retry failed")
        _RESOURCE_SUPERVISOR_THREAD = threading.Thread(target=watch, name="uaip-resource-supervisor", daemon=True)
        _RESOURCE_SUPERVISOR_THREAD.start()


def stop_resource_supervisor() -> None:
    global _RESOURCE_SUPERVISOR_THREAD
    _RESOURCE_SUPERVISOR_STOP.set()
    with _RESOURCE_SUPERVISOR_LOCK:
        thread = _RESOURCE_SUPERVISOR_THREAD
        _RESOURCE_SUPERVISOR_THREAD = None
    if thread and thread.is_alive():
        thread.join(timeout=2)


def retry_item(orchestrator, item_id: str) -> dict[str, Any]:
    sync_manifest()
    items = {x["item_id"]: x for x in manifest().get("items", [])}
    if item_id not in items:
        raise KeyError(item_id)
    with store.connect() as con:
        row = con.execute("SELECT state FROM uaip_provisioning_items WHERE item_id=?", (item_id,)).fetchone()
    if not row:
        raise KeyError(item_id)
    if row["state"] == "ready":
        return {"state": "ready", "message": "Komponen sudah siap; tidak ada instalasi ulang."}
    if row["state"] == "running":
        return {"state": "running", "message": "Komponen sedang diproses; retry duplikat ditolak."}
    blocked=_policy_block(items[item_id])
    if blocked:return {"state":blocked[0],"message":blocked[2]}
    with store.connect() as con:
        updated=con.execute("UPDATE uaip_provisioning_items SET state='pending',phase='retry_requested',progress=0,error=NULL,finished_at=NULL,updated_at=? WHERE item_id=? AND state NOT IN ('running','ready')",
                    (store.now(), item_id))
        if updated.rowcount==0:
            return {"state":"already_running_or_ready","message":"Komponen sudah berjalan atau siap; retry duplikat ditolak."}
    if str(config().get("execution_mode") or "").casefold() == "standalone_worker":
        worker = launch_standalone_worker()
        return {"state": "worker_started" if worker.get("state") == "requested" else "worker_start_failed",
                "worker": worker, "item_id": item_id}
    return ensure_provisioning_job(orchestrator, retry_failed=True, include_item_ids={item_id}) or {"state": "nothing_to_queue"}
