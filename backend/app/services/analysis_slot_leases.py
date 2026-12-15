"""Per-PC three-lane admission leases for folder-backed Multi-PC mode.

The shared folder is an exchange/lease surface only. Every PC keeps its own
SQLite database and media files. Cluster capacity is three slots per registered
PC (e.g. 3 PCs = 9 unique node/project lanes). Each PC's local dispatcher and
resource governor still cap its own active workers at three. A lease is an
atomic-create file with a heartbeat and a fencing token (lease_id).
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SLOT_COUNT = 3  # compatibility alias: slots per PC
SLOTS_PER_PC = 3
MAX_CLUSTER_PCS = 32
LEASE_TTL_SECONDS = 120.0
HEARTBEAT_SECONDS = 20.0
POLL_SECONDS = 1.0


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _cluster_capacity(cfg: dict[str, Any] | None) -> int:
    """Return three shared lanes per registered PC, with a safe one-PC fallback."""
    manifest = (cfg or {}).get("manifest") or {}
    members = manifest.get("members") if isinstance(manifest, dict) else None
    member_count = len(members) if isinstance(members, dict) and members else 1
    member_count = max(1, min(MAX_CLUSTER_PCS, int(member_count)))
    return member_count * SLOTS_PER_PC


def _existing_slot_indices(root: Path) -> list[int]:
    """Include legacy/out-of-capacity files when counting occupied leases after shrink."""
    found = set()
    try:
        for path in root.glob("analysis-slot-*.json"):
            try:
                found.add(int(path.stem.rsplit("-", 1)[1]))
            except (IndexError, ValueError):
                continue
    except OSError:
        pass
    return sorted(index for index in found if 0 <= index < MAX_CLUSTER_PCS * SLOTS_PER_PC)


def _normalize_node_keys(value) -> tuple[str, ...]:
    """Accept legacy single-node leases and compound-video node identities."""
    raw = value if isinstance(value, (list, tuple, set)) else (value,)
    seen = set()
    result = []
    for item in raw:
        name = str(item or "").strip()
        if not name:
            continue
        token = name.casefold()
        if token not in seen:
            seen.add(token)
            result.append(name)
    return tuple(result or ("__unknown_node__",))


def _acquire_admission_lock(root: Path, deadline: float, stop_event=None) -> Path | None:
    """Serialize node-conflict check and slot creation across PCs on the share."""
    lock_path = root / "node-admission.lock"
    first_attempt = True
    while first_attempt or time.monotonic() < deadline:
        first_attempt = False
        if stop_event is not None and stop_event.is_set():
            return None
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"pid": os.getpid(), "created_at": _utc_iso(), "expires_at": time.time() + 30}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            return lock_path
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > 30:
                    stale = lock_path.with_name(lock_path.name + ".expired." + uuid.uuid4().hex)
                    os.rename(lock_path, stale)
                    stale.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
        except OSError:
            return None
        time.sleep(min(POLL_SECONDS, max(0.01, deadline - time.monotonic())))
    return None


def _root(cfg: dict[str, Any]) -> Path:
    folder = str(cfg.get("folder") or "").strip()
    manifest = cfg.get("manifest") or {}
    cluster_id = str(manifest.get("cluster_id") or "").strip()
    if not folder or not cluster_id:
        raise ValueError("Folder exchange atau cluster_id manifest belum tersedia")
    # Use the stable cluster ID, not the manifest epoch, so an accidental
    # epoch mismatch cannot create two independent sets of three live slots.
    return Path(folder).expanduser() / "UAIP-exchange-v1" / ("cluster-" + cluster_id) / "analysis-slot-leases"


def _read(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        raw = path.read_text(encoding="utf-8")
        if len(raw) > 64 * 1024:
            return None
        value = json.loads(raw)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _is_expired(path: Path, payload: dict[str, Any] | None, now: float) -> bool:
    if payload is not None:
        try:
            return float(payload.get("expires_at") or 0) < now
        except (TypeError, ValueError):
            pass
    try:
        return now - path.stat().st_mtime > LEASE_TTL_SECONDS
    except OSError:
        return False


def _reclaim_stale(path: Path, now: float) -> bool:
    payload = _read(path)
    if not _is_expired(path, payload, now):
        return False
    stale = path.with_name(path.name + ".expired." + uuid.uuid4().hex)
    try:
        # Atomic rename ensures only one contender can remove a stale owner.
        os.rename(path, stale)
    except (FileNotFoundError, FileExistsError, PermissionError, OSError):
        return False
    try:
        stale.unlink(missing_ok=True)
    except OSError:
        pass
    return True


class AnalysisSlotLease:
    def __init__(self, path: Path | None, payload: dict[str, Any] | None, *, enforced: bool,
                 on_lost=None):
        self.path = path
        self.payload = payload or {}
        self.enforced = bool(enforced)
        self._on_lost = on_lost
        self._stop = threading.Event()
        self._lost = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def valid(self) -> bool:
        return not self.enforced or not self._lost.is_set()

    @property
    def lease_id(self) -> str | None:
        return str(self.payload.get("lease_id") or "") or None

    def __enter__(self):
        if self.enforced and self.path is not None:
            self._thread = threading.Thread(target=self._heartbeat_loop,
                                            name="uaip-analysis-slot-heartbeat", daemon=True)
            self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self.release()
        return False

    def _mark_lost(self):
        if not self._lost.is_set():
            self._lost.set()
            if callable(self._on_lost):
                try:
                    self._on_lost()
                except Exception:
                    pass

    def _heartbeat_once(self) -> bool:
        if self.path is None:
            return True
        current = _read(self.path)
        if not current or current.get("lease_id") != self.lease_id:
            return False
        now = time.time()
        updated = {**current, "heartbeat_at": _utc_iso(), "expires_at": now + LEASE_TTL_SECONDS}
        temp = self.path.with_name(self.path.name + "." + str(self.lease_id) + ".tmp")
        try:
            temp.write_text(json.dumps(updated, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            latest = _read(self.path)
            if not latest or latest.get("lease_id") != self.lease_id:
                temp.unlink(missing_ok=True)
                return False
            os.replace(temp, self.path)
            self.payload = updated
            return True
        except OSError:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
            return False

    def _heartbeat_loop(self):
        failures = 0
        while not self._stop.wait(HEARTBEAT_SECONDS):
            if self._heartbeat_once():
                failures = 0
            else:
                failures += 1
                if failures >= 2:
                    self._mark_lost()
                    return

    def release(self):
        if self.path is None or not self.lease_id:
            return
        current = _read(self.path)
        if current and current.get("lease_id") == self.lease_id:
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass


def status(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return shared slot availability. Folder mode fails closed on share errors."""
    if cfg is None:
        from . import multipc
        cfg = multipc.configuration()
    mode = str(cfg.get("mode") or "independent")
    if mode != "folder":
        note = ("Offline snapshot tidak menyediakan batas slot cluster real-time; hanya batas lokal yang aktif."
                if mode == "offline" else "Mode independent: batas slot hanya berlaku pada PC ini.")
        return {"mode": mode, "enforced": False, "capacity": SLOTS_PER_PC,
                "slots_per_pc": SLOTS_PER_PC, "registered_pcs": 1,
                "active_slots": None, "free_slots": None, "slots": [], "note": note}
    try:
        root = _root(cfg)
        root.mkdir(parents=True, exist_ok=True)
        now = time.time()
        capacity = _cluster_capacity(cfg)
        registered_pcs = max(1, capacity // SLOTS_PER_PC)
        scan_limit = max(capacity, (max(_existing_slot_indices(root)) + 1) if _existing_slot_indices(root) else 0)
        rows = []
        for index in range(scan_limit):
            path = root / f"analysis-slot-{index:02d}.json"
            payload = _read(path)
            if payload and _is_expired(path, payload, now):
                _reclaim_stale(path, now)
                payload = _read(path)
            if payload:
                rows.append({"slot": index, "state": "active",
                             "pc_id": payload.get("pc_id"), "job_id": payload.get("job_id"),
                             "node_key": payload.get("node_key"),
                             "node_keys": list(payload.get("node_keys") or ([payload.get("node_key")] if payload.get("node_key") else [])),
                             "heartbeat_at": payload.get("heartbeat_at"),
                             "expires_at": payload.get("expires_at")})
            elif path.exists():
                # A fresh but unreadable lease is treated as occupied, never free.
                rows.append({"slot": index, "state": "unknown", "note": "Lease file unreadable; fail-closed"})
            elif index < capacity:
                rows.append({"slot": index, "state": "free"})
            else:
                rows.append({"slot": index, "state": "disabled", "note": "Slot di luar kapasitas cluster aktif"})
        active = sum(1 for row in rows if row["state"] in ("active", "unknown"))
        return {"mode": mode, "enforced": True, "capacity": capacity,
                "slots_per_pc": SLOTS_PER_PC, "registered_pcs": registered_pcs,
                "active_slots": active, "free_slots": max(0, capacity - active),
                "slots": rows, "note": f"Kapasitas cluster {capacity} slot = {SLOTS_PER_PC} slot per PC × {registered_pcs} PC; dispatcher lokal tetap maksimal {SLOTS_PER_PC} video/PC."}
    except Exception as exc:
        capacity = _cluster_capacity(cfg)
        return {"mode": mode, "enforced": True, "capacity": capacity,
                "slots_per_pc": SLOTS_PER_PC,
                "active_slots": None, "free_slots": 0, "slots": [],
                "error": str(exc)[:500],
                "note": "Folder lease tidak dapat dibaca; dispatcher berhenti fail-closed agar batas cluster tidak terlampaui."}


def acquire(*, node_key, job_id: str | int, video_id: str | int,
            wait_seconds: float = 3.0, stop_event=None, on_lost=None,
            cfg: dict[str, Any] | None = None) -> AnalysisSlotLease:
    """Acquire one shared slot and reserve every canonical node in a compound source."""
    from ..core.uaip.admission import AdmissionDeferred, AdmissionStopped
    node_keys = _normalize_node_keys(node_key)
    if cfg is None:
        try:
            from . import multipc
            cfg = multipc.configuration()
        except Exception as exc:
            raise AdmissionDeferred(f"Konfigurasi Multi-PC tidak dapat diverifikasi untuk lease cluster: {exc}") from exc
    if str(cfg.get("mode") or "independent") != "folder":
        return AnalysisSlotLease(None, {"node_key": node_keys[0], "node_keys": list(node_keys)}, enforced=False, on_lost=on_lost)
    try:
        root = _root(cfg)
        root.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        raise AdmissionDeferred(f"Folder lease analisis cluster tidak tersedia: {exc}") from exc

    identity = cfg.get("self") or {}
    pc_id = str(identity.get("id") or "unknown-pc") if isinstance(identity, dict) else str(identity or "unknown-pc")
    manifest = cfg.get("manifest") or {}
    cluster_id = str(manifest.get("cluster_id") or "")
    epoch = str(cfg.get("epoch") or "")
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    last_conflict = []
    while True:
        if stop_event is not None and stop_event.is_set():
            raise AdmissionStopped("Analisis dihentikan sebelum memperoleh slot cluster")
        lock_path = _acquire_admission_lock(root, deadline, stop_event=stop_event)
        if lock_path is None:
            if stop_event is not None and stop_event.is_set():
                raise AdmissionStopped("Analisis dihentikan sebelum memperoleh lock admission cluster")
            if time.monotonic() >= deadline:
                raise AdmissionDeferred("Lock admission folder cluster tidak tersedia; pekerjaan dikembalikan ke antrean durable")
            continue
        try:
            now = time.time()
            capacity = _cluster_capacity(cfg)
            existing_indices = _existing_slot_indices(root)
            scan_limit = max(capacity, (max(existing_indices) + 1) if existing_indices else 0)
            occupied = []
            free_paths = []
            for index in range(scan_limit):
                path = root / f"analysis-slot-{index:02d}.json"
                payload = _read(path)
                if payload and _is_expired(path, payload, now):
                    _reclaim_stale(path, now)
                    payload = _read(path)
                if payload:
                    existing = _normalize_node_keys(payload.get("node_keys") or payload.get("node_key"))
                    occupied.append((index, existing))
                elif path.exists():
                    # An unreadable but fresh lease is occupied, not free.
                    occupied.append((index, ("__unknown_node__",)))
                elif index < capacity:
                    free_paths.append((index, path))
            requested = {value.casefold() for value in node_keys}
            conflicts = sorted({value for _, existing in occupied for value in existing
                                if value.casefold() in requested})
            if conflicts:
                last_conflict = conflicts
            elif free_paths:
                index, path = free_paths[0]
                lease_id = uuid.uuid4().hex
                payload = {
                    "schema": 2, "cluster_id": cluster_id, "epoch": epoch,
                    "slot": index, "lease_id": lease_id, "pc_id": pc_id,
                    "job_id": str(job_id), "video_id": str(video_id),
                    "node_key": node_keys[0], "node_keys": list(node_keys),
                    "created_at": _utc_iso(), "heartbeat_at": _utc_iso(),
                    "expires_at": now + LEASE_TTL_SECONDS,
                }
                try:
                    fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as stream:
                        json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
                        stream.flush()
                        os.fsync(stream.fileno())
                    return AnalysisSlotLease(path, payload, enforced=True, on_lost=on_lost)
                except FileExistsError:
                    # An uncoordinated legacy worker may have raced the admission lock.
                    continue
                except OSError as exc:
                    raise AdmissionDeferred(f"Tidak dapat mengklaim slot analisis cluster: {exc}") from exc
        finally:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass
        if time.monotonic() >= deadline:
            if last_conflict:
                raise AdmissionDeferred("Simpul compound sedang dianalisis PC lain: " + ", ".join(last_conflict[:8]) + "; pekerjaan tetap di antrean durable")
            raise AdmissionDeferred(
                ("Tiga slot analisis cluster sedang digunakan PC lain; pekerjaan dikembalikan ke antrean durable"
                 if _cluster_capacity(cfg) == 3 else
                 f"Seluruh {_cluster_capacity(cfg)} slot analisis cluster sedang digunakan PC lain; pekerjaan dikembalikan ke antrean durable")
            )
        time.sleep(min(POLL_SECONDS, max(0.01, deadline - time.monotonic())))

