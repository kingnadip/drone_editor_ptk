"""Reliable Windows launcher for Drone Video Platform.

The launcher repairs partial Python/npm installations, preserves existing frontend
builds, and starts the backend even when the frontend toolchain is unavailable.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import time
import traceback
import threading
from contextlib import contextmanager
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Callable, Sequence

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
FRONTEND = ROOT / "frontend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))
from app.core.frontend_release import (frontend_bundle_is_current, frontend_bundle_validation_errors,
                                       frontend_source_fingerprint, installation_id)
from app.core.storage_layout import resolve_storage_layout
# Keep the backend environment outside the deeply nested project directory.
# Windows pip wheels such as lxml contain long internal paths; installing into
# <project>\backend\.venv can exceed MAX_PATH on ordinary user Downloads paths.
_INITIAL_STORAGE = resolve_storage_layout(app_root=ROOT)
VENV = _INITIAL_STORAGE.python_env
VENV_PY = VENV / "Scripts" / "python.exe" if os.name == "nt" else VENV / "bin" / "python"
REQUIREMENTS = BACKEND / "requirements.txt"
PORT_RANGE = range(8000, 8011)
from app.core.release_identity import RECOVERY_REVISION

def expected_app_version() -> str:
    try:
        package = json.loads((FRONTEND / "package.json").read_text(encoding="utf-8"))
        return str(package.get("version") or "")
    except (OSError, ValueError, TypeError):
        return ""


CURRENT_RELEASE_VERSION = expected_app_version()


class PortableWorkspaceBlocked(RuntimeError):
    """A fail-closed portable migration needs operator handover before retry."""



def health_contract_error(payload: object, expected_version: str | None = None,
                          expected_installation: str | None = None,
                          expected_frontend_fingerprint: str | None = None) -> str | None:
    """Return a diagnostic when HTTP 200 is not a valid DVP readiness response.

    A successful HTTP status alone is insufficient: an unrelated local service or
    an older DVP instance can answer the same port. Validate the API identity,
    version and explicit liveness status before treating startup as successful.
    """
    if not isinstance(payload, dict):
        return "respons bukan objek JSON."
    app_name = str(payload.get("app") or "").strip()
    if app_name != "Drone Video Platform":
        return f"endpoint bukan Drone Video Platform (app={app_name or 'kosong'})."
    expected = str(expected_version or "").strip()
    actual = str(payload.get("version") or "").strip()
    if expected and actual != expected:
        return (f"versi backend tidak cocok: launcher mengharapkan {expected}, "
                f"tetapi backend melaporkan {actual or 'kosong'}.")
    if expected_installation:
        actual_installation = str(payload.get("installation_id") or "").strip()
        if actual_installation != expected_installation:
            return ("instance backend berasal dari folder instalasi berbeda atau belum mendukung "
                    f"identitas instalasi (expected={expected_installation}, actual={actual_installation or 'missing'}).")
    if expected_frontend_fingerprint:
        actual_fingerprint = str(payload.get("frontend_source_fingerprint") or "").strip()
        if actual_fingerprint != expected_frontend_fingerprint:
            return ("source frontend pada backend aktif tidak cocok dengan paket saat ini "
                    f"(expected={expected_frontend_fingerprint[:16]}, actual={actual_fingerprint[:16] or 'missing'}).")
    # Current releases must prove that the in-memory backend loaded the scheduler
    # module from this exact extracted folder, not merely answer with the right port.
    if actual == CURRENT_RELEASE_VERSION and expected == CURRENT_RELEASE_VERSION:
        actual_recovery = str(payload.get("recovery_revision") or "").strip()
        if actual_recovery != RECOVERY_REVISION:
            return ("recovery revision backend tidak cocok: "
                    f"expected={RECOVERY_REVISION}, actual={actual_recovery or 'missing'}.")
        runtime = payload.get("admission_runtime")
        if not isinstance(runtime, dict) or not runtime.get("helper_available"):
            return "admission runtime signature missing or _background_aging_seconds is unavailable."
        module_file = str(runtime.get("module_file") or "")
        expected_module = BACKEND / "app" / "core" / "uaip" / "admission.py"
        try:
            if not module_file or Path(module_file).resolve() != expected_module.resolve():
                return ("backend loaded an admission module from a different source folder "
                        f"(expected={expected_module}, actual={module_file or 'missing'}).")
        except OSError:
            return "admission runtime module path could not be verified."
    if str(payload.get("status") or "").strip().lower() != "ok":
        return f"status API bukan 'ok' (status={payload.get('status')!r})."
    return None


def stop_process(proc: subprocess.Popen, *, timeout: float = 8.0) -> None:
    """Stop the backend deterministically; kill it if graceful shutdown stalls."""
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=max(1.0, float(timeout)))
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def user_data_root() -> Path:
    return resolve_storage_layout(app_root=ROOT).data


def user_log_root() -> Path:
    return resolve_storage_layout(app_root=ROOT).logs


def configure_environment() -> dict[str, str]:
    env = os.environ.copy()
    layout = resolve_storage_layout(env, app_root=ROOT)
    env.update(layout.environment())
    data_dir = layout.data
    layout.ensure()
    # Short temporary paths also protect pip's wheel extraction on Windows.
    env["TEMP"] = str(layout.temp)
    env["TMP"] = str(layout.temp)
    env["TORCH_HOME"] = str(layout.ai_cache / "torch")
    env["DVP_CONTROL_PYTHON"] = str(Path(sys.executable).resolve())
    # Package caches live outside the extracted release folder so a new ZIP or
    # interrupted network install can reuse verified tarballs/wheels. Never put
    # these under frontend/node_modules: npm ci is allowed to replace that tree.
    # DVP-Runtime is the stable runtime home label; the actual directory remains
    # package-independent under the resolved portable/user storage root.
    npm_cache = layout.runtime / "npm-cache"
    pip_cache = layout.runtime / "pip-cache"
    npm_cache.mkdir(parents=True, exist_ok=True)
    pip_cache.mkdir(parents=True, exist_ok=True)
    env["NPM_CONFIG_CACHE"] = str(npm_cache)
    env["NPM_CONFIG_FETCH_RETRIES"] = "5"
    env["NPM_CONFIG_FETCH_TIMEOUT"] = "300000"
    env["NPM_CONFIG_FETCH_RETRY_MINTIMEOUT"] = "10000"
    env["NPM_CONFIG_FETCH_RETRY_MAXTIMEOUT"] = "120000"
    env["NPM_CONFIG_FETCH_RETRY_FACTOR"] = "2"
    env["NPM_CONFIG_PREFER_OFFLINE"] = "true"
    env["PIP_CACHE_DIR"] = str(pip_cache)
    env["PIP_RETRIES"] = "5"
    env["PIP_DEFAULT_TIMEOUT"] = "120"
    env["PIP_PROGRESS_BAR"] = "on"
    env["NPM_CONFIG_PROGRESS"] = "true"
    env["PYTHONPATH"] = str(BACKEND) + os.pathsep + env.get("PYTHONPATH", "")
    # The same start.bat process owns frontend repair and exposes its live state
    # through the local API, so users never need a separate repair launcher.
    env["DVP_FRONTEND_REPAIR_STATE"] = str(layout.logs / "frontend-repair-status.json")
    env["DVP_APP_VERSION"] = expected_app_version()
    env["DVP_INSTALLATION_ID"] = expected_installation_id()
    env["DVP_FRONTEND_SOURCE_FINGERPRINT"] = expected_frontend_source_fingerprint()
    env["DVP_FRONTEND_REPAIR_ATTEMPTS"] = "1"
    # Local health probes must not pass through a corporate HTTP proxy.
    no_proxy = ",".join(filter(None, [env.get("no_proxy") or env.get("NO_PROXY", ""), "localhost", "127.0.0.1", "::1"]))
    env["NO_PROXY"] = env["no_proxy"] = no_proxy
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = no_proxy
    ffmpeg_bin = ROOT / "tools" / "ffmpeg" / "bin"
    if ffmpeg_bin.is_dir():
        env["PATH"] = str(ffmpeg_bin) + os.pathsep + env.get("PATH", "")
    env.setdefault("PYTHONUTF8", "1")
    # CPU-first profile for the 8-core / 16-GB class of workstation. These are
    # upper bounds only; backend telemetry may lower them further at runtime.
    env.setdefault("DVP_CPU_PROFILE", "auto")
    # Responsive is the default production policy. It limits the shared heavy
    # lane before the UI becomes unresponsive; a high-throughput profile remains
    # an explicit operator opt-in rather than an accidental startup default.
    env.setdefault("DVP_PERFORMANCE_PROFILE", "responsive")
    env.setdefault("DVP_CPU_INFERENCE_THREADS", "1")
    env.setdefault("DVP_CPU_MAX_CONCURRENT_AI_JOBS", "3")
    env.setdefault("DRONE_VIDEO_ANALYSIS_WORKERS", "3")
    env["PYTHONIOENCODING"] = "utf-8"
    env.setdefault("DVP_MAX_BACKGROUND_INSTALLERS", "1")
    env.setdefault("DVP_OPENVINO_CPU_PREFERRED", "1")
    env.setdefault("OMP_NUM_THREADS", "1")
    env.setdefault("MKL_NUM_THREADS", "1")
    env.setdefault("OPENBLAS_NUM_THREADS", "1")
    env.setdefault("NUMEXPR_NUM_THREADS", "1")
    env.setdefault("OMP_WAIT_POLICY", "PASSIVE")
    env.setdefault("KMP_BLOCKTIME", "0")
    env.setdefault("PIP_DISABLE_PIP_VERSION_CHECK", "1")
    env.setdefault("PIP_NO_INPUT", "1")
    return env


def setup_log_path(env: dict[str, str]) -> Path:
    log_dir = Path(env.get("DVP_LOG_DIR") or (Path(env["DVP_HOME"]) / "logs"))
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / f"startup-{datetime.now():%Y%m%d-%H%M%S}.log"


class Launcher:
    def __init__(self, env: dict[str, str], log_path: Path) -> None:
        self.env = env
        self.log_path = log_path
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.last_command_title = ""
        self.last_command = ""
        self.last_exit_code: int | None = None
        self.last_command_output = ""
        self.last_spawn_error: dict[str, object] | None = None
        self.node_version: str | None = None
        self.npm_version: str | None = None

    def log(self, message: str) -> None:
        line = message.rstrip()
        try:
            print(line, flush=True)
        except (OSError, UnicodeError):
            pass
        with self.log_path.open("a", encoding="utf-8", errors="replace") as stream:
            stream.write(line + "\n")

    def _capture_command_output(self, offset: int, title: str, command: Sequence[str], code: int) -> None:
        self.last_command_title = title
        self.last_command = subprocess.list2cmdline([str(x) for x in command])
        self.last_exit_code = int(code)
        try:
            with self.log_path.open("rb") as stream:
                stream.seek(0, os.SEEK_END)
                stream.seek(max(0, offset, stream.tell() - 65536))
                raw = stream.read(65536)
            output = raw.decode("utf-8", errors="replace")
        except OSError:
            output = ""
        # Keep the live status compact while preserving the complete log on disk.
        self.last_command_output = "\n".join(output.splitlines()[-100:])[-16000:]

    def run(self, title: str, command: Sequence[str], *, cwd: Path = ROOT,
            timeout: int = 900, env: dict[str, str] | None = None,
            fatal: bool = True) -> bool:
        self.log(f"\n[{datetime.now():%H:%M:%S}] {title}")
        command_text = subprocess.list2cmdline([str(x) for x in command])
        self.log("CMD: " + command_text)
        try:
            offset = self.log_path.stat().st_size if self.log_path.exists() else 0
        except OSError:
            offset = 0
        code = 127
        self.last_spawn_error = None
        try:
            with self.log_path.open("a", encoding="utf-8", errors="replace") as output:
                creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                if os.name == "nt" and any(token in title.casefold() for token in ("frontend", "npm", "vite")):
                    # Frontend install/build is noncritical to the API listener.
                    # Run it below normal priority so boot-time repair cannot
                    # monopolize CPU while backend workers and the desktop respond.
                    creation_flags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
                active_env = env or self.env
                show_live_output = (active_env.get("DVP_CLI_PROGRESS", "0") == "1"
                                    or bool(getattr(sys.stdout, "isatty", lambda: False)()))
                proc = subprocess.Popen(
                    [str(x) for x in command], cwd=str(cwd), env=active_env,
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=False, bufsize=0, creationflags=creation_flags,
                )
                assert proc.stdout is not None
                output_queue: queue.Queue[bytes | None] = queue.Queue(maxsize=256)
                abort_reader = threading.Event()

                def pump_output() -> None:
                    try:
                        # Keep raw carriage returns intact so pip/npm progress bars
                        # redraw in CMD instead of becoming a stream of blank lines.
                        while True:
                            chunk = proc.stdout.read(8192)
                            if not chunk:
                                break
                            while True:
                                try:
                                    output_queue.put(chunk, timeout=0.5)
                                    break
                                except queue.Full:
                                    if abort_reader.is_set():
                                        return
                    finally:
                        while not abort_reader.is_set():
                            try:
                                output_queue.put(None, timeout=0.5)
                                break
                            except queue.Full:
                                continue

                reader = threading.Thread(target=pump_output, name="dvp-startup-command-output", daemon=True)
                reader.start()
                started = time.monotonic()
                next_progress = 0
                sentinel_seen = False
                while proc.poll() is None or not sentinel_seen:
                    if stop_requested():
                        abort_reader.set()
                        stop_process(proc)
                        reader.join(timeout=2)
                        return False
                    elapsed = int(time.monotonic() - started)
                    if elapsed >= next_progress:
                        spinner = "|/-\\"[(elapsed // 5) % 4]
                        print(f"  [{spinner}] RUNNING | {elapsed}s elapsed | {title}", flush=True)
                        next_progress = elapsed + 5
                    if elapsed > timeout:
                        abort_reader.set()
                        proc.kill()
                        proc.wait()
                        reader.join(timeout=2)
                        code = 124
                        self._capture_command_output(offset, title, command, code)
                        self.log(f"[TIMEOUT] {title} melewati {timeout} detik.")
                        self.tail_log(40)
                        return False
                    try:
                        chunk = output_queue.get(timeout=0.25)
                    except queue.Empty:
                        chunk = b""
                    if chunk is None:
                        sentinel_seen = True
                    elif chunk:
                        decoded = chunk.decode("utf-8", errors="replace")
                        output.write(decoded)
                        output.flush()
                        if show_live_output:
                            try:
                                output_buffer = getattr(sys.stdout, "buffer", None)
                                if output_buffer is not None:
                                    output_buffer.write(chunk)
                                else:
                                    sys.stdout.write(decoded)
                                sys.stdout.flush()
                            except (OSError, UnicodeError):
                                pass
                    if proc.poll() is not None and sentinel_seen:
                        break
                code = int(proc.returncode or 0)
                reader.join(timeout=2)
        except OSError as exc:
            self.last_spawn_error = {
                "type": type(exc).__name__, "errno": getattr(exc, "errno", None),
                "winerror": getattr(exc, "winerror", None), "filename": getattr(exc, "filename", None),
                "filename2": getattr(exc, "filename2", None), "strerror": getattr(exc, "strerror", None),
            }
            self.log("[ERROR] Tidak dapat menjalankan perintah: " + json.dumps(self.last_spawn_error, ensure_ascii=False))
            code = 127
        self._capture_command_output(offset, title, command, code)
        if code == 0:
            self.log(f"[OK] {title}")
            return True
        self.log(f"[GAGAL] {title} (exit code {code}).")
        self.tail_log(50)
        return False

    def tail_log(self, lines: int = 30) -> None:
        try:
            with self.log_path.open("rb") as stream:
                stream.seek(0, os.SEEK_END)
                stream.seek(max(0, stream.tell() - 65536))
                content = stream.read(65536).decode("utf-8", errors="replace").splitlines()
            self.log("--- akhir log diagnostik ---")
            for row in content[-lines:]:
                print(row, flush=True)
            print("--- akhir log ---", flush=True)
        except OSError:
            pass


def expected_installation_id() -> str:
    return installation_id(FRONTEND)


def expected_frontend_source_fingerprint() -> str:
    return frontend_source_fingerprint(FRONTEND)


def valid_frontend_bundle() -> bool:
    """Require all module pages and a manifest matching current source contents."""
    try:
        return frontend_bundle_is_current(FRONTEND, FRONTEND / "dist", expected_app_version())
    except OSError:
        return False


def frontend_fresh() -> bool:
    # No mtime comparison: ZIP extraction, overlays and preserved dist timestamps
    # are not trustworthy. Only a matching SHA-256 source fingerprint is accepted.
    return valid_frontend_bundle()


def python_dependencies_healthy(python: Path, env: dict[str, str]) -> bool:
    code = (
        "import fastapi,uvicorn,numpy,cv2,psutil,yt_dlp,imageio_ffmpeg,docx,openpyxl,pptx,pypdf,xlrd,dotenv,multipart; "
        "assert hasattr(cv2, 'dnn') and hasattr(cv2.dnn, 'readNetFromONNX'); "
        "from packaging.version import Version; from yt_dlp.version import __version__; "
        "assert Version(__version__) >= Version('2026.11.23'), f'yt-dlp terlalu lama: {__version__}'; "
        "from app.downloader.ytdlp import find_ffmpeg; "
        "assert find_ffmpeg(); "
        "print('Python runtime import and yt-dlp version OK')"
    )
    try:
        result = subprocess.run([str(python), "-c", code], cwd=ROOT, env=env,
                                capture_output=True, text=True, timeout=90, check=False)
        if result.returncode != 0:
            detail = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
            print(
                f"[RUNTIME PROBE][FAIL] python={python} exit={result.returncode}\n"
                + (detail[-5000:] if detail else "No stdout/stderr was returned by the dependency probe."),
                flush=True,
            )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[RUNTIME PROBE] {exc}", flush=True)
        return False


def verify_visual_runtime(launcher: Launcher, python: Path, env: dict[str, str]) -> bool:
    helper = ROOT / "scripts" / "ops" / "verify_visual_runtime.py"
    return launcher.run("Memvalidasi NumPy/OpenCV DNN", [str(python), str(helper), "--repair"],
                        timeout=1500, env=env)


def verify_admission_source_runtime(launcher: Launcher, python: Path, env: dict[str, str]) -> bool:
    """Verify the backend interpreter imports the scheduler from this extracted release."""
    expected_backend = str(BACKEND.resolve())
    probe = (
        "from pathlib import Path; from app.core.uaip import admission; "
        "p=Path(admission.__file__).resolve(); "
        f"expected=Path({expected_backend!r}).resolve(); "
        "assert callable(getattr(admission, '_background_aging_seconds', None)), "
        "'missing _background_aging_seconds'; "
        "assert p.is_relative_to(expected), f'wrong admission module path: {p}'; "
        "print(f'ADMISSION_RUNTIME_OK path={p} aging={admission._background_aging_seconds()}')"
    )
    return launcher.run("Memvalidasi source scheduler Trimmer", [str(python), "-c", probe],
                        cwd=BACKEND, timeout=45, env=env)


def _system_python_fallback(launcher: Launcher, env: dict[str, str], reason: str) -> Path | None:
    system_python = Path(sys.executable)
    if system_python.is_file() and python_dependencies_healthy(system_python, env):
        launcher.log(f"[WARN] Venv belum sehat ({reason}); memakai Python sistem karena semua modul inti dan FFmpeg lolos smoke-test.")
        if verify_visual_runtime(launcher, system_python, env):
            return system_python
    return None


def create_or_repair_venv(launcher: Launcher, env: dict[str, str]) -> Path | None:
    if sys.version_info < (3, 11):
        launcher.log(f"[GAGAL] Python launcher memakai {sys.version.split()[0]}; diperlukan Python 3.11+.")
        return None
    if sys.maxsize <= 2**32:
        launcher.log("[GAGAL] Python 32-bit terdeteksi. Pasang Python 3.11+ 64-bit.")
        return None

    if VENV_PY.is_file():
        try:
            probe = subprocess.run([str(VENV_PY), "-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"],
                                   capture_output=True, text=True, timeout=20, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            launcher.log(f"[WARN] Pemeriksaan Python venv gagal: {type(exc).__name__}: {exc}")
            probe = subprocess.CompletedProcess([], 1)
        expected_abi = f"{sys.version_info.major}.{sys.version_info.minor}"
        actual_abi = (probe.stdout or "").strip().splitlines()[-1] if probe.returncode == 0 and probe.stdout else ""
        if probe.returncode != 0:
            launcher.log("[WARN] Probe venv gagal sementara; environment dipertahankan. Retry dengan backoff, bukan membuat ulang runtime.")
            return _system_python_fallback(launcher, env, "venv interpreter temporarily unavailable")
        if actual_abi != expected_abi:
            suffix = "broken" if probe.returncode != 0 else f"python-{actual_abi or 'unknown'}"
            preserved = VENV.with_name(f".venv-{suffix}-{datetime.now():%Y%m%d-%H%M%S}")
            try:
                VENV.rename(preserved)
                if probe.returncode != 0:
                    launcher.log(f"[INFO] Virtual environment rusak dipindahkan ke {preserved.name} (tidak dihapus).")
                else:
                    launcher.log(f"[INFO] Venv Python {actual_abi} tidak cocok dengan host Python {expected_abi}; dipindahkan ke {preserved.name} tanpa menghapusnya.")
            except OSError as exc:
                launcher.log(f"[GAGAL] Venv lama tidak cocok/rusak tetapi tidak dapat dipindahkan: {exc}")
                return _system_python_fallback(launcher, env, "venv interpreter ABI mismatch")

    if not VENV_PY.is_file():
        VENV.parent.mkdir(parents=True, exist_ok=True)
        if not launcher.run("Membuat virtual environment", [sys.executable, "-m", "venv", str(VENV)],
                            timeout=240, env=env):
            return _system_python_fallback(launcher, env, "venv gagal dibuat")

    if python_dependencies_healthy(VENV_PY, env):
        launcher.log("[OK] Dependensi backend dapat diimpor; marker lama tidak dijadikan satu-satunya patokan.")
        launcher.log("[OK] NumPy/OpenCV DNN tervalidasi dalam smoke-test yang sama.")
        return VENV_PY

    # Repair a damaged OpenCV wheel first; the full dependency check still follows.
    verify_visual_runtime(launcher, VENV_PY, env)
    launcher.run("Memperbarui pip", [str(VENV_PY), "-m", "ensurepip", "--upgrade"], timeout=180, env=env, fatal=False)
    try:
        pip_ok = subprocess.run([str(VENV_PY), "-m", "pip", "--version"], capture_output=True,
                                text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        launcher.log(f"[WARN] Pemeriksaan pip pada venv gagal: {type(exc).__name__}: {exc}")
        pip_ok = subprocess.CompletedProcess([], 1)
    if pip_ok.returncode != 0:
        launcher.log("[GAGAL] pip tidak tersedia di virtual environment.")
        return _system_python_fallback(launcher, env, "pip tidak tersedia di venv")
    ok = launcher.run(
        "Memasang/memperbaiki dependensi backend (runtime path pendek)",
        [str(VENV_PY), "-m", "pip", "install", "--disable-pip-version-check", "--progress-bar", "on",
         "--retries", "5", "--timeout", "120", "--prefer-binary",
         "-r", str(REQUIREMENTS)],
        timeout=1800, env=env,
    )
    if not ok:
        launcher.log("[WARN] Instalasi belum selesai; runtime dan cache dipertahankan untuk retry terjadwal.")
    if not ok:
        marker = BACKEND / ".deps_installed"
        if marker.exists():
            try:
                marker.unlink()
            except OSError:
                pass
        return _system_python_fallback(launcher, env, "pip gagal; runtime parsial dipertahankan")
    if not verify_visual_runtime(launcher, VENV_PY, env):
        launcher.log("[GAGAL] Runtime visual OpenCV belum sehat sesudah perbaikan.")
        return _system_python_fallback(launcher, env, "OpenCV venv tidak sehat")
    if not python_dependencies_healthy(VENV_PY, env):
        launcher.log("[GAGAL] Modul backend masih gagal diimpor sesudah instalasi dependency.")
        return _system_python_fallback(launcher, env, "modul inti venv gagal diimpor")
    try:
        shutil.copy2(REQUIREMENTS, BACKEND / ".deps_installed")
    except OSError as exc:
        launcher.log(f"[WARN] Marker dependency tidak dapat ditulis: {exc}")
    return VENV_PY


def prepare_data(launcher: Launcher, python: Path, env: dict[str, str]) -> bool:
    target = Path(env["ADT_DATA_DIR"])
    target.mkdir(parents=True, exist_ok=True)
    if str(env.get("DVP_PORTABLE_MODE") or "").strip().lower() in {"1", "true", "yes", "on"}:
        marker = Path(env["DVP_HOME"]) / "portable-workspace-v1.json"
        if marker.is_file():
            launcher.log("[OK] Portable workspace sudah disiapkan; data operasional aktif dipertahankan dan legacy tidak diimpor ulang.")
            return True
        helper = ROOT / "scripts" / "ops" / "portable_workspace.py"
        okay = launcher.run(
            "Memeriksa/adopsi workspace portable dengan preservasi database yang sudah ada",
            [str(python), str(helper), "--prepare", "--root", str(ROOT),
             "--home", str(env["DVP_HOME"]), "--data", str(target)],
            timeout=1800, env=env,
        )
        if not okay and launcher.last_exit_code == 2:
            detail = launcher.last_command_output or "Portable workspace menolak migrasi demi melindungi data lama."
            blocked_line = next((line.strip() for line in reversed(detail.splitlines())
                                 if "[PORTABLE][BLOCKED]" in line), detail[-1800:])
            raise PortableWorkspaceBlocked(blocked_line)
        return okay
    marker = target / ".dvp-storage-migration-v1.json"
    # Legacy releases retain their conservative copy-only migration behavior.
    if marker.is_file() and env.get("DVP_FORCE_LEGACY_MIGRATION") != "1":
        launcher.log("[OK] Migrasi data persisten sudah tercatat; sumber lama tetap dipertahankan.")
        return True
    helper = ROOT / "scripts" / "ops" / "prepare_persistent_data.py"
    ok = launcher.run("Memeriksa dan menyiapkan data persisten", [str(python), str(helper)],
                      timeout=1800, env=env)
    if ok:
        try:
            marker.write_text(json.dumps({"version": 1, "completed_at": datetime.now().isoformat(),
                                          "source_roots_checked": True}, ensure_ascii=False, indent=2),
                              encoding="utf-8")
        except OSError as exc:
            launcher.log(f"[WARN] Marker migrasi tidak dapat ditulis; pemeriksaan ulang saat startup berikutnya: {exc}")
    return ok


def initialize_database(launcher: Launcher, python: Path, env: dict[str, str]) -> bool:
    # Run the same app bootstrap before optional AI discovery; DB migrations and
    # settings must exist before helper scripts query the model registry.
    return launcher.run("Inisialisasi database dan direktori aplikasi",
                        [str(python), "-m", "app.main", "--init-db"],
                        cwd=BACKEND, timeout=180, env=env)


def find_node_tools() -> tuple[str | None, str | None]:
    node, npm = shutil.which("node"), shutil.which("npm")
    candidates: list[Path] = []
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    candidates.append(Path(program_files) / "nodejs")
    if os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(os.environ["LOCALAPPDATA"]) / "Programs" / "nodejs")
    for folder in candidates:
        if not node and (folder / "node.exe").is_file():
            node = str(folder / "node.exe")
        if not npm and (folder / "npm.cmd").is_file():
            npm = str(folder / "npm.cmd")
    return node, npm


def ensure_node_tools(launcher: Launcher) -> tuple[str | None, str | None]:
    node, npm = find_node_tools()
    if node and npm:
        return node, npm
    if os.name == "nt":
        winget = shutil.which("winget")
        if winget:
            launcher.log("[INFO] Node.js/npm tidak ditemukan; mencoba memasang Node.js LTS gratis melalui WinGet.")
            launcher.run("Memasang Node.js LTS (opsional untuk membangun dashboard)",
                         [winget, "install", "--id", "OpenJS.NodeJS.LTS", "-e", "--scope", "user",
                          "--silent", "--accept-package-agreements", "--accept-source-agreements"],
                         timeout=600, fatal=False)
            node, npm = find_node_tools()
    return node, npm


def _npm_command(npm: str, node: str, args: Sequence[str]) -> list[str]:
    """Invoke npm.cmd safely on Windows without relying on shell quoting."""
    if os.name == "nt":
        npm_cli = Path(npm).resolve().parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
        if npm_cli.is_file():
            return [node, str(npm_cli), *args]
        return ["cmd.exe", "/d", "/s", "/c", subprocess.list2cmdline([npm, *args])]
    return [npm, *args]



def _attach_cached_dependency_tree(current_path: Path, store_path: Path, validator) -> str:
    """Attach a persistent dependency tree with junction and verified-copy fallback."""
    current_path.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if current_path.exists() or _path_is_reparse_or_symlink(current_path):
        if _path_is_reparse_or_symlink(current_path):
            _remove_directory_link(current_path)
        else:
            backup = current_path.with_name(f"node_modules.previous-{time.time_ns()}-{os.getpid()}")
            os.replace(current_path, backup)
    try:
        try:
            _create_directory_link(current_path, store_path)
            if not validator(current_path):
                raise RuntimeError("junction terpasang tetapi validasi dependency gagal")
            _prune_node_modules_backups(current_path, backup)
            return "junction"
        except Exception as junction_error:
            try:
                if current_path.exists() and not _path_is_reparse_or_symlink(current_path):
                    shutil.rmtree(current_path, ignore_errors=True)
                shutil.copytree(store_path, current_path)
                if not validator(current_path):
                    raise RuntimeError("copy fallback tidak lolos validasi dependency")
                _prune_node_modules_backups(current_path, backup)
                return "copy_fallback"
            except Exception as copy_error:
                if current_path.exists() and not _path_is_reparse_or_symlink(current_path):
                    shutil.rmtree(current_path, ignore_errors=True)
                if backup is not None and backup.exists() and not current_path.exists():
                    os.replace(backup, current_path)
                raise RuntimeError(
                    f"Junction gagal ({type(junction_error).__name__}: {junction_error}); "
                    f"copy fallback gagal ({type(copy_error).__name__}: {copy_error})"
                ) from copy_error
    except Exception:
        if backup is not None and backup.exists() and not current_path.exists():
            try:
                os.replace(backup, current_path)
            except OSError:
                pass
        raise


def ensure_youtube_bridge(launcher: Launcher) -> bool:
    """Provision the pinned YouTube fallback once in the persistent runtime cache."""
    bridge = BACKEND / "youtube_bridge"
    package = bridge / "package.json"
    if not package.is_file():
        launcher.log("[WARN] Manifest youtube_bridge/package.json tidak ditemukan.")
        return False
    try:
        package_data = json.loads(package.read_text(encoding="utf-8"))
        version = str((package_data.get("dependencies") or {}).get("youtubei.js") or "").strip()
        if not version:
            raise ValueError("dependency youtubei.js tidak dipin di package.json")
        key = hashlib.sha256(json.dumps(package_data, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    except (OSError, ValueError, TypeError) as exc:
        launcher.log(f"[WARN] Manifest youtube_bridge tidak valid: {type(exc).__name__}: {exc}")
        return False

    layout = resolve_storage_layout(launcher.env, app_root=ROOT)
    store_root = layout.runtime / "youtube-bridge-deps" / key
    store_modules = store_root / "node_modules"
    cached_package = store_modules / "youtubei.js" / "package.json"
    link = bridge / "node_modules"

    def package_is_valid(path: Path) -> bool:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return str(data.get("version") or "") == version
        except (OSError, ValueError, TypeError):
            return False

    if package_is_valid(cached_package):
        try:
            attach_mode = _attach_cached_dependency_tree(
                link, store_modules, lambda path: package_is_valid(path / "youtubei.js" / "package.json")
            )
            launcher.log(f"[OK] youtubei.js {version} memakai persistent dependency cache {key[:12]} ({attach_mode}).")
            return True
        except Exception as exc:
            launcher.log(f"[WARN] Cache youtubei.js valid tetapi attach gagal: {type(exc).__name__}: {exc}")
            return False

    # Adopt a valid release-local install instead of downloading it again.
    local_package = link / "youtubei.js" / "package.json"
    if package_is_valid(local_package) and not store_modules.exists() and not _path_is_reparse_or_symlink(link):
        try:
            store_root.mkdir(parents=True, exist_ok=True)
            os.replace(link, store_modules)
            shutil.copy2(package, store_root / "package.json")
            attach_mode = _attach_cached_dependency_tree(
                link, store_modules, lambda path: package_is_valid(path / "youtubei.js" / "package.json")
            )
            launcher.log(f"[OK] youtubei.js {version} dipindahkan ke persistent cache tanpa unduhan ulang ({attach_mode}).")
            return True
        except Exception as exc:
            if store_modules.is_dir() and not link.exists():
                try: shutil.copytree(store_modules, link)
                except OSError as restore_error:
                    launcher.log(f"[ERROR] Restore youtubei.js lokal gagal: {restore_error}")
            launcher.log(f"[WARN] Adopsi youtubei.js ke cache gagal: {type(exc).__name__}: {exc}")

    node, npm = ensure_node_tools(launcher)
    if not node or not npm:
        launcher.log("[WARN] Node/npm belum tersedia; fallback youtubei.js akan dicoba lagi pada startup berikutnya.")
        return False

    store_root.mkdir(parents=True, exist_ok=True)
    shutil.copy2(package, store_root / "package.json")
    # DVP-Runtime is the stable runtime home label; the actual directory remains
    # package-independent under the resolved portable/user storage root.
    npm_cache = layout.runtime / "npm-cache"
    npm_cache.mkdir(parents=True, exist_ok=True)
    install_env = launcher.env.copy()
    install_env["npm_config_cache"] = str(npm_cache)
    command = _npm_command(npm, node, ["install", "--progress", "--no-audit", "--no-fund", "--prefer-offline",
        "--fetch-retries=3", "--fetch-timeout=120000",
        "--fetch-retry-mintimeout=5000", "--fetch-retry-maxtimeout=60000",
        "--fetch-retry-factor=2"])
    ok = launcher.run("Memasang fallback YouTube youtubei.js ke persistent cache (hanya sekali)",
                      command, cwd=store_root, timeout=1200, env=install_env, fatal=False)
    if ok and package_is_valid(cached_package):
        try:
            attach_mode = _attach_cached_dependency_tree(
                link, store_modules, lambda path: package_is_valid(path / "youtubei.js" / "package.json")
            )
            launcher.log(f"[OK] youtubei.js {version} siap untuk fallback discovery tanpa API key ({attach_mode}).")
            return True
        except Exception as exc:
            launcher.log(f"[WARN] youtubei.js terpasang tetapi attach release gagal: {type(exc).__name__}: {exc}")
            return False
    launcher.log("[WARN] youtubei.js belum terpasang; discovery tetap mencoba yt-dlp dan konektor publik lain.")
    return False

def write_frontend_repair_state(env: dict[str, str], state: str, message: str,
                                *, attempt: int = 0, max_attempts: int = 1,
                                diagnostic: str | None = None,
                                log_path: str | None = None,
                                command: str | None = None,
                                exit_code: int | None = None,
                                reason_code: str | None = None) -> None:
    """Atomically publish the actual frontend build/install result for recovery UI."""
    raw_path = env.get("DVP_FRONTEND_REPAIR_STATE")
    if not raw_path:
        return
    path = Path(raw_path)
    payload = {
        "state": state,
        "message": message,
        "attempt": int(attempt),
        "max_attempts": int(max_attempts),
        "release_version": str(env.get("DVP_APP_VERSION") or expected_app_version()),
        "installation_id": str(env.get("DVP_INSTALLATION_ID") or expected_installation_id()),
        "source_fingerprint": str(env.get("DVP_FRONTEND_SOURCE_FINGERPRINT") or expected_frontend_source_fingerprint()),
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    optional = {
        "diagnostic": diagnostic,
        "log_path": log_path,
        "command": command,
        "exit_code": exit_code,
        "reason_code": reason_code,
    }
    payload.update({key: value for key, value in optional.items() if value not in (None, "")})
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except OSError:
        # Status display is useful, but filesystem status must never block the app.
        pass


def _append_command_output(launcher: Launcher, title: str, output: str) -> None:
    lines = [line for line in (output or "").splitlines() if line.strip()]
    if lines:
        launcher.log(f"[INFO] Detail {title}:")
        for line in lines[-30:]:
            launcher.log("  " + line[-500:])


def _frontend_failure_details(launcher: Launcher, fallback: str) -> tuple[str, str]:
    """Classify npm failures by explicit error codes, never by incidental words."""
    raw = str(getattr(launcher, "last_command_output", "") or "")
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    interesting = [line for line in lines if re.search(
        r"(DVP-BUILD-ERROR|\bFAIL\b|audit|error|failed|failure|cannot|could not|not found|resolve|vite|rollup|typescript|jsx|remote visual dependency|eai_again|econn|etimedout|enospc|npm err|exit code|spawnSync)",
        line, re.I)]
    excerpt = "\n".join((interesting or lines)[-18:])[-6000:]
    excerpt = re.sub(r"\x1b\[[0-9;]*m", "", excerpt)
    excerpt = re.sub(r"(?i)(//[^/:\s]+:[^@/\s]+@)", "//[redacted]@", excerpt)
    excerpt = re.sub(r"(?i)((?:_authToken|password|token)=)[^\s]+", r"\1[redacted]", excerpt)
    excerpt = excerpt or fallback
    lower = (raw + " " + fallback).casefold()
    preflight = re.search(r"\[DVP-BUILD-ERROR\]\s+stage=preflight\s+audit=([a-z0-9_-]+)", raw, re.I)
    audit_from_legacy_log = None
    if not preflight:
        for audit_name, marker in (
            ("motion_navigation", "[MOTION-TEST]"),
            ("ui_interaction", "[UI-CONTRACT-TEST]"),
            ("page_layout", "[LAYOUT-TEST]"),
            ("unified_clay_framework", "[FRAMEWORK-TEST]"),
        ):
            if any(marker.casefold() in line.casefold() and re.search(r"\b[1-9]\d* failed\b", line, re.I) for line in lines):
                audit_from_legacy_log = audit_name
                break
    audit_name = preflight.group(1).casefold() if preflight else audit_from_legacy_log
    npm_code_match = re.search(r"(?:npm\s+error\s+code|npm\s+err!?\s+code|\bcode\s*[:=])\s*([A-Z][A-Z0-9_-]+)", raw, re.I)
    npm_code = npm_code_match.group(1).upper() if npm_code_match else ""
    spawn_error = getattr(launcher, "last_spawn_error", None) or {}
    errno_match = re.search(r"\berrno\s*[:=]?\s*([A-Z][A-Z0-9_]+|-?\d+)", raw, re.I)
    errno = errno_match.group(1).upper() if errno_match else str(spawn_error.get("errno") or spawn_error.get("winerror") or "").upper()
    errno = {"-4058": "ENOENT", "-4092": "EACCES", "-4048": "EPERM", "-4082": "EBUSY", "-4071": "EINVAL", "-4060": "ENOSPC", "2": "ENOENT", "5": "EACCES", "32": "EBUSY", "87": "EINVAL"}.get(errno, errno)
    syscall_match = re.search(r"\bsyscall\s*[:=]?\s*([A-Za-z0-9_]+)", raw, re.I)
    syscall = syscall_match.group(1) if syscall_match else ""
    spawn_match = re.search(r"\bspawn(?:Sync)?\s+(.{1,500}?)(?:\s+(?:ENOENT|EACCES|EPERM|EBUSY|EINVAL|UNKNOWN)|$)", raw, re.I | re.S)
    lock_mismatch_phrases = (
        "package.json and package-lock.json are not in sync",
        "npm ci can only install packages when your package.json and package-lock.json are in sync",
        "invalid: lock file's",
    )
    if re.search(r"\[DVP-BUILD-ERROR\]\s+stage=postbuild\s+audit=local_assets", raw, re.I) or (not preflight and re.search(r"\[ASSET-AUDIT\] FAILED", raw, re.I)):
        reason = "frontend_asset_audit_failed"
    elif any(token in lower for token in ("gagal membuat junction dependency", "junction gagal", "dependency cache valid tetapi attach gagal", "copy fallback gagal")):
        reason = "dependency_cache_attach_failed"
    elif audit_name:
        reason = {
            "release_version_consistency": "frontend_release_consistency_audit_failed",
            "color_contrast": "frontend_contrast_audit_failed",
            "motion_navigation": "frontend_motion_audit_failed",
            "ui_interaction": "frontend_ui_audit_failed",
            "page_layout": "frontend_layout_audit_failed",
            "unified_clay_framework": "frontend_framework_audit_failed",
            "rev13510_compiler_export_ai_contract": "frontend_compiler_export_ai_audit_failed",
            "rev13516_hourly_shape_coordinator": "frontend_hourly_shape_coordinator_audit_failed",
            "source_assets": "frontend_source_asset_audit_failed",
        }.get(audit_name, "frontend_preflight_audit_failed")
    elif any(token in lower for token in ("cert_has_expired", "self_signed_cert_in_chain", "err_tls_cert_altname_invalid", "unable_to_verify_leaf_signature", "unable_to_get_issuer_cert_locally")):
        reason = "npm_registry_tls_error"
    elif any(token in lower for token in ("eai_again", "enotfound", "econnreset", "econnrefused", "etimedout", "network is unreachable", "could not resolve host", "socket hang up", "fetch failed", "err_socket")):
        reason = "npm_registry_unreachable"
    elif any(token in lower for token in ("enospc", "no space left", "disk full")):
        reason = "insufficient_disk_space"
    elif npm_code == "ELOCKVERIFY" or (npm_code in {"", "EUSAGE"} and any(phrase in lower for phrase in lock_mismatch_phrases)):
        reason = "dependency_lock_mismatch"
    elif npm_code == "EBADENGINE" or "unsupported engine" in lower:
        reason = "node_engine_incompatible"
    elif npm_code == "ERESOLVE" or "unable to resolve dependency tree" in lower:
        reason = "dependency_resolution_conflict"
    elif spawn_match or "spawnsync" in lower or spawn_error:
        if errno in {"ENOENT", "2"} or "enoent" in lower:
            reason = "npm_spawn_executable_missing"
        elif errno in {"EACCES", "EPERM", "13", "1", "5"} or "access is denied" in lower:
            reason = "npm_spawn_permission_denied"
        elif errno in {"EBUSY", "32"} or "resource busy" in lower:
            reason = "npm_spawn_file_busy"
        elif errno == "EINVAL":
            reason = "npm_spawn_invalid_argument"
        else:
            reason = "npm_process_spawn_failed"
    elif npm_code in {"ENOENT", "EACCES", "EPERM", "EBUSY", "EINVAL"}:
        reason = {
            "ENOENT": "npm_spawn_executable_missing",
            "EACCES": "npm_spawn_permission_denied",
            "EPERM": "npm_spawn_permission_denied",
            "EBUSY": "npm_spawn_file_busy",
            "EINVAL": "npm_spawn_invalid_argument",
        }[npm_code]
    elif "npm ci" in str(getattr(launcher, "last_command_title", "")).casefold():
        reason = "dependency_install_failed"
    else:
        reason = "vite_build_failed"

    fields = [f"npm_code={npm_code or 'unknown'}", f"errno={errno or 'unknown'}",
              f"syscall={syscall or 'unknown'}"]
    if spawn_error:
        fields.append("launcher_spawn_error=" + json.dumps(spawn_error, ensure_ascii=False))
    if spawn_match:
        fields.append("spawn_path=" + spawn_match.group(1).strip()[:300])
    diagnostic = "\n".join(fields + [excerpt])
    return reason, diagnostic


def missing_frontend_packages(modules_root: Path | None = None) -> list[str]:
    """Return required installed package entrypoints that are actually absent."""
    required = [
        ("vite", Path("vite/bin/vite.js")),
        ("@vitejs/plugin-react", Path("@vitejs/plugin-react/package.json")),
        ("@tailwindcss/vite", Path("@tailwindcss/vite/package.json")),
        ("react", Path("react/package.json")),
        ("react-dom", Path("react-dom/package.json")),
        ("lucide-react", Path("lucide-react/package.json")),
        ("typescript", Path("typescript/package.json")),
        ("esbuild", Path("esbuild/bin/esbuild")),
    ]
    if os.name == "nt":
        import platform
        machine = platform.machine().casefold()
        esbuild_package = "@esbuild/win32-arm64" if "arm" in machine else "@esbuild/win32-x64"
        required.append((esbuild_package, Path(esbuild_package) / "esbuild.exe"))
    modules = Path(modules_root) if modules_root is not None else FRONTEND / "node_modules"
    return [name for name, relative in required if not (modules / relative).is_file()]


def frontend_manifest_lock_errors(package_path: Path | None = None, lock_path: Path | None = None) -> list[str]:
    """Compare npm's lock root with package.json before invoking destructive npm commands."""
    package_path = Path(package_path or FRONTEND / "package.json")
    lock_path = Path(lock_path or FRONTEND / "package-lock.json")
    try:
        package = json.loads(package_path.read_text(encoding="utf-8"))
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        return [f"Manifest/lockfile tidak dapat dibaca: {type(exc).__name__}: {exc}"]
    try:
        version = int(lock.get("lockfileVersion") or 0)
    except (TypeError, ValueError, OverflowError):
        version = 0
    if version not in {2, 3}:
        return [f"lockfileVersion tidak didukung: {version}"]
    root = lock.get("packages", {}).get("") if isinstance(lock.get("packages"), dict) else None
    if not isinstance(root, dict):
        return ["package-lock.json tidak memiliki packages[''] root entry."]
    errors: list[str] = []
    for key in ("name", "version", "dependencies", "devDependencies", "optionalDependencies",
                "peerDependencies", "peerDependenciesMeta", "bundleDependencies"):
        expected = package.get(key)
        actual = root.get(key)
        if expected is None:
            expected = None
        if actual is None:
            actual = None
        if expected != actual:
            errors.append(f"Root lock mismatch pada {key}: package.json={expected!r}; package-lock={actual!r}")
    return errors


