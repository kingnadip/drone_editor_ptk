"""Canonical, portable storage layout for DroneVideoPlatform.

Application source remains in its extracted folder. In portable mode, all
mutable application data, runtimes, models, caches, logs, secrets and backups
live under ``<application root>/.dvp``. Legacy per-user storage remains supported
for older releases, but a portable release never silently follows an old anchor.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


@dataclass(frozen=True)
class StorageLayout:
    home: Path
    data: Path
    runtime: Path
    python_env: Path
    ai_runtime: Path
    ai_cache: Path
    torch_site: Path
    torch_training: Path
    logs: Path
    secrets: Path
    temp: Path
    backups: Path
    ollama_models: Path
    portable_root: Path | None = None

    def environment(self) -> dict[str, str]:
        return {
            "DVP_PORTABLE_MODE": "1" if self.portable_root is not None else "0",
            **({"DVP_PORTABLE_ROOT": str(self.portable_root)} if self.portable_root is not None else {}),
            "DVP_HOME": str(self.home),
            "DVP_STORAGE_ROOT": str(self.home),
            "DVP_DATA_DIR": str(self.data),
            "ADT_DATA_DIR": str(self.data),
            "DVP_RUNTIME_ROOT": str(self.runtime),
            "DVP_PYTHON_ENV": str(self.python_env),
            "DVP_AI_RUNTIME_ROOT": str(self.ai_runtime),
            "DVP_AI_CACHE_ROOT": str(self.ai_cache),
            "DVP_TORCH_SITE": str(self.torch_site),
            "DVP_TORCH_TRAINING_SITE": str(self.torch_training),
            "DVP_TRAINING_SITE": str(self.torch_training),
            "DVP_LOG_DIR": str(self.logs),
            "DVP_SECRETS_DIR": str(self.secrets),
            "DVP_TEMP_DIR": str(self.temp),
            "DVP_BACKUP_DIR": str(self.backups),
            "DVP_OLLAMA_MODELS": str(self.ollama_models),
        }

    def ensure(self) -> None:
        anchor = None if self.portable_root is not None else _read_storage_anchor(_storage_anchor_path(os.environ))
        if anchor is not None and str(os.environ.get("DVP_STORAGE_OVERRIDE", "")).lower() not in {"1", "true", "yes", "on"}:
            pinned_data = anchor[1] or anchor[0] / "data"
            if self.data.absolute() == pinned_data.absolute() and not pinned_data.is_dir():
                raise RuntimeError(f"Folder data persisten tidak tersedia: {pinned_data}")
        for path in (self.home, self.data, self.runtime, self.ai_runtime,
                     self.ai_cache, self.torch_site, self.torch_training,
                     self.logs, self.secrets, self.temp, self.backups, self.ollama_models):
            path.mkdir(parents=True, exist_ok=True)
        # Verify both selected roots are writable before pinning. A folder that
        # can be created but not written must not become the permanent database root.
        for root in (self.home, self.data):
            probe = root / f".dvp-storage-probe-{os.getpid()}.tmp"
            try:
                with probe.open("xb") as handle:
                    handle.write(b"storage probe")
                    handle.flush()
                    os.fsync(handle.fileno())
            finally:
                probe.unlink(missing_ok=True)
        # Pin only after the selected data directories are actually writable.
        if self.portable_root is None:
            persist_storage_anchor(self)


def _is_portable(values: Mapping[str, str]) -> bool:
    return str(values.get("DVP_PORTABLE_MODE") or "").strip().casefold() in {"1", "true", "yes", "on"}


def _default_home(env: Mapping[str, str], platform_name: str | None = None,
                  d_drive_exists: bool | None = None, app_root: Path | None = None) -> Path:
    platform_name = platform_name or os.name
    if _is_portable(env):
        portable_root = env.get("DVP_PORTABLE_ROOT")
        if portable_root:
            return Path(portable_root).expanduser() / ".dvp"
        return (app_root or Path(__file__).resolve().parents[3]) / ".dvp"
    if platform_name == "nt":
        if d_drive_exists is None:
            d_drive_exists = Path("D:/").exists()
        if d_drive_exists:
            import re
            domain = re.sub(r"[^A-Za-z0-9._-]+", "_", str(env.get("USERDOMAIN") or "LOCAL"))[:64]
            user = re.sub(r"[^A-Za-z0-9._-]+", "_", str(env.get("USERNAME") or "default"))[:64]
            return Path("D:/DVP/Users") / f"{domain}_{user}"
        local = env.get("LOCALAPPDATA") or env.get("APPDATA")
        if local:
            return Path(local).expanduser() / "DVP"
        return (app_root or Path(__file__).resolve().parents[3]) / ".dvp"
    xdg = env.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg).expanduser() / "DVP"
    return Path.home() / ".local" / "share" / "DVP"


def _storage_anchor_path(values: Mapping[str, str], anchor_path: Path | None = None) -> Path | None:
    if _is_portable(values):
        return None
    if anchor_path is not None:
        return Path(anchor_path).expanduser()
    local_root = values.get("LOCALAPPDATA") or values.get("APPDATA")
    if not local_root:
        return None
    return Path(local_root).expanduser() / "DroneVideoPlatform" / "storage-location.json"


def _read_storage_anchor(path: Path | None) -> tuple[Path, Path | None] | None:
    if path is None or not path.is_file():
        return None
    import json
    try:
        # Windows PowerShell 5.1's ConvertTo-Json / Set-Content can leave a UTF-8
        # BOM on this shared anchor. Accept both BOM and no-BOM UTF-8 without
        # rewriting the file: the anchor is authoritative and must remain intact.
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, dict) or payload.get("schema") != 1:
            raise ValueError("Storage anchor memiliki schema yang tidak dikenal.")
        home_value = payload.get("home")
        data_value = payload.get("data")
        if not isinstance(home_value, str) or not home_value.strip():
            raise ValueError("Storage anchor tidak memiliki path home yang valid.")
        home = Path(home_value).expanduser()
        if not home.is_absolute():
            raise ValueError("Storage anchor home harus berupa path absolut.")
        data = Path(data_value).expanduser() if isinstance(data_value, str) and data_value.strip() else None
        if data is not None and not data.is_absolute():
            raise ValueError("Storage anchor data harus berupa path absolut.")
        return home.absolute(), data.absolute() if data is not None else None
    except (OSError, ValueError, TypeError) as exc:
        # Fail closed: silently selecting a new storage root makes existing
        # projects appear to have vanished and can split one installation's DB.
        raise RuntimeError(f"Storage anchor tidak dapat dibaca: {exc}") from exc


def persist_storage_anchor(layout: StorageLayout, env: Mapping[str, str] | None = None,
                           anchor_path: Path | None = None) -> Path | None:
    """Pin the first successfully prepared storage root for the current user.

    Existing anchors are immutable unless DVP_STORAGE_OVERRIDE is explicitly
    enabled. This prevents later launches from silently choosing a new, empty DB.
    """
    values = os.environ if env is None else env
    path = _storage_anchor_path(values, anchor_path)
    if path is None:
        return None
    override = str(values.get("DVP_STORAGE_OVERRIDE") or "").strip().casefold() in {"1", "true", "yes", "on"}
    if path.is_file() and not override:
        # Validate the existing pin before leaving it untouched.
        _read_storage_anchor(path)
        return path
    import json
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema": 1, "home": str(layout.home.absolute()),
               "data": str(layout.data.absolute()),
               "pinned_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(timespec="seconds")}
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with temporary.open("r+b") as handle:
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def resolve_storage_layout(env: Mapping[str, str] | None = None, *,
                           platform_name: str | None = None,
                           d_drive_exists: bool | None = None,
                           app_root: Path | None = None,
                           anchor_path: Path | None = None) -> StorageLayout:
    values = os.environ if env is None else env
    portable_root = None
    if _is_portable(values):
        root_value = values.get("DVP_PORTABLE_ROOT")
        portable_root = Path(root_value).expanduser().absolute() if root_value else (app_root or Path(__file__).resolve().parents[3]).absolute()
        home = portable_root / ".dvp"
        data = home / "data"
        runtime = home / "runtime"
        python_env = runtime / "backend-venv"
        ai_runtime = home / "ai" / "environments"
        ai_cache = home / "ai" / "cache"
        torch_site = home / "ai" / "torch"
        torch_training = home / "ai" / "torch-training"
        logs = home / "logs"
        secrets = home / "secrets"
        temp = home / "tmp"
        backups = home / "backups"
        ollama_models = home / "ai" / "ollama" / "models"
        return StorageLayout(home, data, runtime, python_env, ai_runtime, ai_cache,
                             torch_site, torch_training, logs, secrets, temp, backups,
                             ollama_models, portable_root)
    explicit_home = values.get("DVP_HOME") or values.get("DVP_STORAGE_ROOT")
    explicit_data = values.get("ADT_DATA_DIR") or values.get("DVP_DATA_DIR")
    # The per-user storage anchor is authoritative once created. Old launcher
    # processes often leave inherited DVP_HOME/ADT_DATA_DIR values in the
    # environment; allowing those stale values to win silently opens a fresh,
    # empty database after restart. Explicit path changes require the opt-in
    # DVP_STORAGE_OVERRIDE=1 flag.
    explicit_override = str(values.get("DVP_STORAGE_OVERRIDE") or "").strip().casefold() in {"1", "true", "yes", "on"}
    anchor = _storage_anchor_path(values, anchor_path)
    anchored = _read_storage_anchor(anchor) if not explicit_override else None
    if anchored:
        home, anchored_data = anchored
        explicit_home = None
        explicit_data = None
    elif explicit_home:
        home = Path(explicit_home).expanduser()
        anchored_data = None
    else:
        home = _default_home(values, platform_name, d_drive_exists, app_root)
        anchored_data = None
    home = home.absolute()
    data_value = explicit_data or (str(anchored_data) if anchored_data else None)
    data = Path(data_value).expanduser().absolute() if data_value else home / "data"
    runtime = Path(values.get("DVP_RUNTIME_ROOT") or (home / "runtime")).expanduser().absolute()
    python_env = Path(values.get("DVP_PYTHON_ENV") or (runtime / "backend-venv")).expanduser().absolute()
    ai_runtime = Path(values.get("DVP_AI_RUNTIME_ROOT") or (home / "ai" / "environments")).expanduser().absolute()
    ai_cache = Path(values.get("DVP_AI_CACHE_ROOT") or (home / "ai" / "cache")).expanduser().absolute()
    torch_site = Path(values.get("DVP_TORCH_SITE") or (home / "ai" / "torch")).expanduser().absolute()
    torch_training = Path(values.get("DVP_TORCH_TRAINING_SITE") or (home / "ai" / "torch-training")).expanduser().absolute()
    legacy_data_override = bool(data_value and not explicit_home and not anchored)
    logs_default = data / "logs" if legacy_data_override else home / "logs"
    backups_default = data / "maintenance" / "backups" if legacy_data_override else home / "backups"
    logs = Path(values.get("DVP_LOG_DIR") or logs_default).expanduser().absolute()
    secrets = Path(values.get("DVP_SECRETS_DIR") or (home / "secrets")).expanduser().absolute()
    temp = Path(values.get("DVP_TEMP_DIR") or (home / "tmp")).expanduser().absolute()
    backups = Path(values.get("DVP_BACKUP_DIR") or backups_default).expanduser().absolute()
    ollama_models = Path(values.get("DVP_OLLAMA_MODELS") or (home / "ai" / "ollama" / "models")).expanduser().absolute()
    return StorageLayout(home, data, runtime, python_env, ai_runtime, ai_cache,
                         torch_site, torch_training, logs, secrets, temp, backups, ollama_models, None)
