"""Standalone, resource-aware UAIP provisioning worker.

Runs before the API/frontend are ready and never imports the backend virtualenv.
It delegates each selected profile to ai_provision_cli.py, reuses the persistent
UAIP ledger/checkpoints, and retries only pending/deferred/transient failures.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def _acquire_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open("a+b")
    stream.seek(0, os.SEEK_END)
    if stream.tell() == 0:
        stream.write(b"\0")
        stream.flush()
    stream.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return stream
    except (OSError, BlockingIOError):
        stream.close()
        return None


def _release_lock(stream) -> None:
    if stream is None:
        return
    try:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        stream.close()
    except OSError:
        pass


def _log(path: Path, message: str) -> None:
    line = f"[{datetime.now().astimezone().isoformat(timespec='seconds')}] {message}"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", errors="replace") as stream:
        stream.write(line + "\n")


def _stop_requested(logs: Path) -> bool:
    if (logs / "stop.request").exists():
        return True
    try:
        from app.services.process_control import is_stopping
        return bool(is_stopping())
    except Exception:
        return False


def _paused() -> bool:
    try:
        from app.services.process_control import is_paused
        return bool(is_paused())
    except Exception:
        return False


def _choose_profile(provisioning, explicit: str | None) -> str:
    if explicit:
        return explicit
    if provisioning.operator_enabled_item_ids():
        return "resume"
    return str(provisioning.config().get("auto_start_profile") or "all_safe")


def _run_cli(profile: str, log_path: Path, logs: Path) -> int:
    cli = ROOT / "scripts" / "ops" / "ai_provision_cli.py"
    python = str(Path(os.environ.get("DVP_CONTROL_PYTHON") or sys.executable).resolve())
    env = os.environ.copy()
    env["DVP_CONTROL_PYTHON"] = python
    env["DVP_AI_PROVISIONING_WORKER"] = "1"
    command = [python, str(cli), "--profile", profile]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if os.name == "nt":
        flags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    with log_path.open("a", encoding="utf-8", errors="replace") as output:
        output.write(f"\n[WORKER] menjalankan profil {profile}: {subprocess.list2cmdline(command)}\n")
        output.flush()
        process = subprocess.Popen(command, cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL,
                                   stdout=output, stderr=subprocess.STDOUT, creationflags=flags)
        while process.poll() is None:
            if _stop_requested(logs):
                _log(log_path, "STOP terdeteksi; menghentikan child provisioning secara kooperatif.")
                try:
                    if os.name == "nt":
                        process.send_signal(getattr(__import__("signal"), "CTRL_BREAK_EVENT"))
                    else:
                        process.terminate()
                    process.wait(timeout=12)
                except Exception:
                    try:
                        process.terminate()
                        process.wait(timeout=5)
                    except Exception:
                        try:
                            process.kill()
                        except Exception:
                            pass
                break
            time.sleep(3)
        return int(process.returncode or 0)


def _retry_delay(provisioning, status: dict[str, Any], selected: set[str]) -> tuple[int | None, list[str]]:
    rows = {str(row.get("item_id")): row for row in status.get("items", []) if isinstance(row, dict)}
    retryable: list[str] = []
    delays: list[int] = []
    now = time.time()
    settings = provisioning.config()
    for item_id in sorted(selected):
        row = rows.get(item_id)
        if not row:
            continue
        state = str(row.get("state") or "")
        if state in {"ready", "blocked_license", "blocked_platform"}:
            continue
        if state in {"pending", "interrupted"}:
            retryable.append(item_id)
            delays.append(60)
            continue
        if state == "deferred_resource":
            retryable.append(item_id)
            try:
                delays.append(max(30, int(provisioning._resource_retry_delay(row))))
            except Exception:
                delays.append(max(60, int(settings.get("deferred_resource_retry_seconds", 300))))
            continue
        if state == "deferred_offline":
            retryable.append(item_id)
            delays.append(max(60, int(settings.get("deferred_resource_retry_seconds", 300))))
            continue
        if state == "failed":
            delay = provisioning._transient_failure_retry_delay(row, settings)
            if delay is not None:
                retryable.append(item_id)
                elapsed = max(0, now - float(row.get("updated_at") or 0))
                delays.append(max(30, int(delay - elapsed)))
            continue
        if state == "degraded":
            retryable.append(item_id)
            delays.append(300)
    return (min(delays) if delays else None), retryable


def _sleep_interruptible(seconds: int, logs: Path) -> bool:
    deadline = time.monotonic() + max(1, seconds)
    while time.monotonic() < deadline:
        if _stop_requested(logs):
            return False
        if _paused():
            time.sleep(5)
            continue
        time.sleep(min(5, max(1, deadline - time.monotonic())))
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Standalone UAIP provisioning worker")
    parser.add_argument("--profile", choices=["core", "temporal_vision", "training", "ocr", "local_vision", "yolo11", "all_safe", "full", "resume"])
    parser.add_argument("--once", action="store_true", help="Run one provisioning pass without background retries")
    args = parser.parse_args()

    from app.core.storage_layout import resolve_storage_layout
    from app.core.uaip import provisioning, store

    layout = resolve_storage_layout(app_root=ROOT)
    logs = layout.logs
    log_path = logs / "uaip-standalone-provisioning.log"
    status_path = logs / "uaip-standalone-provisioning.json"
    lock = _acquire_lock(logs / "uaip-standalone-provisioning.lock")
    if lock is None:
        _log(log_path, "Worker lain sudah aktif; instance duplikat keluar tanpa menyentuh ledger.")
        return 0

    try:
        cfg = provisioning.config()
        if not bool(cfg.get("automatic_provisioning", False)):
            _log(log_path, "Automatic provisioning nonaktif pada konfigurasi; worker tidak dijalankan.")
            return 0
        if _stop_requested(logs):
            _log(log_path, "STOP marker aktif; worker tidak dimulai.")
            return 0
        store.init_db()
        provisioning.sync_manifest()
        profile = _choose_profile(provisioning, args.profile)
        _log(log_path, f"Worker standalone aktif; profile={profile}; python={sys.executable}; root={ROOT}")
        _atomic_json(status_path, {"state": "running", "profile": profile,
                                   "pid": os.getpid(), "started_at": datetime.now(timezone.utc).isoformat()})

        first_pass = True
        while not _stop_requested(logs):
            if _paused():
                _atomic_json(status_path, {"state": "paused", "profile": profile, "pid": os.getpid(),
                                           "updated_at": datetime.now(timezone.utc).isoformat()})
                if not _sleep_interruptible(10, logs):
                    break
                continue

            current_profile = profile if first_pass else "resume"
            first_pass = False
            exit_code = _run_cli(current_profile, log_path, logs)
            status = provisioning.provisioning_status(read_only=True)
            selected = provisioning.operator_enabled_item_ids()
            if not selected and current_profile != "resume":
                selected = provisioning.operator_profile_item_ids(current_profile)
            delay, retryable = _retry_delay(provisioning, status, selected)
            _atomic_json(status_path, {
                "state": "waiting_retry" if retryable and not args.once else "completed" if not retryable else "incomplete",
                "profile": current_profile, "pid": os.getpid(), "child_exit_code": exit_code,
                "selected_count": len(selected), "retryable_item_ids": retryable,
                "retry_in_seconds": delay if retryable else None,
                "ready": status.get("ready"), "total": status.get("total"),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            })
            if args.once or not retryable:
                _log(log_path, f"Worker pass selesai; exit={exit_code}; retryable={len(retryable)}; tidak ada retry loop lanjutan.")
                break
            _log(log_path, f"{len(retryable)} komponen belum siap; retry terjadwal dalam {delay}s: {', '.join(retryable[:12])}")
            if not _sleep_interruptible(delay or 300, logs):
                break
        _atomic_json(status_path, {"state": "stopped" if _stop_requested(logs) else "completed",
                                   "pid": os.getpid(), "updated_at": datetime.now(timezone.utc).isoformat()})
        return 0
    except Exception as exc:
        _log(log_path, f"[ERROR] {type(exc).__name__}: {exc}")
        _atomic_json(status_path, {"state": "failed", "pid": os.getpid(), "error": f"{type(exc).__name__}: {exc}",
                                   "updated_at": datetime.now(timezone.utc).isoformat()})
        return 2
    finally:
        _release_lock(lock)


if __name__ == "__main__":
    raise SystemExit(main())
