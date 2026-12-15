from __future__ import annotations

"""One-time migration/adoption of the release-local portable workspace.

Fresh installs may archive a verified legacy AppData workspace before creating
an empty operational database. If package-local data already exists, this
helper adopts and preserves it instead of resetting projects, batches, media,
history, models or backups. Ambiguous or corrupt data fails closed.
"""

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable


def _read_anchor() -> dict:
    local = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if not local:
        return {}
    path = Path(local) / "DroneVideoPlatform" / "storage-location.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        return payload if isinstance(payload, dict) and payload.get("schema") == 1 else {}
    except (OSError, ValueError, TypeError):
        return {}


def _same_path(left: Path, right: Path) -> bool:
    try:
        return os.path.normcase(str(left.resolve())) == os.path.normcase(str(right.resolve()))
    except OSError:
        return os.path.normcase(str(left.absolute())) == os.path.normcase(str(right.absolute()))


def _tree_stats(root: Path) -> tuple[int, int]:
    count = 0
    total = 0
    if not root.exists():
        return count, total
    for current, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if name not in {"__pycache__", ".git"}]
        for name in files:
            path = Path(current) / name
            try:
                stat = path.stat()
            except OSError:
                raise RuntimeError(f"File tidak dapat dibaca saat verifikasi arsip: {path}")
            count += 1
            total += int(stat.st_size)
    return count, total


def _copy_tree_verified(source: Path, destination: Path) -> tuple[int, int]:
    source = source.resolve()
    destination = destination.resolve()
    if _same_path(source, destination):
        return _tree_stats(source)
    if destination.exists():
        raise RuntimeError(f"Tujuan arsip sudah ada; tidak menimpa backup: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, destination, copy_function=shutil.copy2)
    src_stats = _tree_stats(source)
    dst_stats = _tree_stats(destination)
    if src_stats != dst_stats:
        raise RuntimeError(f"Verifikasi arsip gagal untuk {source}: source={src_stats}, archive={dst_stats}")
    return dst_stats


def _sqlite_quick_check(path: Path) -> str:
    if not path.is_file():
        return "missing"
    con = None
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=5)
        con.execute("PRAGMA query_only=ON")
        row = con.execute("PRAGMA quick_check(1)").fetchone()
        return str(row[0]) if row else "unknown"
    except sqlite3.Error as exc:
        return f"error:{type(exc).__name__}"
    finally:
        if con is not None:
            con.close()


def _read_old_owner(old_home: Path) -> dict:
    """Read advisory owner metadata without treating a stale JSON file as a lock."""
    for name in ("managed-owner.json", "managed-fallback.json"):
        path = old_home / "logs" / name
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(payload, dict):
                return payload
        except (OSError, ValueError, TypeError):
            continue
    return {}


