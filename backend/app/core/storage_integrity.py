"""Fail-closed guard against silently opening a new empty operational database."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any


class StorageIntegrityError(RuntimeError):
    pass


_RUNTIME_BLOCKED_ERROR: str | None = None


def block_runtime(error: BaseException | str) -> None:
    global _RUNTIME_BLOCKED_ERROR
    _RUNTIME_BLOCKED_ERROR = str(error)[:1200]


def clear_runtime_block() -> None:
    global _RUNTIME_BLOCKED_ERROR
    _RUNTIME_BLOCKED_ERROR = None


def ensure_runtime_allowed() -> None:
    if _RUNTIME_BLOCKED_ERROR:
        raise StorageIntegrityError(
            "Akses database dihentikan oleh storage integrity guard: " + _RUNTIME_BLOCKED_ERROR
        )


def runtime_block_reason() -> str | None:
    return _RUNTIME_BLOCKED_ERROR


def _marker_path(data_root: Path) -> Path:
    return Path(data_root) / "maintenance" / "storage-integrity.json"


def _portable_mode() -> bool:
    return str(os.environ.get("DVP_PORTABLE_MODE") or "").strip().casefold() in {"1", "true", "yes", "on"}


def _global_anchor_path() -> Path | None:
    if _portable_mode():
        return None
    local_appdata = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if not local_appdata:
        return None
    return Path(local_appdata).expanduser() / "DroneVideoPlatform" / "storage-integrity-anchor.json"


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise StorageIntegrityError(
            f"Storage integrity anchor tidak dapat dibaca: {path}. Database tidak akan dibuat ulang otomatis."
        ) from exc
    if not isinstance(payload, dict) or payload.get("schema") != 1:
        raise StorageIntegrityError(f"Schema storage integrity anchor tidak dikenal: {path}")
    return payload


def _has_nonempty_user_data(data_root: Path) -> list[str]:
    roots = (
        "projects", "compiler", "downloader", "trimmer", "exports",
        "downloads", "youtube_downloads", "source_manager", "cloud_sources",
        "intelligence",
        "adobe", "evidence", "enhanced", "previews", "proxies",
        "final_videos", "media", "uploads", "analysis", "datasets",
        "automation", "health",
    )
    found: list[str] = []
    for relative in roots:
        folder = data_root / relative
        if not folder.is_dir():
            continue
        try:
            for current, dirs, files in os.walk(folder):
                dirs[:] = [name for name in dirs if name not in {"cache", "tmp", "__pycache__"}]
                for name in files:
                    candidate = Path(current) / name
                    try:
                        if candidate.stat().st_size > 0:
                            found.append(str(candidate))
                            break
                    except OSError:
                        continue
                if found and found[-1].startswith(str(folder)):
                    break
        except OSError:
            continue
    return found


_CORE_TABLES = ("projects", "batch_jobs", "source_videos", "batch_items", "final_videos", "export_jobs")


def _sqlite_summary(database: Path, *, quick_check: bool = True) -> dict[str, Any] | None:
    """Read a small operational summary without changing the candidate database."""
    if not database.is_file():
        return None
    result: dict[str, Any] = {
        "path": str(database.resolve()), "bytes": database.stat().st_size,
        "wal_bytes": Path(str(database) + "-wal").stat().st_size if Path(str(database) + "-wal").is_file() else 0,
        "tables": [], "counts": {}, "meaningful_rows": 0, "quick_check": "unavailable",
    }
    connection = None
    try:
        uri = database.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=1.5)
        connection.execute("PRAGMA query_only=ON")
        tables = {str(row[0]) for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        result["tables"] = sorted(tables)
        counts: dict[str, int] = {}
        for table in _CORE_TABLES:
            if table not in tables:
                continue
            try:
                counts[table] = int(connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
            except sqlite3.Error:
                counts[table] = -1
        result["counts"] = counts
        result["meaningful_rows"] = sum(value for value in counts.values() if value > 0)
        # A bounded read-only project-name sample helps reconcile the active
        # database with the project list shown by the dashboard after upgrades.
        if "projects" in tables:
            try:
                project_columns = {str(row[1]) for row in connection.execute('PRAGMA table_info("projects")')}
                selected_columns = [name for name in ("id", "name", "location_name") if name in project_columns]
                if "name" in selected_columns:
                    projection = ", ".join(f'"{name}"' for name in selected_columns)
                    order_column = '"id"' if "id" in selected_columns else '"name"'
                    sample_rows = connection.execute(
                        f'SELECT {projection} FROM "projects" ORDER BY {order_column} DESC LIMIT 60'
                    ).fetchall()
                    result["project_names_sample"] = [
                        {column: (str(value)[:240] if value is not None and column != "id" else value)
                         for column, value in zip(selected_columns, row)}
                        for row in sample_rows
                    ]
            except sqlite3.Error:
                result["project_names_sample"] = []
        if quick_check:
            try:
                row = connection.execute("PRAGMA quick_check(1)").fetchone()
                result["quick_check"] = str(row[0]) if row else "unknown"
            except sqlite3.Error:
                pass
        else:
            result["quick_check"] = "not_run"
    except (OSError, sqlite3.Error, ValueError):
        result["quick_check"] = "unreadable"
    finally:
        if connection is not None:
            connection.close()
    return result


def _candidate_data_roots(active_data: Path) -> list[Path]:
    """Enumerate only known DVP storage locations; never recursively scan a drive."""
    candidates: list[Path] = []
    if _portable_mode():
        # A portable workspace is intentionally independent from retired
        # per-user roots. The one-time portable migration archives old data;
        # it must not silently re-import or block on that archive afterwards.
        return [Path(active_data).expanduser().resolve()]

    def add(value: str | Path | None) -> None:
        if not value:
            return
        try:
            path = Path(value).expanduser()
            if not path.is_absolute():
                return
            resolved = path.resolve()
            if resolved not in candidates:
                candidates.append(resolved)
        except (OSError, RuntimeError):
            return

    for key in ("DVP_DATA_DIR", "ADT_DATA_DIR"):
        add(os.environ.get(key))
    for key in ("DVP_HOME", "DVP_STORAGE_ROOT"):
        value = os.environ.get(key)
        if value:
            add(Path(value) / "data")
    for key in ("LOCALAPPDATA", "APPDATA"):
        value = os.environ.get(key)
        if value:
            add(Path(value) / "DVP" / "data")
            add(Path(value) / "DroneVideoPlatform" / "data")
    user_profile = os.environ.get("USERPROFILE")
    if user_profile:
        add(Path(user_profile) / "AppData" / "Local" / "DVP" / "data")
    add(Path.home() / ".local" / "share" / "DVP" / "data")
    configured = os.environ.get("DVP_STORAGE_CANDIDATE_ROOTS", "")
    for value in configured.split(os.pathsep):
        add(value.strip())

    # Older releases sometimes kept data below the extracted application root.
    # Inspect only the current and sibling DVP release layouts, never the whole drive.
    try:
        app_root = Path(__file__).resolve().parents[3]
        add(app_root / "data")
        add(app_root / ".dvp" / "data")
        add(app_root / "backend" / "data")
        for sibling in app_root.parent.glob("DroneVideoPlatform_*"):
            if sibling.is_dir():
                add(sibling / "data")
                add(sibling / ".dvp" / "data")
                add(sibling / "backend" / "data")
    except OSError:
        pass

    # DVP's supported Windows layout uses one directory per Windows identity.
    users_root = Path("D:/DVP/Users")
    if users_root.is_dir():
        try:
            for child in users_root.iterdir():
                if child.is_dir():
                    add(child / "data")
        except OSError:
            pass
    # Also inspect sibling DVP data roots if the active root lives below DVP/Users.
    try:
        parent = active_data.parent
        if parent.name.casefold() == "users" and parent.is_dir():
            for child in parent.iterdir():
                if child.is_dir():
                    add(child / "data")
    except OSError:
        pass
    return candidates


def discover_populated_alternate_databases(data_root: str | Path,
                                           database_path: str | Path) -> list[dict[str, Any]]:
    """Find other known DVP databases with operational rows, read-only."""
    active_data = Path(data_root).expanduser().resolve()
    active_database = Path(database_path).expanduser().resolve()
    found: list[dict[str, Any]] = []
    for candidate_root in _candidate_data_roots(active_data):
        if candidate_root == active_data:
            continue
        candidate_db = candidate_root / "database" / "ai_drone_trimmer.db"
        try:
            if candidate_db.resolve() == active_database:
                continue
        except OSError:
            pass
        summary = _sqlite_summary(candidate_db)
        if summary and int(summary.get("meaningful_rows") or 0) > 0:
            summary["data_root"] = str(candidate_root)
            found.append(summary)
    found.sort(key=lambda item: int(item.get("meaningful_rows") or 0), reverse=True)
    return found[:8]


def _inventory_has_data(inventory: dict[str, Any] | None) -> bool:
    inventory = inventory or {}
    return any(int(inventory.get(key) or 0) > 0 for key in (
        "downloader_history_json", "project_json", "media_files_sample"
    ))


def discover_alternate_data_roots(data_root: str | Path,
                                  database_path: str | Path) -> list[dict[str, Any]]:
    """Report other known DVP roots that contain user data, without modifying them."""
    active_data = Path(data_root).expanduser().resolve()
    active_database = Path(database_path).expanduser().resolve()
    found: list[dict[str, Any]] = []
    for candidate_root in _candidate_data_roots(active_data):
        if candidate_root == active_data:
            continue
        candidate_db = candidate_root / "database" / "ai_drone_trimmer.db"
        try:
            db_summary = _sqlite_summary(candidate_db, quick_check=False)
            inventory = _data_inventory(candidate_root)
        except Exception:
            continue
        rows = int((db_summary or {}).get("meaningful_rows") or 0)
        if rows > 0 or _inventory_has_data(inventory):
            found.append({
                "data_root": str(candidate_root),
                "database_path": str(candidate_db.resolve()),
                "database_summary": db_summary,
                "data_inventory": inventory,
                "contains_operational_rows": rows > 0,
            })
    found.sort(key=lambda item: (
        bool(item.get("contains_operational_rows")),
        int((item.get("database_summary") or {}).get("meaningful_rows") or 0),
        sum(int(value or 0) for value in (item.get("data_inventory") or {}).values()),
    ), reverse=True)
    return found[:8]


def _data_inventory(data_root: Path) -> dict[str, int]:
    # Diagnostic inventory is deliberately bounded; never recursively enumerate
    # a large media archive during startup or while the dashboard is rendering.
    def count_files(relative: str, pattern: str = "*", limit: int = 2000) -> int:
        folder = data_root / relative
        if not folder.is_dir():
            return 0
        count = 0
        visited = 0
        try:
            for current, dirs, files in os.walk(folder):
                dirs[:] = [name for name in dirs if name not in {"cache", "tmp", "__pycache__", "node_modules"}]
                for name in files:
                    visited += 1
                    if visited > limit * 4:
                        return count
                    if Path(name).match(pattern):
                        count += 1
                        if count >= limit:
                            return count
        except OSError:
            return count
        return count
    return {
        "downloader_history_json": count_files("downloader/history", "*.json", 5000),
        "project_json": count_files("compiler/projects", "*.json", 2000) + count_files("projects", "*.json", 2000),
        "media_files_sample": sum(count_files(root, "*.mp4", 500) for root in ("downloader", "uploads", "compiler/media", "exports")),
        "media_scan_limit_per_root": 500,
    }


def preflight(data_root: str | Path, database_path: str | Path,
              diagnostics: dict[str, Any] | None = None) -> dict[str, Any]:
    data = Path(data_root).expanduser().resolve()
    database = Path(database_path).expanduser().resolve()
    marker = _marker_path(data)
    global_anchor = _global_anchor_path()
    global_payload = _read_json(global_anchor) if global_anchor else None
    if global_payload and (
        str(global_payload.get("data_root") or "") != str(data)
        or str(global_payload.get("database_path") or "") != str(database)
    ):
        raise StorageIntegrityError(
            "Storage root/database berbeda dari anchor Windows yang tersimpan. "
            f"Anchor: {global_payload.get('database_path')}; aktif: {database}. "
            "Jangan membuat database baru; gunakan storage-location.json yang benar."
        )

    current_summary = _sqlite_summary(database, quick_check=False)
    current_rows = int((current_summary or {}).get("meaningful_rows") or 0)
    alternate_data_roots = discover_alternate_data_roots(data, database)
    alternate_databases = []
    for candidate in alternate_data_roots:
        summary = candidate.get("database_summary") or {}
        if int(summary.get("meaningful_rows") or 0) > 0:
            alternate_databases.append({**summary, "data_root": candidate.get("data_root")})
    if diagnostics is not None:
        diagnostics.update({"database_summary": current_summary,
                            "alternate_databases": alternate_databases,
                            "alternate_data_roots": alternate_data_roots})
    if alternate_databases and current_rows <= 0:
        examples = "; ".join(
            f"{item.get('path')} (rows={item.get('meaningful_rows')}, counts={item.get('counts')})"
            for item in alternate_databases[:3]
        )
        raise StorageIntegrityError(
            "Database aktif belum memuat data operasional, tetapi database DVP lain berisi data ditemukan. "
            f"Database aktif: {database}; kandidat lama: {examples}. "
            "Startup dihentikan agar aplikasi tidak menampilkan workspace kosong. Pulihkan storage-location.json "
            "ke data root yang benar; kandidat tidak disalin atau diubah otomatis."
        )

    active_inventory = _data_inventory(data)
    active_has_data = current_rows > 0 or _inventory_has_data(active_inventory)
    if diagnostics is not None:
        diagnostics["data_inventory"] = active_inventory
    if alternate_data_roots and not active_has_data:
        examples = "; ".join(
            f"{item.get('data_root')} (database_rows={(item.get('database_summary') or {}).get('meaningful_rows', 0)}, "
            f"inventory={item.get('data_inventory')})"
            for item in alternate_data_roots[:3]
        )
        raise StorageIntegrityError(
            "Data root aktif kosong, tetapi lokasi DVP lain masih berisi database/riwayat/media. "
            f"Aktif: {data}; kandidat: {examples}. "
            "Tidak ada file yang disalin atau dihapus otomatis. Periksa storage-location.json dan pilih data root lama."
        )

    payload = _read_json(marker)
    if payload:
        if str(payload.get("data_root") or "") != str(data) or str(payload.get("database_path") or "") != str(database):
            raise StorageIntegrityError(
                "Lokasi penyimpanan berubah sejak inisialisasi terakhir. "
                f"Lokasi terdaftar: {payload.get('database_path')}; lokasi aktif: {database}. "
                "Jangan membuat database baru; pulihkan storage anchor/data root yang benar."
            )
        if not database.is_file() or database.stat().st_size <= 0:
            raise StorageIntegrityError(
                f"Database persisten yang sudah terdaftar tidak ditemukan/berukuran nol: {database}. "
                "Startup dihentikan agar database kosong tidak menimpa tampilan data lama. "
                "Pulihkan file database dan file -wal/-shm dari backup bila diperlukan."
            )
        clear_runtime_block()
        return {"state": "verified_with_alternates" if alternate_data_roots else "verified", "data_root": str(data), "database_path": str(database),
                "database_bytes": database.stat().st_size, "marker": str(marker),
                "database_summary": current_summary, "data_inventory": active_inventory,
                "alternate_databases": alternate_databases, "alternate_data_roots": alternate_data_roots}

    if database.exists():
        size = database.stat().st_size
        if size <= 0:
            raise StorageIntegrityError(
                f"File database ada tetapi kosong: {database}. Tidak akan diinisialisasi ulang otomatis."
            )
        with database.open("rb") as stream:
            header = stream.read(16)
        if header != b"SQLite format 3\x00":
            raise StorageIntegrityError(f"File database tidak memiliki header SQLite yang valid: {database}.")
        clear_runtime_block()
        return {"state": "legacy_database_unmarked_with_alternates" if alternate_data_roots else "legacy_database_unmarked", "data_root": str(data),
                "database_path": str(database), "database_bytes": size, "marker": str(marker)}

    evidence = _has_nonempty_user_data(data)
    if evidence:
        examples = "; ".join(evidence[:3])
        raise StorageIntegrityError(
            "Database utama tidak ditemukan, tetapi file proyek/media/riwayat persisten masih ada. "
            f"Tidak membuat database kosong. Data terdeteksi: {examples}. "
            "Periksa storage-location.json dan pulihkan database lama."
        )
    clear_runtime_block()
    return {"state": "first_install", "data_root": str(data), "database_path": str(database),
            "database_bytes": 0, "marker": str(marker)}


def record_initialized(data_root: str | Path, database_path: str | Path) -> dict[str, Any]:
    data = Path(data_root).expanduser().resolve()
    database = Path(database_path).expanduser().resolve()
    if not database.is_file() or database.stat().st_size <= 0:
        raise StorageIntegrityError(f"Database belum berhasil dibuat: {database}")
    marker = _marker_path(data)
    marker.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": 1, "data_root": str(data), "database_path": str(database),
        "initialized_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(timespec="seconds"),
        "database_header": "SQLite format 3",
    }
    temporary = marker.with_name(marker.name + f".{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with temporary.open("r+b") as stream:
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, marker)
    finally:
        temporary.unlink(missing_ok=True)

    global_anchor = _global_anchor_path()
    if global_anchor:
        global_anchor.parent.mkdir(parents=True, exist_ok=True)
        anchor_temp = global_anchor.with_name(global_anchor.name + f".{os.getpid()}.tmp")
        try:
            anchor_temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            with anchor_temp.open("r+b") as stream:
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(anchor_temp, global_anchor)
        finally:
            anchor_temp.unlink(missing_ok=True)
    clear_runtime_block()
    return {"state": "verified", "data_root": str(data), "database_path": str(database),
            "database_bytes": database.stat().st_size, "marker": str(marker)}


def status(data_root: str | Path, database_path: str | Path) -> dict[str, Any]:
    global _RUNTIME_BLOCKED_ERROR
    data = Path(data_root).expanduser().resolve()
    database = Path(database_path).expanduser().resolve()
    marker = _marker_path(data)
    global_anchor = _global_anchor_path()
    blocked_before = _RUNTIME_BLOCKED_ERROR
    diagnostics: dict[str, Any] = {}
    try:
        check = preflight(data, database, diagnostics=diagnostics)
        result = {
            "data_root": str(data), "database_path": str(database),
            "database_exists": database.is_file(),
            "database_bytes": database.stat().st_size if database.is_file() else 0,
            "integrity_marker_exists": marker.is_file(),
            "windows_anchor_exists": bool(global_anchor and global_anchor.is_file()),
            "integrity_state": check.get("state", "unknown"),
            "database_summary": check.get("database_summary") or diagnostics.get("database_summary"),
            "data_inventory": check.get("data_inventory") or _data_inventory(data),
            "alternate_databases": diagnostics.get("alternate_databases", []),
            "alternate_data_roots": diagnostics.get("alternate_data_roots", []),
        }
    except StorageIntegrityError as exc:
        if "alternate_data_roots" not in diagnostics:
            try:
                alternate_data_roots = discover_alternate_data_roots(data, database)
                alternate_databases = []
                for candidate in alternate_data_roots:
                    summary = candidate.get("database_summary") or {}
                    if int(summary.get("meaningful_rows") or 0) > 0:
                        alternate_databases.append({**summary, "data_root": candidate.get("data_root")})
                diagnostics.update({"alternate_data_roots": alternate_data_roots,
                                    "alternate_databases": alternate_databases})
            except Exception:
                pass
        result = {
            "data_root": str(data), "database_path": str(database),
            "database_exists": database.is_file(),
            "database_bytes": database.stat().st_size if database.is_file() else 0,
            "integrity_marker_exists": marker.is_file(),
            "windows_anchor_exists": bool(global_anchor and global_anchor.is_file()),
            "integrity_state": "attention_required", "error": str(exc)[:1200],
            "database_summary": diagnostics.get("database_summary") or _sqlite_summary(database, quick_check=False),
            "data_inventory": diagnostics.get("data_inventory") or _data_inventory(data),
            "alternate_databases": diagnostics.get("alternate_databases", []),
            "alternate_data_roots": diagnostics.get("alternate_data_roots", []),
        }
    finally:
        # A diagnostics request must not clear the in-process block. Even if an
        # operator restores the DB, a recovery-only process must be restarted
        # through START so every worker is initialized against the restored DB.
        if blocked_before is not None:
            _RUNTIME_BLOCKED_ERROR = blocked_before
    result["runtime_blocked"] = bool(_RUNTIME_BLOCKED_ERROR)
    return result