def _write_frontend_dependency_diagnostic(launcher: Launcher, reason: str, diagnostic: str,
                                          *, stage_path: Path | None = None) -> None:
    payload = {
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
        "reason_code": reason,
        "node_version": getattr(launcher, "node_version", None),
        "npm_version": getattr(launcher, "npm_version", None),
        "command": getattr(launcher, "last_command", ""),
        "exit_code": getattr(launcher, "last_exit_code", None),
        "launcher_spawn_error": getattr(launcher, "last_spawn_error", None),
        "working_directory": str(stage_path) if stage_path else str(FRONTEND),
        "diagnostic": str(diagnostic)[:10000],
        "log_path": str(launcher.log_path),
        "active_node_modules_preserved": True,
    }
    target = user_log_root() / "frontend-dependency-diagnostic.json"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, target)
    except OSError as exc:
        launcher.log(f"[WARN] Dependency diagnostic JSON tidak dapat ditulis: {exc}")


def _frontend_dependency_key() -> str:
    """Hash the exact dependency graph, ignoring only the app's own version label."""
    package_path = FRONTEND / "package.json"
    lock_path = FRONTEND / "package-lock.json"
    package = json.loads(package_path.read_text(encoding="utf-8"))
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock.pop("name", None)
    lock.pop("version", None)
    packages = lock.get("packages")
    if isinstance(packages, dict) and isinstance(packages.get(""), dict):
        root_entry = dict(packages[""])
        root_entry.pop("name", None)
        root_entry.pop("version", None)
        packages = dict(packages)
        packages[""] = root_entry
        lock["packages"] = packages
    graph = {
        "lockfileVersion": lock.get("lockfileVersion"),
        "dependencies": package.get("dependencies", {}),
        "devDependencies": package.get("devDependencies", {}),
        "optionalDependencies": package.get("optionalDependencies", {}),
        "lock": lock,
    }
    raw = json.dumps(graph, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _path_is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink() or os.path.islink(str(path)):
        return True
    if os.name == "nt" and path.exists():
        try:
            import stat
            return bool(path.stat().st_file_attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
        except (OSError, AttributeError):
            return False
    return False


def _remove_directory_link(path: Path) -> None:
    if not path.exists() and not _path_is_reparse_or_symlink(path):
        return
    if os.name == "nt":
        command_interpreter = os.environ.get("COMSPEC") or r"C:\Windows\System32\cmd.exe"
        command_line = f'"{command_interpreter}" /d /c rmdir "{path}"'
        subprocess.run(command_line, capture_output=True, text=True, check=False, timeout=30, shell=False)
    else:
        try:
            path.unlink()
        except IsADirectoryError:
            path.rmdir()


def _create_directory_link(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir(parents=True, exist_ok=True)
    if link.exists() or _path_is_reparse_or_symlink(link):
        if _path_is_reparse_or_symlink(link):
            try:
                if link.resolve(strict=False) == target.resolve(strict=False):
                    return
            except OSError:
                pass
            _remove_directory_link(link)
        else:
            raise RuntimeError(f"Path dependency lokal sudah ada dan bukan junction: {link}")
    if os.name == "nt":
        # Do not combine /s with a nested quoted command. cmd.exe /s /c strips
        # the first/last quote pair and can turn valid paths into ERROR_INVALID_NAME.
        command = f'mklink /J "{link}" "{target}"'
        command_interpreter = os.environ.get("COMSPEC") or r"C:\Windows\System32\cmd.exe"
        # Pass a raw CreateProcess command line so Python does not wrap the /c
        # command as one extra quoted argv token (cmd.exe has its own quote rules).
        command_line = f'"{command_interpreter}" /d /c {command}'
        result = subprocess.run(command_line, capture_output=True, text=True,
                                check=False, timeout=30, shell=False)
        if result.returncode != 0 or not link.exists():
            detail = (result.stderr or result.stdout or "mklink tidak membuat junction").strip()[:700]
            raise RuntimeError(f"Gagal membuat junction dependency (exit={result.returncode}): {detail}; link={link}; target={target}")
        try:
            if link.resolve(strict=True) != target.resolve(strict=True):
                raise RuntimeError(f"Junction dependency mengarah ke target yang salah: {link} -> {link.resolve(strict=False)}")
        except OSError as exc:
            raise RuntimeError(f"Junction dependency tidak dapat diverifikasi: {exc}") from exc
    else:
        os.symlink(target, link, target_is_directory=True)


def _prune_node_modules_backups(current_modules: Path, keep: Path | None = None) -> None:
    """Retain at most the newest known-good prior tree; avoid unbounded disk growth."""
    try:
        backups = sorted(
            current_modules.parent.glob("node_modules.previous-*"),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    keep_path = keep if keep is not None and keep.exists() else (backups[0] if backups else None)
    for candidate in backups:
        if keep_path is not None and candidate == keep_path:
            continue
        try:
            if _path_is_reparse_or_symlink(candidate):
                _remove_directory_link(candidate)
            elif candidate.is_dir():
                shutil.rmtree(candidate, ignore_errors=True)
            else:
                candidate.unlink(missing_ok=True)
        except OSError:
            # A locked old backup is harmless; keep the active dependency tree.
            continue


def _attach_cached_node_modules(current_modules: Path, store_modules: Path) -> str:
    """Attach the verified persistent cache; copy locally if Windows junctions fail.

    The old active tree is first moved to a recoverable sibling. If both junction
    and copy fallback fail, restore that tree so a repair never strands node_modules.
    """
    current_modules.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if current_modules.exists() or _path_is_reparse_or_symlink(current_modules):
        if _path_is_reparse_or_symlink(current_modules):
            _remove_directory_link(current_modules)
        else:
            backup = current_modules.with_name(f"node_modules.previous-{time.time_ns()}-{os.getpid()}")
            os.replace(current_modules, backup)
    try:
        try:
            _create_directory_link(current_modules, store_modules)
            _prune_node_modules_backups(current_modules, backup)
            return "junction"
        except Exception as junction_error:
            # A local copy is slower but reliable on locked-down Windows devices
            # where cmd/mklink or NTFS junction creation is blocked by policy.
            try:
                shutil.copytree(store_modules, current_modules)
                if missing_frontend_packages(current_modules):
                    raise RuntimeError("salinan lokal tidak memiliki seluruh entrypoint dependency wajib")
                _prune_node_modules_backups(current_modules, backup)
                return "copy_fallback"
            except Exception as copy_error:
                if current_modules.exists() and not _path_is_reparse_or_symlink(current_modules):
                    shutil.rmtree(current_modules, ignore_errors=True)
                if backup is not None and backup.exists() and not current_modules.exists():
                    os.replace(backup, current_modules)
                raise RuntimeError(
                    f"Junction gagal ({type(junction_error).__name__}: {junction_error}); "
                    f"copy fallback gagal ({type(copy_error).__name__}: {copy_error})"
                ) from copy_error
    except Exception:
        if backup is not None and backup.exists() and not current_modules.exists():
            try:
                os.replace(backup, current_modules)
            except OSError:
                pass
        raise


def _node_modules_healthy(path: Path, node: str, npm: str, env: dict[str, str], *, run_npm_ls: bool = False) -> tuple[bool, str]:
    missing = missing_frontend_packages(path)
    if missing:
        return False, "package tidak ditemukan: " + ", ".join(missing)
    if run_npm_ls:
        try:
            cwd = path.parent if (path.parent / "package.json").is_file() else FRONTEND
            result = subprocess.run(_npm_command(npm, node, ["ls", "--depth=0"]), cwd=str(cwd), env=env,
                                    capture_output=True, text=True, timeout=30, check=False)
            if result.returncode != 0:
                return False, (result.stderr or result.stdout or "npm ls gagal")[-1000:]
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"npm ls gagal: {type(exc).__name__}: {exc}"
    return True, "semua entry package wajib tersedia"


def _install_frontend_dependencies_staged(launcher: Launcher, node: str, npm: str,
                                          env: dict[str, str] | None = None) -> tuple[bool, str, Path | None]:
    """Install frontend dependencies once per lock graph in persistent DVP runtime.

    The extracted release keeps source/build files; the reusable node_modules tree
    lives under .dvp/runtime and is linked into each release with a Windows junction.
    """
    env = env or getattr(launcher, "env", os.environ.copy())
    stage: Path | None = None
    try:
        key = _frontend_dependency_key()
    except (OSError, ValueError, TypeError) as exc:
        return False, f"Dependency manifest frontend tidak valid: {type(exc).__name__}: {exc}", stage
    layout = resolve_storage_layout(env, app_root=ROOT)
    store_root = layout.runtime / "frontend-deps" / key
    store_modules = store_root / "node_modules"
    store_marker = store_root / "dependency-cache.json"
    current_modules = FRONTEND / "node_modules"
    marker_payload = {
        "schema": 1, "dependency_key": key,
        "package_lock_sha256": hashlib.sha256((FRONTEND / "package-lock.json").read_bytes()).hexdigest(),
        "package_json_sha256": hashlib.sha256((FRONTEND / "package.json").read_bytes()).hexdigest(),
    }

    # Fast path: a previously verified dependency tree is reused without npm ci.
    try:
        cached_marker = json.loads(store_marker.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        cached_marker = {}
    if cached_marker.get("dependency_key") == key and store_modules.is_dir():
        healthy, reason = _node_modules_healthy(store_modules, node, npm, env, run_npm_ls=False)
        if healthy:
            try:
                attach_mode = _attach_cached_node_modules(current_modules, store_modules)
                return True, f"reused persistent dependency cache {key[:12]} ({attach_mode})", stage
            except Exception as exc:
                return False, f"Cache dependency valid tetapi attach gagal: {type(exc).__name__}: {exc}", stage
        launcher.log(f"[FRONTEND][CACHE][WARN] Cache dependency tidak sehat; akan diperbaiki: {reason}")

    # Adopt an already healthy release-local node_modules tree before downloading.
    if current_modules.is_dir() and not _path_is_reparse_or_symlink(current_modules) and not store_modules.exists():
        healthy, reason = _node_modules_healthy(current_modules, node, npm, env, run_npm_ls=True)
        if healthy:
            try:
                store_root.mkdir(parents=True, exist_ok=True)
                os.replace(current_modules, store_modules)
                shutil.copy2(FRONTEND / "package.json", store_root / "package.json")
                shutil.copy2(FRONTEND / "package-lock.json", store_root / "package-lock.json")
                tmp = store_marker.with_suffix(".tmp")
                tmp.write_text(json.dumps(marker_payload, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, store_marker)
                attach_mode = _attach_cached_node_modules(current_modules, store_modules)
                return True, f"adopted existing healthy node_modules into persistent cache {key[:12]} ({attach_mode})", stage
            except Exception as exc:
                # Adoption may already have moved the old local tree into the
                # persistent cache. Restore a local copy before reporting failure.
                if store_modules.is_dir() and not current_modules.exists():
                    try:
                        shutil.copytree(store_modules, current_modules)
                    except OSError as restore_error:
                        launcher.log(f"[FRONTEND][CACHE][ERROR] Restore node_modules lokal gagal: {restore_error}")
                launcher.log(f"[FRONTEND][CACHE][WARN] Adopt existing node_modules failed: {type(exc).__name__}: {exc}")
        else:
            launcher.log(f"[FRONTEND][CACHE] Release-local node_modules perlu repair: {reason}")

    # A target tree exists but its marker is stale: verify it before replacing.
    if store_modules.is_dir():
        healthy, reason = _node_modules_healthy(store_modules, node, npm, env, run_npm_ls=True)
        if healthy:
            shutil.copy2(FRONTEND / "package.json", store_root / "package.json")
            shutil.copy2(FRONTEND / "package-lock.json", store_root / "package-lock.json")
            tmp = store_marker.with_suffix(".tmp")
            tmp.write_text(json.dumps(marker_payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, store_marker)
            try:
                attach_mode = _attach_cached_node_modules(current_modules, store_modules)
                return True, f"reused verified dependency cache {key[:12]} after marker repair ({attach_mode})", stage
            except Exception as exc:
                return False, f"Cache valid tetapi attach gagal: {type(exc).__name__}: {exc}", stage
        launcher.log(f"[FRONTEND][CACHE][WARN] Persistent dependency cache tidak sehat: {reason}")

    stage = layout.runtime / "frontend-deps-staging" / f"{key[:16]}-{os.getpid()}"
    if stage.exists():
        shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True, exist_ok=True)
    shutil.copy2(FRONTEND / "package.json", stage / "package.json")
    shutil.copy2(FRONTEND / "package-lock.json", stage / "package-lock.json")
    cache_dir = layout.runtime / "npm-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    install_env = env.copy()
    install_env["npm_config_cache"] = str(cache_dir)
    install_env["npm_config_audit"] = "false"
    install_env["npm_config_fund"] = "false"
    command = [npm, "ci", "--progress", "--no-audit", "--no-fund", "--prefer-offline",
               "--fetch-retries=3", "--fetch-timeout=120000",
               "--fetch-retry-mintimeout=5000", "--fetch-retry-maxtimeout=60000",
               "--fetch-retry-factor=2"]
    try:
        ok = launcher.run("Memasang dependency frontend ke cache portable (hanya sekali per lock graph)",
                          _npm_command(npm, node, command[1:]), cwd=stage, env=install_env,
                          timeout=900, fatal=False)
        if not ok:
            return False, (launcher.last_command_output or "npm ci gagal; lihat log frontend."), stage
        healthy, reason = _node_modules_healthy(stage / "node_modules", node, npm, install_env, run_npm_ls=True)
        if not healthy:
            return False, f"npm ci selesai tetapi validasi dependency gagal: {reason}", stage
        store_root.mkdir(parents=True, exist_ok=True)
        if store_modules.exists():
            shutil.rmtree(store_modules, ignore_errors=True)
        os.replace(stage / "node_modules", store_modules)
        shutil.copy2(FRONTEND / "package.json", store_root / "package.json")
        shutil.copy2(FRONTEND / "package-lock.json", store_root / "package-lock.json")
        tmp = store_marker.with_suffix(".tmp")
        tmp.write_text(json.dumps(marker_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, store_marker)
        attach_mode = _attach_cached_node_modules(current_modules, store_modules)
        return True, f"installed and cached dependency graph {key[:12]} ({attach_mode})", stage
    except Exception as exc:
        return False, f"Frontend dependency provisioning gagal: {type(exc).__name__}: {exc}", stage
    finally:
        shutil.rmtree(stage, ignore_errors=True)

def repair_frontend(launcher: Launcher, *, max_attempts: int = 1) -> bool:
    """Use a single bounded attempt: stage npm ci, promote only after validation, then build once. The separate network-only wrapper retries with backoff."""
    max_attempts = 1
    if frontend_fresh():
        launcher.frontend_repair_started = True
        write_frontend_repair_state(launcher.env, "ready", "Dashboard sudah valid.", attempt=0, max_attempts=1)
        launcher.log("[OK] Bundel frontend tersedia dan cocok dengan source saat ini.")
        return True

    node, npm = ensure_node_tools(launcher)
    if not node or not npm:
        message = "Node.js/npm tidak ditemukan. Pasang Node.js LTS, lalu jalankan ulang start.bat."
        write_frontend_repair_state(launcher.env, "node_unavailable", message, attempt=1, max_attempts=1,
                                    diagnostic=message, log_path=str(launcher.log_path), reason_code="node_unavailable")
        launcher.log("[GAGAL] " + message)
        return False

    try:
        node_result = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=15, check=False)
        node_version = (node_result.stdout or "").strip() or "tidak diketahui"
        if node_result.returncode != 0:
            raise RuntimeError((node_result.stderr or "Node gagal dijalankan").strip())
        npm_result = subprocess.run(_npm_command(npm, node, ["--version"]), cwd=FRONTEND,
                                    capture_output=True, text=True, timeout=15, check=False, env=launcher.env)
        npm_version = (npm_result.stdout or "").strip() or "tidak diketahui"
        if npm_result.returncode != 0:
            raise RuntimeError((npm_result.stderr or "npm gagal dijalankan").strip())
        launcher.node_version = node_version
        launcher.npm_version = npm_version
    except Exception as exc:
        message = f"Node.js/npm tidak dapat dijalankan: {type(exc).__name__}: {exc}"
        write_frontend_repair_state(launcher.env, "node_unavailable", message, attempt=1, max_attempts=1,
                                    diagnostic=message, log_path=str(launcher.log_path), reason_code="node_unavailable")
        launcher.log("[GAGAL] " + message)
        return False

    launcher.log(f"[INFO] Node.js {node_version} · npm {npm_version}; memeriksa dependency frontend.")
    missing_packages = missing_frontend_packages()
    try:
        npm_ls = subprocess.run(_npm_command(npm, node, ["ls", "--depth=0"]), cwd=FRONTEND,
                                capture_output=True, text=True, timeout=120, check=False, env=launcher.env)
    except (OSError, subprocess.SubprocessError) as exc:
        npm_ls = subprocess.CompletedProcess([], 1, "", f"{type(exc).__name__}: {exc}")
    dependency_install_needed = npm_ls.returncode != 0 or bool(missing_packages)
    if dependency_install_needed:
        _append_command_output(launcher, "npm ls", (npm_ls.stdout or "") + "\n" + (npm_ls.stderr or ""))
        if missing_packages:
            launcher.log("[WARN] Entry package frontend hilang/tidak lengkap: " + ", ".join(missing_packages))
        write_frontend_repair_state(launcher.env, "installing_dependencies",
                                    "Memasang atau menggunakan ulang dependency graph frontend yang terverifikasi.",
                                    attempt=1, max_attempts=1)
        installed, diagnostic, stage = _install_frontend_dependencies_staged(launcher, node, npm, launcher.env)
        if not installed:
            reason, parsed_diagnostic = _frontend_failure_details(launcher,
                "Instalasi dependency cache gagal; node_modules aktif dan bundle lama tetap dipertahankan.")
            if "Root lock mismatch" in diagnostic or "lockfileVersion" in diagnostic or "packages['']" in diagnostic:
                reason = "dependency_lock_mismatch"
            elif "Ruang disk bebas" in diagnostic:
                reason = "insufficient_disk_space"
            elif "staging" in diagnostic.casefold():
                reason = "dependency_staging_prepare_failed"
            if diagnostic and "npm_code=" not in diagnostic:
                parsed_diagnostic = diagnostic + "\n" + parsed_diagnostic
            _write_frontend_dependency_diagnostic(launcher, reason, parsed_diagnostic)
            if reason == "npm_registry_unreachable":
                message = ("Registry npm belum dapat dijangkau. Instalasi hanya berlangsung pada staging; ")
                message += "node_modules aktif, bundle lama, dan cache npm persisten tetap dipertahankan. Retry akan dilakukan dengan backoff."
            elif reason == "npm_registry_tls_error":
                message = ("Koneksi registry npm gagal pada validasi TLS/sertifikat/proxy. Periksa jam Windows, ")
                message += "sertifikat jaringan, dan inspeksi HTTPS; jangan menonaktifkan validasi TLS."
            elif reason == "dependency_lock_mismatch":
                message = "Manifest package.json dan package-lock.json benar-benar tidak sinkron. node_modules aktif tidak diubah."
            elif reason.startswith("npm_spawn_") or reason == "npm_process_spawn_failed":
                message = ("npm gagal menjalankan proses anak (spawnSync). Ini bukan otomatis lockfile mismatch. ")
                message += "Periksa errno, syscall, path, executable, izin, antivirus, dan npm debug log. node_modules aktif dipertahankan."
            else:
                message = "Instalasi dependency pada staging gagal. node_modules aktif, bundle lama, dan cache npm dipertahankan. Periksa frontend-dependency-diagnostic.json."
            write_frontend_repair_state(launcher.env, "dependency_install_failed", message,
                attempt=1, max_attempts=1, diagnostic=parsed_diagnostic, log_path=str(launcher.log_path),
                command=getattr(launcher, "last_command", "npm ci (staging)"),
                exit_code=getattr(launcher, "last_exit_code", None), reason_code=reason)
            launcher.log("[GAGAL] " + message + " reason=" + reason)
            return False
    else:
        launcher.log("[OK] Dependency frontend lengkap menurut npm ls dan entrypoint paket.")

    write_frontend_repair_state(launcher.env, "building",
        "Dependency siap. Menjalankan production build React/Vite satu kali.",
        attempt=1, max_attempts=1, log_path=str(launcher.log_path), command="npm run build")
    built = launcher.run("Membangun frontend React/Vite",
        _npm_command(npm, node, ["run", "build"]), cwd=FRONTEND,
        timeout=600, env=launcher.env, fatal=False)
    if not built:
        reason, diagnostic = _frontend_failure_details(launcher,
            "Vite build gagal. Periksa error kompilasi di log sebelum mengubah dependency.")
        if reason == "frontend_asset_audit_failed":
            message = ("Vite selesai, tetapi audit aset hasil build gagal. Bundel lama dipertahankan. ")
            message += "Periksa referensi aset pertama yang gagal; instal ulang npm tidak diperlukan."
        elif reason.startswith("frontend_") and reason.endswith("_audit_failed"):
            message = ("Audit pra-build frontend gagal sebelum Vite dijalankan. Dependency tidak dipasang ulang; cache dan bundle lama dipertahankan. ")
            message += "Perbaiki pemeriksaan source pertama yang gagal."
        else:
            message = "Build React/Vite gagal. Dependency tidak akan dipasang ulang otomatis; periksa error pertama di diagnostik/log."
        write_frontend_repair_state(launcher.env, "build_failed", message, attempt=1, max_attempts=1,
            diagnostic=diagnostic, log_path=str(launcher.log_path),
            command=getattr(launcher, "last_command", "npm run build"),
            exit_code=getattr(launcher, "last_exit_code", None), reason_code=reason)
        launcher.log("[GAGAL] " + message + " reason=" + reason)
        return False

    validation_errors = frontend_bundle_validation_errors(FRONTEND, FRONTEND / "dist", expected_app_version())
    if validation_errors:
        message = "Build mengembalikan exit code 0, tetapi bundle tidak lolos validasi halaman/aset/fingerprint."
        diagnostic = "; ".join(validation_errors[:12])
        write_frontend_repair_state(launcher.env, "build_output_invalid", message,
            attempt=1, max_attempts=1, diagnostic=diagnostic, log_path=str(launcher.log_path),
            command="npm run build", exit_code=0, reason_code="build_output_invalid")
        launcher.log("[GAGAL] " + message + " Diagnostik: " + diagnostic)
        return False

    write_frontend_repair_state(launcher.env, "ready", "Dashboard penuh berhasil dibangun dan siap digunakan.",
        attempt=1, max_attempts=1, log_path=str(launcher.log_path),
        command="npm run build", exit_code=0, reason_code="ready")
    launcher.log("[OK] Frontend valid: dashboard, downloader, analysis, trimmer, dan compiler siap.")
    return True

def port_is_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex((host, port)) != 0


def existing_dvp_port() -> int | None:
    expected = expected_app_version()
    identity = expected_installation_id()
    fingerprint = expected_frontend_source_fingerprint()
    for port in PORT_RANGE:
        if port_is_free("127.0.0.1", port):
            continue
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1.5) as response:
                if response.status != 200:
                    continue
                data = json.loads(response.read(20000).decode("utf-8", errors="replace"))
                problem = health_contract_error(data, expected, identity, fingerprint)
                if problem is None and data.get("recovery_revision") == RECOVERY_REVISION:
                    return port
                if problem is None:
                    problem = "Backend berasal dari launcher sebelum Startup Recovery."
                if isinstance(data, dict) and data.get("app") == "Drone Video Platform":
                    print(f"[INFO] Instance DVP pada port {port} tidak digunakan ulang: {problem}", flush=True)
        except (OSError, ValueError, urllib.error.URLError):
            continue
    return None


def conflicting_dvp_port(env: dict[str, str]) -> int | None:
    wanted = os.path.normcase(os.path.abspath(env["ADT_DATA_DIR"]))
    for port in PORT_RANGE:
        if port_is_free("127.0.0.1", port):
            continue
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as response:
                data = json.loads(response.read(20000))
            if isinstance(data, dict) and data.get("app") == "Drone Video Platform":
                actual = data.get("data_dir")
                if not actual or os.path.normcase(os.path.abspath(actual)) == wanted:
                    return port
        except (OSError, ValueError, TypeError):
            continue
    return None

def choose_port(launcher: Launcher) -> int | None:
    existing = existing_dvp_port()
    if existing is not None:
        launcher.log(f"[INFO] Drone Video Platform sudah hidup di port {existing}; membuka instance tersebut.")
        return existing
    for port in PORT_RANGE:
        if port_is_free("127.0.0.1", port):
            return port
    launcher.log("[GAGAL] Port 8000–8010 seluruhnya sedang dipakai. Tutup aplikasi yang memakai port tersebut.")
    return None


def wait_for_health(port: int, timeout: int | None = None, process: subprocess.Popen | None = None,
                    report: Callable[[str], None] | None = None) -> bool:
    """Wait for a valid DVP health contract, not merely an HTTP 200 response.

    Network-not-ready responses are retried until timeout. A definitive HTTP 200
    from the wrong app/version is rejected immediately with the expected/actual
    values, avoiding a misleading 180-second timeout on a healthy but mismatched API.
    """
    if timeout is None:
        try:
            timeout = min(600, max(60, int(os.environ.get("DVP_STARTUP_HEALTH_TIMEOUT", "180"))))
        except (TypeError, ValueError):
            timeout = 180
    timeout = max(1, int(timeout))
    started = time.monotonic()
    deadline = started + timeout
    last_report = started
    last_detail = "belum menerima respons dari API"
    url = f"http://127.0.0.1:{port}/api/health"
    expected = expected_app_version()
    identity = expected_installation_id()
    fingerprint = expected_frontend_source_fingerprint()

    def emit(message: str) -> None:
        if report is not None:
            report(message)
        else:
            print(message, flush=True)

    while time.monotonic() < deadline:
        if process is not None and stop_requested():
            return False
        if process is not None and process.poll() is not None:
            emit(f"[GAGAL] Backend berhenti sebelum health check berhasil (exit code {process.returncode}).")
            return False
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status != 200:
                    last_detail = f"HTTP {response.status}"
                else:
                    try:
                        payload = json.loads(response.read(20000).decode("utf-8", errors="replace"))
                    except (ValueError, UnicodeError) as exc:
                        emit(f"[GAGAL] Health endpoint mengembalikan HTTP 200 tetapi JSON tidak valid: {type(exc).__name__}: {exc}")
                        return False
                    problem = health_contract_error(payload, expected, identity, fingerprint)
                    if problem:
                        emit(f"[GAGAL] Health endpoint mengembalikan HTTP 200 tetapi kontraknya tidak cocok: {problem}")
                        return False
                    return True
        except (OSError, urllib.error.URLError) as exc:
            last_detail = f"{type(exc).__name__}: {str(exc)[:180]}"

        now = time.monotonic()
        if now - last_report >= 15:
            elapsed = int(now - started)
            emit(f"[INFO] Menunggu API siap ({elapsed}s/{timeout}s): {last_detail}")
            last_report = now
        time.sleep(0.5)

    emit(f"[GAGAL] Batas waktu health check {timeout}s tercapai. Respons terakhir: {last_detail}")
    return False


def set_state(launcher: Launcher, state: str, **details) -> None:
    target = user_log_root() / "startup-state.json"
    payload = {"state": state, "root": str(ROOT), "supervisor_pid": os.getpid(),
               "log": str(launcher.log_path), "installation_id": expected_installation_id(),
               "app_version": str(launcher.env.get("DVP_APP_VERSION") or expected_app_version()),
               "frontend_source_fingerprint": str(launcher.env.get("DVP_FRONTEND_SOURCE_FINGERPRINT") or expected_frontend_source_fingerprint()),
               "recovery_revision": RECOVERY_REVISION,
               "updated_at": datetime.now().isoformat(), **details}
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, target)
    except OSError as exc:
        launcher.log(f"[WARN] Startup state unavailable: {exc}")


@contextmanager
def installation_lock(path: Path):
    """Cross-release installer lock for a shared runtime or frontend tree."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        acquired = False
        try:
            if os.name == "nt":
                import msvcrt
                while not stop_requested():
                    try:
                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                        acquired = True
                        break
                    except OSError:
                        time.sleep(0.5)
            else:
                import fcntl
                while not stop_requested():
                    try:
                        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired = True
                        break
                    except OSError:
                        time.sleep(0.5)
            yield acquired
        finally:
            if acquired:
                stream.seek(0)
                if os.name == "nt":
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


@contextmanager
def supervisor_lock():
    """OS-released user-wide lock; shared data/venv cannot have two launchers."""
    path = user_log_root() / "supervisor.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        acquired = False
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError:
            pass
        try:
            yield acquired
        finally:
            if acquired:
                stream.seek(0)
                if os.name == "nt":
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def stop_requested() -> bool:
    return (user_log_root() / "stop.request").exists()


def retry_delay(failures: int) -> int:
    return min(300, 5 * 2 ** min(max(0, failures), 6))


def wait_retry(seconds: int) -> None:
    deadline = time.monotonic() + seconds
    while not stop_requested() and time.monotonic() < deadline:
        time.sleep(min(1, max(0, deadline - time.monotonic())))


def runtime_repair_backoff_delay(state_path: Path, *, now: float | None = None) -> int:
    """Return the remaining persistent delay before retrying a failed Python repair."""
    try:
        state = json.loads(Path(state_path).read_text(encoding="utf-8"))
        retry_at = float(state.get("retry_at_epoch") or 0)
        return max(0, min(900, int(retry_at - (time.time() if now is None else now) + 0.999)))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


def record_runtime_repair_failure(state_path: Path, reason: str, *, now: float | None = None) -> dict:
    """Persist an exponential 1–15 minute backoff without discarding partial wheels/cache."""
    path = Path(state_path)
    try:
        current = json.loads(path.read_text(encoding="utf-8"))
        attempts = max(0, int(current.get("attempts") or 0))
    except (OSError, ValueError, TypeError, AttributeError):
        attempts = 0
    attempts += 1
    delay = min(900, 60 * (2 ** min(attempts - 1, 4)))
    current_time = time.time() if now is None else float(now)
    payload = {
        "attempts": attempts,
        "last_failure_at_epoch": current_time,
        "retry_at_epoch": current_time + delay,
        "retry_delay_seconds": delay,
        "reason": str(reason or "runtime_unhealthy")[:500],
        "policy": "persistent_exponential_backoff_60s_to_900s",
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        pass
    return payload


def clear_runtime_repair_backoff(state_path: Path) -> None:
    try:
        Path(state_path).unlink(missing_ok=True)
    except OSError:
        pass


def run_server(launcher: Launcher, python: Path, port: int, env: dict[str, str]) -> int:
    # Main recovery loop also covers preflight; one backend attempt per cycle.
    return _run_server_once(launcher, python, port, env)



def _frontend_network_online(env: dict[str, str]) -> bool | None:
    """Read the backend connectivity watchdog snapshot; None means unknown/stale."""
    data_root = env.get("DVP_DATA_DIR") or env.get("ADT_DATA_DIR")
    if not data_root:
        return None
    path = Path(data_root) / "health" / "network-status.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        checked_at = float(payload.get("checked_at") or 0)
        if not checked_at or abs(time.time() - checked_at) > 180:
            return None
        registry_online = payload.get("npm_registry_online")
        if isinstance(registry_online, bool):
            return registry_online
        online = payload.get("online")
        return online if isinstance(online, bool) else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _wait_for_frontend_network_retry(launcher: Launcher, delay_seconds: int) -> bool:
    """Back off, then wait through a known outage instead of retrying npm offline."""
    deadline = time.monotonic() + max(0, int(delay_seconds))
    last_offline_log = 0.0
    while not stop_requested():
        online = _frontend_network_online(launcher.env)
        if online is False:
            now = time.monotonic()
            if now - last_offline_log >= 300:
                launcher.log("[FRONTEND][NETWORK] Koneksi eksternal masih offline; retry npm ditahan. Cache persisten dan backend tetap aktif.")
                last_offline_log = now
            time.sleep(15)
            continue
        if time.monotonic() >= deadline:
            return True
        time.sleep(min(15, max(1, deadline - time.monotonic())))
    return False


def start_frontend_repair_in_background(launcher: Launcher) -> None:
    """Repair the React/Vite bundle without making the API listener wait for npm.

    FastAPI serves frontend/offline/index.html while the production bundle is
    absent. That recovery page polls /api/system/frontend-status and reloads as
    soon as a matching build is published, so a failed npm/Vite step no longer
    leaves the operator with a closed/blank browser and no diagnostics.
    """
    if getattr(launcher, "frontend_repair_started", False):
        return
    if str(launcher.env.get("DVP_AUTO_FRONTEND_REPAIR", "1")).strip().lower() in {"0", "false", "no", "off"}:
        launcher.frontend_repair_started = True
        write_frontend_repair_state(launcher.env, "deferred_until_user_logon",
            "Repair frontend ditunda ke sesi pengguna agar bootstrap backend unattended tidak menjalankan npm/build.",
            attempt=0, max_attempts=0, reason_code="frontend_repair_deferred")
        launcher.log("[FRONTEND] Repair npm/Vite ditunda; backend unattended tidak menjalankan install/build.")
        return
    launcher.frontend_repair_started = True
    if frontend_fresh():
        write_frontend_repair_state(launcher.env, "ready", "Dashboard sudah valid.", attempt=0, max_attempts=1)
        launcher.log("[OK] Bundel frontend sesuai source; tidak perlu npm install/build.")
        return

    write_frontend_repair_state(
        launcher.env, "checking", "Backend akan dijalankan lebih dahulu; dependency dan bundle frontend diperbaiki di latar belakang.",
        attempt=0, max_attempts=1,
    )

    def repair() -> None:
        attempt = 0
        try:
            launcher.log("[FRONTEND] Memulai repair React/Vite di background; API tidak menunggu proses npm.")
            while not stop_requested():
                attempt += 1
                with installation_lock(FRONTEND / ".dvp-frontend-repair.lock") as acquired:
                    if not acquired:
                        launcher.log("[FRONTEND][WARN] Repair lock tidak didapat; percobaan frontend ini dilewati.")
                        return
                    ok = repair_frontend(launcher, max_attempts=1)
                if ok:
                    launcher.log("[FRONTEND][OK] Build siap. Recovery page akan mendeteksi status ready dan memuat ulang dashboard.")
                    return

                state_path = Path(launcher.env.get("DVP_FRONTEND_REPAIR_STATE") or "")
                try:
                    repair_state = json.loads(state_path.read_text(encoding="utf-8"))
                except (OSError, ValueError, TypeError):
                    repair_state = {}
                reason = str(repair_state.get("reason_code") or "")
                if reason != "npm_registry_unreachable":
                    launcher.log("[FRONTEND][WARN] Build belum siap dan bukan gangguan registry sementara. Backend/API tetap berjalan; periksa diagnostik sebelum mengubah source atau dependency.")
                    return

                delay = min(900, 60 * (2 ** min(max(0, attempt - 1), 4)))
                message = ("Registry npm sedang tidak stabil. Backend tetap aktif; cache persisten dipertahankan. "
                           "Retry otomatis menunggu jaringan pulih dengan exponential backoff.")
                write_frontend_repair_state(
                    launcher.env, "retry_wait", message, attempt=attempt, max_attempts=0,
                    diagnostic=str(repair_state.get("diagnostic") or "npm registry unreachable"),
                    log_path=str(launcher.log_path), command="npm ci --prefer-offline",
                    exit_code=repair_state.get("exit_code"), reason_code=reason,
                )
                launcher.log(f"[FRONTEND][NETWORK] Retry otomatis ke-{attempt} ditunda; backoff {delay}s, menunggu koneksi tersedia.")
                if not _wait_for_frontend_network_retry(launcher, delay):
                    return
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            launcher.log("[FRONTEND][ERROR] " + detail + "\n" + traceback.format_exc())
            write_frontend_repair_state(
                launcher.env, "build_failed", "Repair frontend berhenti karena exception; backend tetap berjalan.",
                attempt=max(1, attempt), max_attempts=0, diagnostic=detail, log_path=str(launcher.log_path),
                reason_code="frontend_repair_exception",
            )

    thread = threading.Thread(target=repair, name="dvp-frontend-repair", daemon=True)
    launcher.frontend_repair_thread = thread
    thread.start()
    launcher.log("[FRONTEND] Repair background dimulai; root FastAPI sementara menyajikan recovery UI jika bundle belum siap.")


def start_ai_provisioning_worker(launcher: Launcher) -> None:
    """Launch UAIP installs before API/frontend readiness, without blocking START."""
    if getattr(launcher, "ai_provisioning_worker_started", False):
        return
    config_path = ROOT / "config" / "uaip" / "provisioning.json"
    try:
        settings = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        launcher.log("[AI][WARN] Konfigurasi provisioning tidak terbaca; worker standalone tidak dimulai.")
        return
    if not bool(settings.get("automatic_provisioning")) or str(settings.get("execution_mode") or "").casefold() != "standalone_worker":
        launcher.log("[AI] Automatic provisioning standalone tidak aktif; gunakan menu AI Manager untuk memilih profil.")
        return
    worker = ROOT / "scripts" / "ops" / "ai_provision_worker.py"
    if not worker.is_file():
        launcher.log("[AI][WARN] Standalone provisioning worker tidak ditemukan; instalasi manual AI Manager tetap tersedia.")
        return
    control_python = str(Path(launcher.env.get("DVP_CONTROL_PYTHON") or sys.executable).resolve())
    worker_env = launcher.env.copy()
    worker_env["DVP_CONTROL_PYTHON"] = control_python
    worker_env["DVP_AI_PROVISIONING_AUTOSTART"] = "1"
    log_path = user_log_root() / "uaip-standalone-provisioning-launch.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if os.name == "nt":
        flags |= getattr(subprocess, "DETACHED_PROCESS", 0)
        flags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
    try:
        with log_path.open("a", encoding="utf-8", errors="replace") as output:
            output.write(f"\\n[STARTUP] {datetime.now().astimezone().isoformat(timespec='seconds')} start independent AI provisioning worker\\n")
            output.flush()
            proc = subprocess.Popen([control_python, str(worker)], cwd=str(ROOT), env=worker_env,
                                    stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                    creationflags=flags)
        launcher.ai_provisioning_worker_started = True
        launcher.ai_provisioning_worker_pid = proc.pid
        launcher.log(f"[AI][BACKGROUND] Standalone provisioning worker dimulai PID={proc.pid}; tidak menunggu API/frontend; log={log_path}")
    except (OSError, subprocess.SubprocessError) as exc:
        launcher.log(f"[AI][WARN] Worker provisioning tidak dapat dimulai: {type(exc).__name__}: {exc}")

def start_optional_setup(launcher: Launcher) -> None:
    """One optional installer thread, reused across backend restart attempts."""
    if str(launcher.env.get("DVP_AUTO_OPTIONAL_SETUP", os.environ.get("DVP_AUTO_OPTIONAL_SETUP", "1"))) == "0":
        launcher.log("[OPTIONAL] YouTube bridge npm install ditunda pada unattended backend; yt-dlp tetap menjadi engine utama.")
        return
    if getattr(launcher, "optional_started", False):
        return
    launcher.optional_started = True
    def work():
        try:
            # Avoid competing WinGet/npm processes: frontend repair may bootstrap
            # Node.js while the optional YouTube bridge uses the same toolchain.
            frontend_thread = getattr(launcher, "frontend_repair_thread", None)
            if frontend_thread is not None and frontend_thread.is_alive():
                frontend_thread.join()
            if not stop_requested():
                ensure_youtube_bridge(launcher)
        except Exception:
            launcher.log("[WARN] Optional setup failed: " + traceback.format_exc())
    threading.Thread(target=work, name="dvp-optional-setup", daemon=True).start()

def maintenance_watchdog_policy(env):
    try:
        raw=json.loads((Path(env['ADT_DATA_DIR'])/'maintenance'/'policy.json').read_text(encoding='utf8'))
        def bounded(k,default,lo,hi):
            v=raw.get(k,default);return v if type(v) is int and lo<=v<=hi else default
        return bounded('watchdog_seconds',30,15,300),bounded('watchdog_misses',3,2,10),bounded('watchdog_alert_after',3,2,10)
    except (OSError,ValueError,TypeError,KeyError,AttributeError):return 30,3,3


def notify_watchdog(python, env, event, failures=0):
    # Isolated helper; cannot block supervisor indefinitely or log a token.
    try:subprocess.run([str(python or sys.executable),str(ROOT/'scripts/ops/watchdog_telegram.py'),event,'--failures',str(failures)],env=env,timeout=18,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=False)
    except (OSError,subprocess.SubprocessError):pass


def _run_server_once(launcher: Launcher, python: Path, port: int, env: dict[str, str]) -> int:
    # Import app.main once via Uvicorn; /api/health and /api/live share the same
    # release/admission identity contract so the launcher does not reject a healthy backend.
    command = [str(python), str(ROOT / "scripts" / "ops" / "run_backend.py"), "--port", str(port)]
    url = f"http://127.0.0.1:{port}/"
    set_state(launcher, "starting_backend", port=port, url=url)
    launcher.log(f"[INFO] Menjalankan backend di {url}")
    launcher.last_backend_exit_origin = None
    launcher.last_backend_started_epoch = time.time()
    with launcher.log_path.open("a", encoding="utf-8", errors="replace") as output:
        proc = subprocess.Popen(command, cwd=BACKEND, env=env, stdout=output,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        try:
            if not wait_for_health(port, process=proc, report=launcher.log):
                launcher.tail_log(80)
                return 130 if stop_requested() else 1
            launcher.log(f"[OK] Backend sehat: {url}")
            if not getattr(launcher, "browser_opened", False) and env.get("DVP_NO_BROWSER") != "1":
                try:
                    launcher.browser_opened = bool(webbrowser.open(url, new=2))
                except Exception as exc:
                    launcher.log(f"[WARN] Browser tidak dapat dibuka: {exc}")
            set_state(launcher, "ready", port=port, url=url, backend_pid=proc.pid, python_executable=str(python), browser_owner="windows_launcher" if env.get("DVP_NO_BROWSER") == "1" else "python_supervisor", browser_opened=None if env.get("DVP_NO_BROWSER") == "1" else bool(getattr(launcher, "browser_opened", False)))
            start_optional_setup(launcher)
            threading.Thread(target=notify_watchdog, args=(python,env,"recovered"), daemon=True).start()
            misses = 0
            probe_seconds,miss_limit,_=maintenance_watchdog_policy(env)
            next_probe = time.monotonic() + probe_seconds
            expected = (expected_app_version(), expected_installation_id(), expected_frontend_source_fingerprint())
            while proc.poll() is None and not stop_requested():
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
                if time.monotonic() < next_probe or proc.poll() is not None:
                    continue
                probe_seconds,miss_limit,_=maintenance_watchdog_policy(env)
                next_probe = time.monotonic() + probe_seconds
                try:
                    with urllib.request.urlopen(url + "api/live", timeout=5) as response:
                        error = health_contract_error(json.load(response), *expected)
                        if error: raise RuntimeError(error)
                    misses = 0
                    set_state(launcher, "ready", port=port, url=url, backend_pid=proc.pid, python_executable=str(python), browser_owner="windows_launcher" if env.get("DVP_NO_BROWSER") == "1" else "python_supervisor", browser_opened=None if env.get("DVP_NO_BROWSER") == "1" else bool(getattr(launcher, "browser_opened", False)))
                except Exception as exc:
                    misses += 1
                    launcher.log(f"[WATCHDOG] health miss {misses}/{miss_limit}: {exc}")
                    if misses >= miss_limit:
                        return 1
            exit_code = 130 if stop_requested() else int(proc.returncode or 0)
            if not stop_requested() and exit_code != 0:
                launcher.log(
                    f"[BACKEND_EXIT_DIAGNOSTIC] pid={proc.pid} exit_code={exit_code} "
                    f"port={port} python={python} log={launcher.log_path}"
                )
                launcher.log(
                    "[BACKEND_EXIT_DIAGNOSTIC] Backend berhenti setelah health-ready. "
                    "Ini bukan bukti kegagalan scheduler Trimmer; periksa traceback/lifespan, "
                    "worker startup, koneksi DB, dan shutdown signal tepat sebelum Finished server process."
                )
                launcher.tail_log(140)
                try:
                    diagnostic_path = user_log_root() / "backend-last-exit.json"
                    diagnostic_path.parent.mkdir(parents=True, exist_ok=True)
                    runner_diagnostic = {}
                    runner_path = user_log_root() / "backend-runner-exit.json"
                    if runner_path.is_file():
                        try:
                            runner_diagnostic = json.loads(runner_path.read_text(encoding="utf-8"))
                        except (OSError, ValueError, TypeError):
                            runner_diagnostic = {"read_error": "backend-runner-exit.json tidak dapat dibaca"}
                    log_tail = []
                    try:
                        log_tail = launcher.log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-100:]
                    except OSError:
                        pass
                    startup_state = {}
                    try:
                        state_path = user_log_root() / "startup-state.json"
                        startup_state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
                    except (OSError, ValueError, TypeError):
                        startup_state = {"read_error": "startup-state.json tidak dapat dibaca"}
                    diagnostic_path.write_text(json.dumps({
                        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
                        "pid": proc.pid, "exit_code": exit_code, "port": port,
                        "python_executable": str(python), "root": str(ROOT),
                        "log_path": str(launcher.log_path),
                        "stop_marker_present": stop_requested(),
                        "runner_diagnostic": runner_diagnostic,
                        "startup_state": startup_state,
                        "log_tail": log_tail,
                        "diagnostic_note": "Exit code saja tidak menetapkan akar masalah. Cocokkan signal/interpretation runner, startup_state, dan traceback pada log_tail.",
                    }, ensure_ascii=False, indent=2), encoding="utf-8")
                except OSError as exc:
                    launcher.log(f"[WARN] Tidak dapat menyimpan backend-last-exit.json: {exc}")
            return exit_code
        except KeyboardInterrupt:
            # Preserve an explicit diagnostic instead of silently converting a
            # supervisor interrupt into an unexplained backend exit/retry loop.
            interrupted_at = datetime.now().astimezone().isoformat(timespec="seconds")
            launcher.last_backend_exit_origin = "supervisor_keyboard_interrupt"
            launcher.log(f"[BACKEND_EXIT_DIAGNOSTIC] supervisor KeyboardInterrupt at {interrupted_at}; stop_marker={stop_requested()}")
            try:
                diagnostic_path = user_log_root() / "backend-last-exit.json"
                diagnostic_path.parent.mkdir(parents=True, exist_ok=True)
                diagnostic_path.write_text(json.dumps({
                    "timestamp": interrupted_at, "pid": proc.pid, "exit_code": 130,
                    "port": port, "python_executable": str(python), "root": str(ROOT),
                    "log_path": str(launcher.log_path), "stop_marker_present": stop_requested(),
                    "origin": "supervisor_keyboard_interrupt",
                    "diagnostic_note": "Supervisor menerima KeyboardInterrupt; tidak dapat disimpulkan sebagai crash backend.",
                }, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError as exc:
                launcher.log(f"[WARN] Tidak dapat menyimpan diagnostik KeyboardInterrupt: {exc}")
            return 130
        finally:
            # Cooperative stop works even without a console in a hidden Windows task.
            if stop_requested() and proc.poll() is None:
                try:
                    proc.wait(timeout=22)
                except subprocess.TimeoutExpired:
                    pass
            # Graceful signal where supported, then only the owned child tree.
            if proc.poll() is None and os.name == "nt":
                try:
                    import signal
                    proc.send_signal(signal.CTRL_BREAK_EVENT)
                    proc.wait(timeout=15)
                except (OSError, subprocess.SubprocessError):
                    pass
                if proc.poll() is None:
                    try:
                        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], timeout=15,
                                       capture_output=True, check=False)
                    except (OSError, subprocess.SubprocessError):
                        pass
            stop_process(proc)

def main() -> int:
    parser = argparse.ArgumentParser(description="Drone Video Platform reliable startup")
    parser.add_argument("--frontend-repair-only", action="store_true",
                        help="repair the frontend in the interactive session without starting another backend")
    args = parser.parse_args()
    env = configure_environment()
    if args.frontend_repair_only:
        env["DVP_AUTO_FRONTEND_REPAIR"] = "1"
        launcher = Launcher(env, setup_log_path(env))
        attempt = 0
        while not stop_requested():
            attempt += 1
            with installation_lock(FRONTEND / ".dvp-frontend-repair.lock") as acquired:
                if not acquired:
                    launcher.log("[FRONTEND] Repair dihentikan karena STOP aktif atau installer lock tidak tersedia.")
                    return 130 if stop_requested() else 3
                ok = repair_frontend(launcher, max_attempts=1)
            if ok:
                return 0
            state_path = Path(env.get("DVP_FRONTEND_REPAIR_STATE") or "")
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                state = {}
            if str(state.get("reason_code") or "") != "npm_registry_unreachable":
                return 1
            delay = min(900, 60 * (2 ** min(attempt - 1, 4)))
            write_frontend_repair_state(env, "retry_wait",
                "Registry npm belum stabil; repair staging akan mencoba lagi otomatis dengan exponential backoff.",
                attempt=attempt, max_attempts=0, diagnostic=str(state.get("diagnostic") or "npm registry unreachable"),
                log_path=str(launcher.log_path), command="npm ci (staging)",
                exit_code=state.get("exit_code"), reason_code="npm_registry_unreachable")
            launcher.log(f"[FRONTEND][NETWORK] Retry staging berikutnya dalam {delay}s; dependency aktif tidak diubah.")
            if not _wait_for_frontend_network_retry(launcher, delay):
                return 130
        return 130
    with supervisor_lock() as acquired:
        if not acquired:
            print("[INFO] Supervisor lain sudah memiliki runtime/data; tidak membuka backend kedua.", flush=True)
            return 0
        launcher = Launcher(env, setup_log_path(env))
        launcher.log(f"[START] {ROOT} | {sys.executable} | data={env['ADT_DATA_DIR']}")
        try:
            from .lifecycle_recovery import record_startup
        except ImportError:
            from lifecycle_recovery import record_startup
        record_startup(user_log_root(), str(ROOT), launcher.log)
        python = None
        data_ready = False
        ai_worker_started = False
        startup_preflight_done = False
        admission_ready = False
        cleanup_checked = False
        failures = 0
        while not stop_requested():
            started = time.monotonic()
            try:
                # Check ownership before starting any installer. A second START
                # must never rebuild frontend assets underneath a live backend.
                portable_mode = str(env.get("DVP_PORTABLE_MODE") or "").strip().lower() in {"1", "true", "yes", "on"}
                if not startup_preflight_done:
                    set_state(launcher, "checking_instance")
                    existing_port = existing_dvp_port()
                    if existing_port is not None:
                        if not getattr(launcher, "browser_opened", False) and env.get("DVP_NO_BROWSER") != "1":
                            launcher.browser_opened = bool(webbrowser.open(f"http://127.0.0.1:{existing_port}/", new=2))
                        set_state(launcher, "existing_backend", port=existing_port,
                                  url=f"http://127.0.0.1:{existing_port}/", browser_owner="python_supervisor")
                        wait_retry(30)
                        continue
                    if conflicting_dvp_port(env):
                        raise RuntimeError("Backend DVP revisi lain memakai data yang sama; tutup instance lama secara aman.")
                    if portable_mode and not data_ready:
                        # portable_workspace.py uses stdlib only, so the independent
                        # AI worker can start before backend-venv repair.
                        set_state(launcher, "preparing_data")
                        if not prepare_data(launcher, Path(sys.executable), env):
                            raise RuntimeError("Portable workspace belum siap; sumber lama tetap dipertahankan.")
                        data_ready = True
                    # Frontend dependencies/build are independent of backend-venv.
                    start_frontend_repair_in_background(launcher)
                    if portable_mode and data_ready and not ai_worker_started:
                        start_ai_provisioning_worker(launcher)
                        ai_worker_started = True
                    startup_preflight_done = True

                # Backend runtime is the hard prerequisite for FastAPI. Frontend
                # build and the UAIP worker run independently in the background.
                if python is None:
                    runtime_backoff_path = user_log_root() / "runtime-repair-backoff.json"
                    runtime_backoff = runtime_repair_backoff_delay(runtime_backoff_path)
                    if runtime_backoff > 0:
                        set_state(launcher, "runtime_repair_backoff", retry_seconds=runtime_backoff,
                                  backoff_file=str(runtime_backoff_path))
                        launcher.log(f"[RETRY] Perbaikan runtime Python ditunda {runtime_backoff}s sesuai backoff persisten; cache dan environment parsial dipertahankan.")
                        wait_retry(runtime_backoff)
                        continue
                    set_state(launcher, "preparing_runtime")
                    with installation_lock(VENV.parent / ".dvp-backend-venv-repair.lock") as install_acquired:
                        if not install_acquired:
                            break
                        python = create_or_repair_venv(launcher, env)
                    if python is None:
                        backoff = record_runtime_repair_failure(
                            runtime_backoff_path,
                            "Runtime Python/dependency/OpenCV belum lolos smoke-test; lihat startup log.")
                        launcher.log(f"[WARN] Provisioning runtime belum sehat; retry otomatis dalam {backoff['retry_delay_seconds']}s. Tidak ada environment/cache yang dihapus.")
                        raise RuntimeError("Runtime Python belum siap; lihat log probe/pip dan runtime-repair-backoff.json.")
                    clear_runtime_repair_backoff(runtime_backoff_path)

                # The API and local recovery page must not be held hostage by npm,
                # Vite or a network outage. The recovery screen polls frontend-status
                # and self-reloads when the exact current bundle becomes available.
                start_frontend_repair_in_background(launcher)

                # Never start another revision against the same active library.
                set_state(launcher, "checking_instance")
                existing = existing_dvp_port()
                if existing is not None:
                    if not getattr(launcher, "browser_opened", False) and env.get("DVP_NO_BROWSER") != "1":
                        launcher.browser_opened = bool(webbrowser.open(f"http://127.0.0.1:{existing}/", new=2))
                    set_state(launcher, "existing_backend", port=existing, url=f"http://127.0.0.1:{existing}/", browser_owner="windows_launcher" if env.get("DVP_NO_BROWSER") == "1" else "python_supervisor", browser_opened=None if env.get("DVP_NO_BROWSER") == "1" else bool(getattr(launcher, "browser_opened", False)))
                    wait_retry(30)
                    continue
                if conflicting_dvp_port(env):
                    raise RuntimeError("Backend DVP revisi lain memakai data yang sama; tutup instance lama secara aman.")
                # Data migration/merge runs only after proving that no older backend
                # owns the same SQLite/data root.
                if not data_ready:
                    set_state(launcher, "preparing_data")
                    if not prepare_data(launcher, python, env):
                        python = None
                        raise RuntimeError("Data persisten belum siap; tidak dihapus.")
                    data_ready = True
                if not ai_worker_started:
                    start_ai_provisioning_worker(launcher)
                    ai_worker_started = True
                # One-time, whitelist-only cleanup runs only after confirming no
                # active DVP backend owns these caches. Core Trimmer AI and user media stay.
                if not cleanup_checked and env.get("DVP_SKIP_GIS_AERIAL_CLEANUP") != "1" and env.get("DVP_SKIP_GEO_AERIAL_CLEANUP") != "1":
                    cleanup_script = ROOT / "scripts" / "ops" / "remove_gis_aerial_assets.py"
                    if cleanup_script.is_file():
                        launcher.run("Rev133.10 GIS/OSM/Aerial Takeout cleanup",
                                     [sys.executable, str(cleanup_script), "--apply", "--once"],
                                     cwd=ROOT, timeout=180, fatal=False, env=env)
                    cleanup_checked = True
                if not admission_ready:
                    if not verify_admission_source_runtime(launcher, python, env):
                        raise RuntimeError("ADMISSION_RUNTIME_MISMATCH: scheduler Trimmer yang dimuat tidak cocok dengan source release ini.")
                    admission_ready = True
                port = choose_port(launcher)
                if port is None: raise RuntimeError("Tidak ada port backend bebas.")
                # DB bootstrap already runs inside ASGI lifespan. No redundant --init-db import.
                code = run_server(launcher, python, port, env)
                if stop_requested() or env.get("DVP_DISABLE_WATCHDOG") == "1":
                    set_state(launcher, "stopped" if stop_requested() else "watchdog_disabled", exit_code=code, reason="user_stop" if stop_requested() else "watchdog_disabled")
                    return code
                if getattr(launcher, "last_backend_exit_origin", None) == "supervisor_keyboard_interrupt":
                    # A parent/supervisor console interrupt is not an ordinary
                    # backend crash. Respect it rather than resurrecting a process
                    # after an explicit Ctrl+C/operator interruption.
                    set_state(launcher, "interrupted", exit_code=code,
                              reason="supervisor_keyboard_interrupt")
                    return 130
                runner_exit = {}
                try:
                    runner_path = user_log_root() / "backend-runner-exit.json"
                    if runner_path.is_file():
                        started_epoch = float(getattr(launcher, "last_backend_started_epoch", 0) or 0)
                        if runner_path.stat().st_mtime >= started_epoch - 2:
                            runner_exit = json.loads(runner_path.read_text(encoding="utf-8"))
                        else:
                            runner_exit = {"interpretation": "runner_diagnostic_stale"}
                except (OSError, ValueError, TypeError):
                    runner_exit = {"interpretation": "runner_diagnostic_unreadable"}
                runner_interpretation = str(runner_exit.get("interpretation") or "runner_diagnostic_missing")
                runner_signal = str(runner_exit.get("signal") or "none")
                reason = f"Backend exited ({code}); runner={runner_interpretation}; signal={runner_signal}"
                if code == 130:
                    reason += "; possible SIGINT/KeyboardInterrupt (not proof of dependency failure)"
                if code in {70, 71} and time.monotonic() - started < 180 and failures >= 2:
                    # Only re-probe runtime after explicit runner/import failures.
                    # Exit 130/72 is not evidence that Python dependencies are broken.
                    python = None
                    admission_ready = False
            except KeyboardInterrupt:
                break
            except PortableWorkspaceBlocked as exc:
                # This is an operator handover condition, not a transient runtime crash.
                # Keep all old data untouched and retry gently so START can continue
                # automatically after the old release has been stopped cleanly.
                reason = str(exc)
                launcher.log("[PORTABLE][WAITING_FOR_HANDOVER] " + reason)
                launcher.log("[ACTION] Jalankan STOP penuh dari paket aktif (stop.bat/menu 7); STOP akan menelusuri runner/root lama dari metadata dan Scheduled Task, lalu membersihkan lock runtime lokal setelah bebas.")
                set_state(launcher, "blocked_portable_migration", error=reason,
                          retry_seconds=30, action_required=True, data_preserved=True)
                wait_retry(30)
                continue
            except Exception as exc:
                reason = f"{type(exc).__name__}: {exc}"
                launcher.log(traceback.format_exc())
            failures = 1 if time.monotonic() - started >= 900 else failures + 1
            delay = retry_delay(failures)
            launcher.log(f"[RECOVERY] {reason}; retry {delay}s; failures={failures}")
            set_state(launcher, "retry_wait", error=reason, retry_seconds=delay, failures=failures)
            if failures >= maintenance_watchdog_policy(env)[2]:
                notify_watchdog(python,env,"failed",failures)
                try:
                    alert = user_data_root() / "maintenance" / "watchdog-alert.txt"
                    alert.parent.mkdir(parents=True, exist_ok=True)
                    alert.write_text(f"{datetime.now().isoformat()} | {reason} | failures={failures} | retry={delay}s", encoding="utf-8")
                except OSError as exc:
                    launcher.log(f"[WARN] Alert file unavailable: {exc}")
            wait_retry(delay)
        set_state(launcher, "stopped" if stop_requested() else "interrupted", reason="user_stop" if stop_requested() else "unmarked_exit")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception:
        # Preserve the complete fatal traceback even when configure_environment,
        # the storage resolver, or supervisor_lock fails before Launcher exists.
        detail = traceback.format_exc()
        try:
            layout = resolve_storage_layout(app_root=ROOT)
            layout.logs.mkdir(parents=True, exist_ok=True)
            fatal_path = layout.logs / "startup-fatal-error.log"
            with fatal_path.open("a", encoding="utf-8", errors="replace") as stream:
                stream.write(f"\n[{datetime.now().isoformat(timespec='seconds')}] FATAL STARTUP\n")
                stream.write(detail + "\n")
        except Exception:
            pass
        print(detail, file=sys.stderr, flush=True)
        raise SystemExit(1)
