"""Automatic Multi-PC Compiler failover over signed folder exchange.

Each PC keeps its own SQLite registry. A fenced coordinator lease is elected over
atomic SMB directory claims; signed job projections are restored locally after
promotion. Workers render only after verified lease/fencing and project receipt.
MP4 return is checksum + ffprobe + decode-QA gated. Replica cleanup waits for the
origin's durable acknowledgement. SMB exchange is near-real-time polling, not a
shared database or continuous media stream.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

from ..core.config import paths
from . import multipc as m, cluster_continuity as cc, project_transfer as pt, job_registry as registry

log = logging.getLogger(__name__)
_STOP = threading.Event()
_THREAD = None
_LOCK = threading.RLock()
_ACTIVE: set[str] = set()
_STATE: dict = {"state": "not_started", "remote_execution_enabled": False,
                "artifact_return_enabled": False, "automatic_failback_enabled": False,
                "replica_lifecycle_enabled": False}
_ID = re.compile(r"[0-9a-f]{32}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")


def _history_root() -> Path:
    root = paths.data / "multipc" / "remote-execution"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_file(path: Path, parent: Path) -> bool:
    try:
        path = Path(path); parent = Path(parent)
        if path.is_symlink() or not path.is_file():
            return False
        if getattr(path.lstat(), "st_file_attributes", 0) & 0x400:
            return False
        return path.resolve().is_relative_to(parent.resolve())
    except (OSError, ValueError, RuntimeError):
        return False


def _copy_atomic(source: Path, target: Path, expected_sha: str, expected_size: int) -> None:
    source = Path(source); target = Path(target)
    if not _SHA.fullmatch(str(expected_sha)) or not source.is_file() or source.is_symlink():
        raise ValueError("Artifact sumber tidak aman.")
    if source.stat().st_size != int(expected_size) or _digest(source) != expected_sha:
        raise ValueError("Checksum/ukuran artifact sumber tidak cocok.")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if _safe_file(target, target.parent) and target.stat().st_size == expected_size and _digest(target) == expected_sha:
            return
        raise ValueError("Artifact tujuan sudah ada tetapi isinya berbeda; tidak ditimpa.")
    tmp = target.with_name("." + target.name + "." + uuid.uuid4().hex + ".partial")
    try:
        with source.open("rb") as src, tmp.open("xb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
            dst.flush(); os.fsync(dst.fileno())
        if tmp.stat().st_size != expected_size or _digest(tmp) != expected_sha:
            raise ValueError("Verifikasi salinan artifact gagal.")
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _response_ok(response: dict) -> dict:
    if not response or response.get("ok") is not True or not isinstance(response.get("job"), dict):
        raise ValueError((response or {}).get("message") or "Mutasi job registry ditolak coordinator.")
    return response["job"]


def _marker(cfg, transfer_id):
    folder = pt._path(cfg, transfer_id)
    marker_path = folder / "remote-execution.json"
    try:
        if folder.is_symlink() or marker_path.is_symlink() or getattr(folder.lstat(), "st_file_attributes", 0) & 0x400:
            return None
    except OSError:
        return None
    marker = cc.verified(marker_path, cfg)
    if not marker or marker.get("epoch") != cfg["epoch"] or marker.get("transfer_id") != transfer_id:
        return None
    if marker.get("mode") != "automatic_failover_render":
        return None
    return marker


def _registry_row(cfg, job_id):
    status = registry.status(cfg)
    if status.get("state") != "available":
        return None
    return next((r for r in status.get("jobs", []) if r.get("id") == job_id), None)


def _write_progress(cfg, folder, payload):
    body = {"epoch": cfg["epoch"], "updated_at": time.time(), **payload}
    m._atomic(folder / "remote-progress.json", cc.envelope(body, cfg))


def _render_worker_job(cfg, transfer_id: str, job_row: dict) -> None:
    """Execute one already leased replica, renew lease, then publish signed MP4."""
    folder = pt._path(cfg, transfer_id)
    local_project_id = None
    render_id = None
    output_path = None
    fence = int(job_row.get("fence") or 0)
    origin = str(job_row.get("origin") or "")
    try:
        from ..compiler import store, render
        marker = _marker(cfg, transfer_id)
        transfer_dir, manifest = pt._manifest(cfg, transfer_id)
        if not marker or manifest.get("target") != cfg["self"] or manifest.get("sender") != origin:
            raise ValueError("Snapshot/marker bukan milik job failover ini.")
        state_path = folder / "worker-state.json"
        saved = cc.verified(state_path, cfg) or {}
        if saved.get("executor") in (None, cfg["self"]):
            local_project_id = saved.get("replica_project_id")
        if saved.get("executor") == cfg["self"] and saved.get("render_id"):
            previous_id = str(saved.get("render_id"))
            try:
                previous_render = render.get_job(previous_id)
                previous_status = previous_render.get("status")
                if previous_status == "done":
                    # A completed output from the same immutable snapshot can be
                    # reused under the new fence after SHA/ffprobe verification.
                    render_id = previous_id
                    output_path = saved.get("output_path")
                elif previous_status in ("queued", "running"):
                    # A prior worker may still be rendering after its lease expired.
                    # Stop that stale process before starting under the new fence.
                    try: render.cancel(previous_id)
                    except Exception: pass
            except Exception:
                pass
        if not local_project_id:
            restored = pt.restore(transfer_id)
            local_project_id = restored["id"]
        project = store.get_project(local_project_id)
        if not render_id:
            render_job = render.start_render(local_project_id, project.get("export") or {}, None)
            render_id = render_job["id"]
            output_path = render_job.get("output_path")
        # Persist the current fencing token even when reusing a completed render
        # from this same immutable snapshot after a lease renewal/takeover.
        m._atomic(state_path, cc.envelope({"epoch": cfg["epoch"], "transfer_id": transfer_id,
            "executor": cfg["self"], "origin": origin, "fence": fence,
            "replica_project_id": local_project_id, "render_id": render_id,
            "output_path": output_path, "created_at": time.time()}, cfg))
        last_renew = 0.0
        last_progress = 0.0
        while True:
            job = render.get_job(render_id)
            now = time.monotonic()
            if now - last_renew >= 35.0:
                try:
                    response = registry.submit_wait(cfg, {"op": "renew", "job_id": transfer_id, "fence": fence}, timeout=70)
                    _response_ok(response)
                except Exception:
                    # Lost lease/coordinator response means this worker must stop;
                    # never let an unfenced render publish after a takeover.
                    try: render.cancel(render_id)
                    except Exception: pass
                    raise
                last_renew = time.monotonic()
            if now - last_progress >= 5.0:
                _write_progress(cfg, folder, {"transfer_id": transfer_id, "origin": origin,
                    "executor": cfg["self"], "fence": fence, "state": job.get("status"),
                    "progress": float(job.get("progress") or 0), "message": str(job.get("message") or "")[:180],
                    "render_id": render_id})
                last_progress = now
            if job.get("status") not in ("queued", "running"):
                break
            time.sleep(3.0)
        if job.get("status") != "done":
            registry.submit_wait(cfg, {"op": "release", "job_id": transfer_id, "fence": fence}, timeout=70)
            _write_progress(cfg, folder, {"transfer_id": transfer_id, "origin": origin,
                "executor": cfg["self"], "fence": fence, "state": "retry", "message": str(job.get("error") or job.get("message") or "Render gagal")[:300]})
            return
        output_path = render.output_file(render_id)
        source = Path(output_path)
        if not source.is_file() or source.is_symlink():
            raise ValueError("MP4 hasil render tidak tersedia sebagai file reguler.")
        digest = _digest(source); size = source.stat().st_size
        result_file = folder / f"remote-result-{fence}.mp4"
        if result_file.exists():
            if not _safe_file(result_file, folder) or result_file.stat().st_size != size or _digest(result_file) != digest:
                raise ValueError("Artifact lama berbeda; tidak ditimpa.")
        else:
            pt._safe_copy(source, result_file, digest)
        from ..compiler import media
        info = media.probe_any(str(result_file))
        expected_duration = float(marker.get("expected_duration") or 0)
        if not info.get("has_video") or not info.get("duration") or (expected_duration and abs(float(info["duration"]) - expected_duration) > 0.25):
            raise ValueError("MP4 hasil render gagal validasi stream/durasi.")
        # The durable registry marks completion only after the verified MP4 is in
        # the shared exchange. The checkpoint is the artifact SHA-256.
        finish = registry.submit_wait(cfg, {"op": "finish", "job_id": transfer_id,
            "fence": fence, "checkpoint": digest}, timeout=70)
        _response_ok(finish)
        artifact = {"epoch": cfg["epoch"], "transfer_id": transfer_id, "origin": origin,
            "executor": cfg["self"], "fence": fence, "filename": result_file.name,
            "sha256": digest, "size": size, "duration": float(info["duration"]),
            "width": info.get("width"), "height": info.get("height"), "fps": info.get("fps"),
            "video_codec": info.get("vcodec"), "audio_codec": info.get("acodec"),
            "render_id": render_id, "completed_at": time.time(), "qa": "ffprobe_stream_and_duration_passed"}
        m._atomic(folder / "artifact.json", cc.envelope(artifact, cfg))
        _write_progress(cfg, folder, {"transfer_id": transfer_id, "origin": origin,
            "executor": cfg["self"], "fence": fence, "state": "artifact_ready", "progress": 1.0,
            "sha256": digest})
    except Exception as exc:
        log.exception("Remote Compiler failover %s gagal", transfer_id)
        if render_id:
            try:
                from ..compiler import render
                render.cancel(render_id)
            except Exception:
                pass
        _write_progress(cfg, folder, {"transfer_id": transfer_id, "origin": origin,
            "executor": cfg["self"], "fence": fence, "state": "failed", "error_type": type(exc).__name__,
            "message": str(exc)[:350]})
        try:
            registry.submit_wait(cfg, {"op": "release", "job_id": transfer_id, "fence": fence}, timeout=40)
        except Exception:
            pass
    finally:
        with _LOCK:
            _ACTIVE.discard(transfer_id)


def _recover_completed_artifact(cfg, transfer_id: str, row: dict) -> bool:
    """Rebuild artifact.json after a worker restart in the finish/publish window."""
    folder = pt._path(cfg, transfer_id)
    if cc.verified(folder / "artifact.json", cfg):
        return True
    state = cc.verified(folder / "worker-state.json", cfg) or {}
    if state.get("transfer_id") != transfer_id or state.get("executor") != cfg["self"]:
        return False
    fence = int(row.get("fence") or 0)
    if int(state.get("fence") or -1) != fence or not state.get("render_id"):
        return False
    from ..compiler import render, media
    job = render.get_job(str(state["render_id"]))
    if job.get("status") != "done":
        return False
    output = Path(render.output_file(str(state["render_id"])))
    if not output.is_file() or output.is_symlink():
        return False
    digest = _digest(output)
    if digest != row.get("checkpoint"):
        raise ValueError("Checkpoint registry berbeda dari hash hasil render lokal.")
    size = output.stat().st_size
    result_file = folder / f"remote-result-{fence}.mp4"
    if result_file.exists():
        if not _safe_file(result_file, folder) or result_file.stat().st_size != size or _digest(result_file) != digest:
            raise ValueError("Artifact fence lama tidak cocok pada pemulihan publish.")
    else:
        pt._safe_copy(output, result_file, digest)
    info = media.probe_any(str(result_file))
    if not info.get("has_video") or not info.get("duration"):
        raise ValueError("Artifact hasil pemulihan tidak lolos ffprobe.")
    artifact = {"epoch": cfg["epoch"], "transfer_id": transfer_id,
        "origin": row.get("origin"), "executor": cfg["self"], "fence": fence,
        "filename": result_file.name, "sha256": digest, "size": size,
        "duration": float(info["duration"]), "width": info.get("width"),
        "height": info.get("height"), "fps": info.get("fps"),
        "video_codec": info.get("vcodec"), "audio_codec": info.get("acodec"),
        "render_id": state["render_id"], "completed_at": time.time(),
        "qa": "ffprobe_stream_and_duration_passed_recovered_after_restart"}
    m._atomic(folder / "artifact.json", cc.envelope(artifact, cfg))
    return True


def _cleanup_replica(cfg, transfer_id: str, folder: Path, receipt: dict) -> bool:
    """Delete only the verified temporary Compiler replica after origin failback."""
    state = cc.verified(folder / "worker-state.json", cfg) or {}
    artifact = cc.verified(folder / "artifact.json", cfg) or {}
    if state.get("transfer_id") != transfer_id or state.get("executor") != cfg["self"]:
        return False
    if receipt.get("executor") != cfg["self"] or receipt.get("transfer_id") != transfer_id:
        return False
    if receipt.get("sha256") != artifact.get("sha256"):
        return False
    from ..compiler import store
    media_root = store.dirs()["media"] / ("continuity_" + transfer_id)
    cleanup_path = folder / "replica-cleanup.json"
    cleanup = cc.verified(cleanup_path, cfg) or {}
    if not cleanup:
        project_id = state.get("replica_project_id")
        try:
            project = store.get_project(project_id) if project_id else None
        except Exception:
            project = None
        media_rows = []
        if project:
            for item in project.get("media", []):
                mid = item.get("id")
                entry = store.all_media().get(mid) or {}
                raw_path = Path(entry.get("path") or "")
                if mid and raw_path.is_file() and _safe_file(raw_path, media_root):
                    media_rows.append({"id": mid, "path": str(raw_path)})
        cleanup = {"epoch": cfg["epoch"], "transfer_id": transfer_id,
            "executor": cfg["self"], "project_id": project_id, "media": media_rows,
            "media_root": str(media_root), "output_path": state.get("output_path"),
            "sha256": receipt.get("sha256"), "created_at": time.time()}
        m._atomic(cleanup_path, cc.envelope(cleanup, cfg))
    project_id = cleanup.get("project_id")
    if project_id:
        try: store.delete_project(project_id)
        except Exception: pass
    for item in cleanup.get("media", []):
        mid = item.get("id")
        raw_path = Path(item.get("path") or "")
        if raw_path.is_file() and _safe_file(raw_path, media_root):
            raw_path.unlink(missing_ok=True)
        if mid and not store.media_in_use(mid):
            store.forget_media(mid)
    if media_root.exists() and not media_root.is_symlink() and media_root.resolve().parent == store.dirs()["media"].resolve():
        shutil.rmtree(media_root, ignore_errors=True)
    output = Path(str(cleanup.get("output_path") or ""))
    render_root = store.dirs()["renders"].resolve()
    try:
        if output.is_file() and output.resolve().is_relative_to(render_root) and _digest(output) == receipt.get("sha256"):
            output.unlink(missing_ok=True)
    except (OSError, ValueError, RuntimeError):
        pass
    artifact_name = str(artifact.get("filename") or "")
    if re.fullmatch(r"remote-result-[1-9][0-9]*\.mp4", artifact_name):
        candidate = folder / artifact_name
        if _safe_file(candidate, folder):
            candidate.unlink(missing_ok=True)
    m._atomic(folder / "replica-cleaned.json", cc.envelope({"epoch": cfg["epoch"],
        "transfer_id": transfer_id, "executor": cfg["self"], "at": time.time(),
        "verified_return_sha256": receipt.get("sha256")}, cfg))
    return True


def _origin_failback(cfg, transfer_id: str, folder: Path, manifest: dict) -> dict | None:
    artifact = cc.verified(folder / "artifact.json", cfg)
    if not artifact or artifact.get("transfer_id") != transfer_id or artifact.get("origin") != cfg["self"]:
        return None
    filename = str(artifact.get("filename") or "")
    if artifact.get("executor") != manifest.get("target") or not re.fullmatch(r"remote-result-[1-9][0-9]*\.mp4", filename):
        raise ValueError("Identitas artifact remote tidak sesuai manifest.")
    row = _registry_row(cfg, transfer_id)
    if not row or row.get("state") != "done" or row.get("executor") != artifact.get("executor") or int(row.get("fence") or 0) != int(artifact.get("fence") or -1):
        raise ValueError("Job registry belum mengesahkan fence dan status selesai.")
    source = folder / filename
    if not _safe_file(source, folder):
        raise ValueError("File artifact tidak aman atau belum tersedia.")
    digest = str(artifact.get("sha256") or "")
    size = int(artifact.get("size") or -1)
    if not _SHA.fullmatch(digest) or source.stat().st_size != size or _digest(source) != digest:
        raise ValueError("Checksum artifact remote tidak cocok.")
    from ..compiler import media
    info = media.probe_any(str(source))
    expected = float(manifest.get("project", {}).get("duration") or 0)
    if not info.get("has_video") or not info.get("duration") or (expected and abs(float(info["duration"]) - expected) > 0.25):
        raise ValueError("Validasi ffprobe hasil failback gagal.")
    # Full decode QA before publishing to the origin's final export directory.
    from .video_service import ffmpeg_exe, run_cmd
    check = run_cmd([ffmpeg_exe(), "-v", "error", "-xerror", "-i", str(source), "-map", "0:v:0", "-f", "null", "-"], timeout=1800)
    if check.returncode:
        raise ValueError("Decode QA MP4 failback gagal.")
    from ..compiler import store
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(manifest.get("project", {}).get("name") or "Compiler"))[:80].strip("._-") or "Compiler"
    target_dir = paths.exports / "multipc_failback"
    target_name = f"{safe_name}_{transfer_id[:8]}_REMOTE.mp4"
    target = target_dir / target_name
    _copy_atomic(source, target, digest, size)
    receipt = {"epoch": cfg["epoch"], "transfer_id": transfer_id, "origin": cfg["self"],
        "executor": artifact["executor"], "fence": artifact["fence"], "sha256": digest,
        "size": size, "returned_filename": target.name, "returned_at": time.time(),
        "qa": "checksum_ffprobe_duration_full_decode_passed"}
    m._atomic(folder / "return.json", cc.envelope(receipt, cfg))
    # Staging media may be removed only after a durable return receipt exists.
    try:
        pt.cleanup(transfer_id)
    except Exception as exc:
        log.warning("Replica staging cleanup tertunda %s: %s", transfer_id, type(exc).__name__)
    state = {"transfer_id": transfer_id, "state": "returned", "target": str(target),
             "sha256": digest, "size": size, "returned_at": receipt["returned_at"],
             "executor": artifact["executor"], "fence": artifact["fence"]}
    m._atomic(_history_root() / f"{transfer_id}.json", state)
    return state


def _worker_tick(cfg):
    status = registry.status(cfg)
    if status.get("state") != "available":
        return
    for row in status.get("jobs", [])[:100]:
        jid = str(row.get("id") or "")
        if not _ID.fullmatch(jid) or row.get("origin") == cfg["self"]:
            continue
        if row.get("state") == "done" and row.get("executor") == cfg["self"]:
            try:
                _recover_completed_artifact(cfg, jid, row)
            except Exception as exc:
                log.warning("Pemulihan artifact selesai %s tertunda: %s", jid, type(exc).__name__)
            continue
        if row.get("state") not in ("queued", "running"):
            continue
        if row.get("executor") == cfg["self"] and float(row.get("expires") or 0) > time.time():
            continue
        if row.get("expires", 0) and float(row.get("expires") or 0) > time.time():
            continue
        marker = _marker(cfg, jid)
        if not marker or marker.get("target") != cfg["self"] or marker.get("origin") != row.get("origin"):
            continue
        hb = cc.verified(cc.root(cfg) / "heartbeat" / (str(row.get("origin")) + ".json"), cfg)
        if not hb or hb.get("pc") != row.get("origin") or time.time() - float(hb.get("at") or 0) <= cc.STALE:
            continue
        with _LOCK:
            if jid in _ACTIVE:
                continue
            _ACTIVE.add(jid)
        try:
            folder, manifest = pt._manifest(cfg, jid)
            if manifest.get("target") != cfg["self"] or manifest.get("sender") != row.get("origin"):
                raise ValueError("Snapshot tidak ditujukan ke worker ini.")
            receipt = cc.verified(folder / "receipt.json", cfg)
            if not receipt:
                # Materialize and verify the local replica before requesting the
                # lease; the coordinator accepts claims only with this receipt.
                restored = pt.restore(jid)
                m._atomic(folder / "worker-state.json", cc.envelope({"epoch": cfg["epoch"],
                    "transfer_id": jid, "executor": cfg["self"], "origin": row["origin"],
                    "replica_project_id": restored["id"], "replica_ready_at": time.time()}, cfg))
                receipt = cc.verified(folder / "receipt.json", cfg)
            if not receipt or receipt.get("target") != cfg["self"] or receipt.get("manifest_hmac") != m._sign(manifest, cfg):
                raise ValueError("Replica belum selesai diverifikasi di PC worker.")
            claim = registry.submit_wait(cfg, {"op": "claim", "job_id": jid,
                "manifest": m._sign(manifest, cfg), "transfer_id": jid,
                "capabilities": registry.local_capabilities()}, timeout=85)
            job = _response_ok(claim)
            thread = threading.Thread(target=_render_worker_job, args=(cfg, jid, job),
                                      name="remote-render-" + jid[:8], daemon=True)
            thread.start()
        except Exception as exc:
            with _LOCK:
                _ACTIVE.discard(jid)
            log.warning("Remote job %s belum dapat diklaim: %s", jid, type(exc).__name__)


def _origin_tick(cfg):
    root = pt._root(cfg)
    if not root.is_dir():
        return
    for folder in sorted(root.iterdir(), key=lambda p: p.name):
        if not folder.is_dir() or folder.is_symlink() or getattr(folder.lstat(), "st_file_attributes", 0) & 0x400 or not _ID.fullmatch(folder.name):
            continue
        try:
            _transfer_dir, manifest = pt._manifest(cfg, folder.name)
            if manifest.get("sender") != cfg["self"] or manifest.get("target") == cfg["self"]:
                continue
            if not _marker(cfg, folder.name):
                continue
            existing_return = cc.verified(folder / "return.json", cfg)
            if existing_return:
                if existing_return.get("origin") == cfg["self"]:
                    returned = paths.exports / "multipc_failback" / str(existing_return.get("returned_filename") or "")
                    if (_safe_file(returned, paths.exports / "multipc_failback")
                            and returned.stat().st_size == int(existing_return.get("size") or -1)
                            and _digest(returned) == existing_return.get("sha256")):
                        m._atomic(_history_root() / f"{folder.name}.json", {
                            "transfer_id": folder.name, "state": "returned", "target": str(returned),
                            "sha256": existing_return.get("sha256"), "size": existing_return.get("size"),
                            "returned_at": existing_return.get("returned_at"),
                            "executor": existing_return.get("executor"), "fence": existing_return.get("fence")})
                        try: pt.cleanup(folder.name)
                        except Exception: pass
                continue
            _origin_failback(cfg, folder.name, folder, manifest)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            # No cleanup or source mutation on incomplete/invalid return.
            log.info("Failback %s menunggu validasi: %s", folder.name, type(exc).__name__)


def _worker_cleanup_tick(cfg):
    root = pt._root(cfg)
    if not root.is_dir():
        return
    for folder in sorted(root.iterdir(), key=lambda p: p.name):
        if not folder.is_dir() or folder.is_symlink() or getattr(folder.lstat(), "st_file_attributes", 0) & 0x400 or not _ID.fullmatch(folder.name):
            continue
        try:
            _transfer_dir, manifest = pt._manifest(cfg, folder.name)
            if manifest.get("target") != cfg["self"]:
                continue
            receipt = cc.verified(folder / "return.json", cfg)
            if not receipt:
                continue
            cleaned = cc.verified(folder / "replica-cleaned.json", cfg)
            if cleaned:
                continue
            _cleanup_replica(cfg, folder.name, folder, receipt)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            log.info("Replica cleanup %s menunggu validasi: %s", folder.name, type(exc).__name__)


def tick():
    cfg = m.configuration()
    if cfg.get("mode") != "folder":
        with _LOCK:
            _STATE.update({"state": "independent", "remote_execution_enabled": False,
                "artifact_return_enabled": False, "automatic_failback_enabled": False,
                "replica_lifecycle_enabled": False, "active_workers": len(_ACTIVE)})
        return
    exchange = cc.root(cfg)
    try:
        exchange.mkdir(parents=True, exist_ok=True)
        probe = exchange / (".peer-write-test-" + cfg["self"] + "-" + uuid.uuid4().hex)
        with probe.open("xb") as handle:
            handle.write(str(time.time()).encode("ascii")); handle.flush(); os.fsync(handle.fileno())
        probe.unlink(missing_ok=True)
    except OSError as exc:
        with _LOCK:
            _STATE.update({"state": "exchange_unavailable", "remote_execution_enabled": False,
                "artifact_return_enabled": False, "automatic_failback_enabled": False,
                "replica_lifecycle_enabled": False, "active_workers": len(_ACTIVE),
                "error_type": type(exc).__name__, "last_tick": time.time()})
        return
    authority = registry.status(cfg)
    if authority.get("state") != "available":
        with _LOCK:
            _STATE.update({"state": "waiting_coordinator", "remote_execution_enabled": False,
                "artifact_return_enabled": False, "automatic_failback_enabled": False,
                "replica_lifecycle_enabled": False, "active_workers": len(_ACTIVE),
                "coordinator_state": authority.get("state"), "last_tick": time.time()})
        return
    _worker_tick(cfg)
    _origin_tick(cfg)
    _worker_cleanup_tick(cfg)
    with _LOCK:
        _STATE.update({"state": "active", "remote_execution_enabled": True,
            "artifact_return_enabled": True, "automatic_failback_enabled": True,
            "replica_lifecycle_enabled": True, "active_workers": len(_ACTIVE),
            "execution_scope": "selected_compiler_project_failover_only",
            "transport": "signed-folder-exchange", "heartbeat_seconds": cc.INTERVAL,
            "stale_threshold_seconds": cc.STALE, "lease_seconds": registry.LEASE,
            "coordinator_required": True, "last_tick": time.time()})


def status():
    with _LOCK:
        return dict(_STATE)


def start():
    global _THREAD
    if _THREAD and _THREAD.is_alive():
        return
    _STOP.clear()
    def loop():
        while not _STOP.is_set():
            try:
                tick()
            except Exception as exc:
                with _LOCK:
                    _STATE.update({"state": "retry", "error_type": type(exc).__name__,
                                   "last_error_at": time.time()})
                log.warning("Remote execution cycle ditunda: %s", type(exc).__name__)
            _STOP.wait(10.0)
    _THREAD = threading.Thread(target=loop, name="uaip-remote-execution", daemon=True)
    _THREAD.start()


def stop():
    _STOP.set()