def _pid_is_running(pid: int) -> bool | None:
    """Best-effort process liveness check; None means the OS denied/failed the probe."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                error = ctypes.get_last_error()
                if error == 87:  # ERROR_INVALID_PARAMETER: PID does not exist
                    return False
                if error == 5:  # ERROR_ACCESS_DENIED: process exists but cannot be queried
                    return True
                return None
            try:
                code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return None
                return int(code.value) == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None


def _owner_description(owner: dict) -> str:
    pid = owner.get("pid") or owner.get("guardian_pid") or owner.get("runner_pid") or "unknown"
    root = str(owner.get("root") or "unknown root")
    return f"PID={pid}; root={root}"


def _is_current_managed_owner(owner: dict, old_home: Path) -> bool:
    """Allow only the exact parent supervisor that launched this migration.

    The managed PowerShell runner owns managed-owner.lock while its child startup.py
    performs first-run portable adoption. Treating that same, token-matched owner as
    an old release creates a deterministic self-deadlock. A PID alone is never enough:
    root, runner path, session token and live PID must all match.
    """
    try:
        allowed_pid = int(os.environ.get("DVP_MANAGED_OWNER_PID", "0") or 0)
    except (TypeError, ValueError):
        allowed_pid = 0
    allowed_root = str(os.environ.get("DVP_MANAGED_OWNER_ROOT") or "").strip()
    allowed_token = str(os.environ.get("DVP_MANAGED_OWNER_TOKEN") or "").strip()
    if allowed_pid <= 0 or not allowed_root or not allowed_token:
        return False
    try:
        owner_pid = int(owner.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    if owner_pid != allowed_pid or str(owner.get("owner_token") or "") != allowed_token:
        return False
    owner_root = str(owner.get("root") or "").strip()
    if not owner_root or not _same_path(Path(owner_root), Path(allowed_root)):
        return False
    if not _same_path(Path(owner_root), old_home.parent):
        return False
    runner = str(owner.get("runner") or "").strip()
    if not runner:
        return False
    runner_path = Path(runner)
    allowed_runners = {
        (Path(owner_root) / "scripts" / "ops" / "run_managed.ps1").resolve(),
        (Path(owner_root) / "scripts" / "ops" / "run_backend_managed.ps1").resolve(),
    }
    try:
        if runner_path.resolve() not in allowed_runners:
            return False
    except OSError:
        return False
    return _pid_is_running(owner_pid) is True


def _check_old_runtime_stopped(old_home: Path) -> None:
    lock_path = old_home / "logs" / "managed-owner.lock"
    owner = _read_old_owner(old_home)
    self_owner = _is_current_managed_owner(owner, old_home)
    owner_pid = 0
    try:
        owner_pid = int(owner.get("pid") or 0)
    except (TypeError, ValueError):
        owner_pid = 0
    if lock_path.exists() and self_owner:
        print("[PORTABLE][SELF_OWNER] managed-owner.lock cocok dengan supervisor induk sesi ini (PID/root/token); migrasi boleh berlanjut tanpa melepas lock parent.", flush=True)
    elif lock_path.exists():
        try:
            with lock_path.open("a+b") as handle:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0, os.SEEK_END)
                    if handle.tell() == 0:
                        handle.write(b"0")
                        handle.flush()
                    handle.seek(0)
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    except OSError as exc:
                        raise RuntimeError(
                            "Supervisor release lain masih memegang managed-owner.lock "
                            f"({lock_path}). {_owner_description(owner)}. "
                            "Jalankan STOP penuh dari paket aktif (stop.bat/menu 7); STOP akan menelusuri root runner lama dari metadata dan Scheduled Task, "
                            "menandai guardian lama, lalu membersihkan lock runtime lokal setelah proses berhenti. "
                            "Jangan hapus file lock secara manual."
                        ) from exc
                    else:
                        try:
                            handle.seek(0)
                            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                        except OSError:
                            pass
                else:
                    import fcntl
                    try:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError as exc:
                        raise RuntimeError(
                            f"Supervisor release lama masih memegang lock {lock_path}. "
                            f"{_owner_description(owner)}. Hentikan release lama secara normal terlebih dahulu."
                        ) from exc
                    else:
                        try:
                            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                        except OSError:
                            pass
        except PermissionError as exc:
            alive = _pid_is_running(owner_pid) if owner_pid else None
            if alive is True:
                detail = ("Supervisor release lain terdeteksi masih aktif: "
                          f"{_owner_description(owner)}. Lock: {lock_path}. "
                          "Jalankan STOP penuh dari paket aktif (stop.bat/menu 7); STOP akan menelusuri root lama dari metadata dan Scheduled Task, "
                          "lalu verifikasi dan membersihkan lock runtime lokal setelah proses berhenti.")
            else:
                detail = ("Akses Windows menolak pemeriksaan managed-owner.lock; "
                          f"pemilik belum dapat dipastikan. Lock: {lock_path}. "
                          f"Metadata: {_owner_description(owner)}. "
                          "Tidak ada file yang dihapus atau dipindahkan. Periksa izin folder/antivirus "
                          "dan hentikan release lama melalui launcher aslinya.")
            raise RuntimeError(detail) from exc

    # A stale lock file is not enough: verify that no local DVP API is still serving.
    for port in range(8000, 8011):
        try:
            request = urllib.request.Request(f"http://127.0.0.1:{port}/api/live", headers={"Cache-Control": "no-cache"})
            with urllib.request.urlopen(request, timeout=1.2) as response:
                payload = json.loads(response.read(256 * 1024).decode("utf-8", "replace"))
            if isinstance(payload, dict) and payload.get("app") == "Drone Video Platform" and payload.get("status") == "ok":
                raise RuntimeError(
                    f"Backend DVP masih aktif pada port {port}. STOP release lama sebelum reset/arsip data."
                )
        except urllib.error.HTTPError:
            continue
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError):
            continue


def _copy_file_if_present(source: Path, destination: Path, report: list[dict]) -> None:
    if not source.is_file():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        return
    shutil.copy2(source, destination)
    if not destination.is_file() or destination.stat().st_size != source.stat().st_size:
        raise RuntimeError(f"Verifikasi file konfigurasi gagal: {source}")
    report.append({"source": str(source), "destination": str(destination), "bytes": destination.stat().st_size})


def _copy_selected_tree(source: Path, destination: Path, report: list[dict]) -> None:
    if not source.is_dir():
        return
    if destination.exists():
        return
    stats = _copy_tree_verified(source, destination)
    report.append({"source": str(source), "destination": str(destination), "files": stats[0], "bytes": stats[1]})


def _sqlite_backup(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        return
    src = dst = None
    try:
        src = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        src.execute("PRAGMA query_only=ON")
        dst = sqlite3.connect(str(destination), timeout=10)
        src.backup(dst)
        dst.execute("PRAGMA integrity_check")
        dst.commit()
    except sqlite3.Error as exc:
        try:
            destination.unlink(missing_ok=True)
        except OSError:
            pass
        raise RuntimeError(f"Tidak dapat menyalin SQLite ledger secara konsisten: {source} ({type(exc).__name__})") from exc
    finally:
        if src is not None:
            src.close()
        if dst is not None:
            dst.close()
    if _sqlite_quick_check(destination) != "ok":
        destination.unlink(missing_ok=True)
        raise RuntimeError(f"SQLite backup tidak lolos quick_check: {destination}")


def _restore_non_project_state(archive_data_roots: list[Path], archived_home: Path | None,
                               archived_control: Path | None, new_home: Path,
                               new_data: Path, report: list[dict]) -> None:
    for archive_data in archive_data_roots:
        if not archive_data or not archive_data.is_dir():
            continue
        # The old UAIP ledger is archive-only. Its rows contain absolute venv,
        # model and dataset paths from the previous root; restoring them would
        # incorrectly report READY after relocation. AI Manager creates a fresh
        # ledger and adopts only checksum-verified assets from the copied caches.
        ledger = archive_data / "database" / "uaip_control_plane.sqlite3"
        if ledger.is_file():
            check = _sqlite_quick_check(ledger)
            if check != "ok":
                raise RuntimeError(f"UAIP provisioning ledger lama tidak lolos quick_check ({check}); arsip disimpan dan sumber tidak dihapus.")
            report.append({"source": str(ledger), "destination": None,
                           "kind": "ledger-archived-reset", "reason": "absolute runtime paths must be revalidated"})

        # Preserve explicit node registry/priority and Multi-PC identity/config,
        # but do not restore old projects, queues, outboxes or job snapshots.
        _copy_file_if_present(archive_data / "monitoring" / "nodes.json",
                              new_data / "monitoring" / "nodes.json", report)
        multipc = archive_data / "multipc"
        for filename in ("identity.json", "active.json", "pending.json", "manifest-draft.json"):
            _copy_file_if_present(multipc / filename, new_data / "multipc" / filename, report)
        _copy_selected_tree(archive_data / "models", new_data / "models", report)
        _copy_selected_tree(archive_data / "datasets", new_data / "datasets", report)
        _copy_selected_tree(archive_data / "training", new_data / "training", report)
        _copy_file_if_present(archive_data / "secrets" / "strategy.dpapi.json",
                              new_data / "secrets" / "strategy.dpapi.json", report)

    # Reuse only relocatable model weights/caches. Never copy Python virtual
    # environments: they contain absolute paths and are rebuilt under .dvp.
    if archived_home and archived_home.is_dir():
        _copy_selected_tree(archived_home / "ai" / "cache", new_home / "ai" / "cache", report)
        _copy_selected_tree(archived_home / "ai" / "torch", new_home / "ai" / "torch", report)
        _copy_selected_tree(archived_home / "ai" / "ollama" / "models",
                            new_home / "ai" / "ollama" / "models", report)
        _copy_selected_tree(archived_home / "runtime" / "pip-cache",
                            new_home / "runtime" / "pip-cache", report)
        _copy_selected_tree(archived_home / "runtime" / "npm-cache",
                            new_home / "runtime" / "npm-cache", report)
        _copy_file_if_present(archived_home / "secrets" / "telegram.dpapi.json",
                              new_home / "secrets" / "telegram.dpapi.json", report)

    if archived_control and archived_control.is_dir():
        _copy_file_if_present(archived_control / "secrets" / "telegram.dpapi.json",
                              new_home / "secrets" / "telegram.dpapi.json", report)


def prepare(root: Path, home: Path, data: Path) -> dict:
    root = root.resolve()
    home = home.resolve()
    data = data.resolve()
    marker = home / "portable-workspace-v1.json"
    if marker.is_file():
        try:
            existing = json.loads(marker.read_text(encoding="utf-8"))
        except Exception as exc:
            raise RuntimeError(f"Portable marker rusak; pemeriksaan manual diperlukan: {exc}") from exc
        if Path(existing.get("root", "")).resolve() != root:
            raise RuntimeError("Portable marker berasal dari package root lain; jangan gabungkan dua instalasi.")
        return {"state": "already_prepared", "home": str(home), "data": str(data),
                "archive": existing.get("legacy_archive"), "operational_database": "preserved"}

    # HF18 safety gate: an existing package-local data tree is never reset just
    # because the one-time portable marker is missing. Adopt a valid existing
    # SQLite workspace in place; if data exists without a healthy DB, fail closed.
    package_database = data / "database" / "ai_drone_trimmer.db"
    if data.is_dir() and _tree_stats(data)[0] > 0:
        _check_old_runtime_stopped(home)
        if not package_database.is_file():
            raise RuntimeError(
                f"Data package sudah berisi file tetapi database operasional tidak ditemukan: {package_database}. "
                "Tidak ada data yang dipindahkan atau dihapus; pulihkan database lama sebelum START."
            )
        database_check = _sqlite_quick_check(package_database)
        if database_check != "ok":
            raise RuntimeError(
                f"Database operasional package-local tidak lolos quick_check ({database_check}): "
                f"{package_database}. Tidak ada data yang dipindahkan atau dihapus."
            )
        file_count, total_bytes = _tree_stats(data)
        home.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": 1,
            "root": str(root),
            "home": str(home),
            "data": str(data),
            "prepared_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "mode": "portable-existing-data-preserved",
            "project_data_reset": False,
            "operational_database_preserved": True,
            "operational_database_path": str(package_database),
            "operational_database_quick_check": database_check,
            "preserved_existing_data_files": file_count,
            "preserved_existing_data_bytes": total_bytes,
            "legacy_archive": None,
            "legacy_appdata_home_retired": False,
            "legacy_appdata_control_retired": False,
        }
        temporary = marker.with_name(marker.name + f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, marker)
        return {
            "state": "existing_package_data_adopted",
            "home": str(home),
            "data": str(data),
            "archive": None,
            "operational_database": "preserved_existing_package_data",
            "database_quick_check": database_check,
            "preserved_files": file_count,
            "preserved_bytes": total_bytes,
            "legacy_appdata_retired": False,
        }

    anchor_payload = _read_anchor()
    anchor_home = anchor_payload.get("home")
    anchor_data = anchor_payload.get("data")
    old_home = Path(anchor_home).resolve() if anchor_home else None
    old_data = Path(anchor_data).resolve() if anchor_data else None
    local = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or home.parent)
    legacy_control = (local / "DroneVideoPlatform").resolve()
    archive_root = home / "backups" / ("legacy-reset-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    home.mkdir(parents=True, exist_ok=True)
    archive_root.parent.mkdir(parents=True, exist_ok=True)

    sources: list[tuple[str, Path]] = []
    archived_home_source: Path | None = None
    archived_control_source: Path | None = None

    # Archive the entire previous DVP home, not just its database. This removes
    # active AppData runtimes/logs/caches after a verified copy and makes the new
    # package root the only live DVP-managed workspace.
    if old_home and old_home.is_dir() and not _same_path(old_home, home):
        _check_old_runtime_stopped(old_home)
        sources.append(("legacy-home", old_home))
        archived_home_source = old_home

    if old_data and old_data.is_dir() and not _same_path(old_data, data):
        is_inside_old_home = False
        if archived_home_source:
            try:
                old_data.relative_to(archived_home_source)
                is_inside_old_home = True
            except ValueError:
                pass
        if not is_inside_old_home:
            sources.append(("legacy-data", old_data))

    if data.is_dir() and any(data.iterdir()):
        # Existing data under the new package root is also reset on the first
        # portable conversion; later starts are protected by the marker above.
        sources.append(("package-data-before-reset", data))

    if legacy_control.is_dir() and not _same_path(legacy_control, home):
        control_inside_old_home = False
        if archived_home_source:
            try:
                legacy_control.relative_to(archived_home_source)
                control_inside_old_home = True
            except ValueError:
                pass
        if not control_inside_old_home:
            sources.append(("legacy-control", legacy_control))
            archived_control_source = legacy_control

    # De-duplicate source paths and estimate required archive space before copy.
    unique_sources: list[tuple[str, Path]] = []
    seen: set[str] = set()
    required_bytes = 0
    for label, source in sources:
        key = os.path.normcase(str(source.resolve()))
        if key in seen:
            continue
        seen.add(key)
        unique_sources.append((label, source))
        required_bytes += _tree_stats(source)[1]
    free_bytes = shutil.disk_usage(home).free
    if required_bytes and free_bytes < int(required_bytes * 1.05):
        raise RuntimeError(f"Ruang kosong D: tidak cukup untuk arsip aman (butuh sekitar {required_bytes} byte, tersedia {free_bytes} byte). Sumber lama tidak dihapus.")

    archive_report: list[dict] = []
    archive_data_roots: list[tuple[str, Path]] = []
    archived_home: Path | None = None
    archived_control: Path | None = None
    for label, source in unique_sources:
        destination = archive_root / label
        stats = _copy_tree_verified(source, destination)
        # Verify all known SQLite files in the archive before any source cleanup.
        for database_name in ("ai_drone_trimmer.db", "uaip_control_plane.sqlite3"):
            if label == "legacy-home":
                archived_db = destination / "data" / "database" / database_name
            elif label == "legacy-data" or label == "package-data-before-reset":
                archived_db = destination / "database" / database_name
            else:
                archived_db = destination / "__not-a-database__"
            if archived_db.is_file():
                check = _sqlite_quick_check(archived_db)
                if check != "ok":
                    # A corrupt legacy operational DB must not brick a fresh portable
                    # release forever. Its byte-for-byte archive is verified; keep it
                    # quarantined and never restore it as the active DB. A corrupt
                    # package-local DB remains a hard stop in the adoption gate above.
                    if database_name == "ai_drone_trimmer.db" and label in {"legacy-home", "legacy-data"}:
                        archive_report.append({"label": label, "database": database_name,
                                               "kind": "corrupt-legacy-db-quarantined",
                                               "quick_check": check, "active_restore": False})
                        continue
                    raise RuntimeError(f"Database arsip {database_name} tidak lolos quick_check ({check}); sumber asli tetap dipertahankan.")
        archive_report.append({"label": label, "source": str(source), "archive": str(destination),
                               "files": stats[0], "bytes": stats[1]})
        if label == "legacy-home":
            archived_home = destination
            if (destination / "data").is_dir():
                archive_data_roots.append((label, destination / "data"))
        elif label in {"legacy-data", "package-data-before-reset"}:
            archive_data_roots.append((label, destination))
        elif label == "legacy-control":
            archived_control = destination

    # The current package data directory is itself a source when it contains
    # pre-migration state. Retire it only after its verified archive exists,
    # then create a clean target before restoring the non-project allowlist.
    for label, source in unique_sources:
        if label == "package-data-before-reset" and source.exists():
            shutil.rmtree(source)
    data.mkdir(parents=True, exist_ok=True)

    # Prefer package-local non-project state, then the previous DVP home.
    archive_data_roots.sort(key=lambda item: 0 if item[0] == "package-data-before-reset" else 1)
    restore_report: list[dict] = []
    _restore_non_project_state([path for _, path in archive_data_roots], archived_home, archived_control,
                               home, data, restore_report)

    # All source trees are now archived, verified and any allowlisted state has
    # been restored. Only now retire the old AppData/control roots. Backups remain on D:.
    for label, source in unique_sources:
        if label == "package-data-before-reset" or _same_path(source, home) or _same_path(source, data):
            continue
        if source.exists():
            shutil.rmtree(source)

    if not archive_report:
        try:
            archive_root.rmdir()
        except OSError:
            pass

    payload = {
        "schema": 1,
        "root": str(root),
        "home": str(home),
        "data": str(data),
        "prepared_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mode": "portable-empty-operational-data",
        "project_data_reset": True,
        "postgres_reimport_expected": True,
        "legacy_archive": str(archive_root) if archive_report else None,
        "archived_sources": archive_report,
        "preserved_non_project_state": restore_report,
        "operational_database_restored": False,
        "corrupt_legacy_databases_quarantined": [item for item in archive_report if item.get("kind") == "corrupt-legacy-db-quarantined"],
        "uaip_ledger_reset": True,
        "legacy_appdata_home_retired": bool(archived_home_source),
        "legacy_appdata_control_retired": bool(archived_control_source),
    }
    temporary = marker.with_name(marker.name + f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, marker)
    return {"state": "prepared", "home": str(home), "data": str(data),
            "archive": str(archive_root) if archive_report else None,
            "archived_sources": archive_report, "preserved": restore_report,
            "legacy_appdata_home_retired": bool(archived_home_source),
            "legacy_appdata_control_retired": bool(archived_control_source),
            "operational_database": "empty; will be initialized by application schema"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--root", required=True)
    parser.add_argument("--home", required=True)
    parser.add_argument("--data", required=True)
    args = parser.parse_args()
    try:
        result = prepare(Path(args.root), Path(args.home), Path(args.data))
        print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
        print("[PORTABLE][OK] Workspace release-local siap; proyek/batch/video lama tidak dimuat.", flush=True)
        return 0
    except Exception as exc:
        print(f"[PORTABLE][BLOCKED] {type(exc).__name__}: {exc}", flush=True)
        print("[PORTABLE][SAFE] Sumber lama tidak dihapus sebelum arsip terverifikasi.", flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
