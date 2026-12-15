from __future__ import annotations

"""Install the optional CPU Torch stack without importing the backend app.

The AI Manager runs this with the system Python control-plane. Wheels are staged
outside backend-venv, probed in a child process, and atomically promoted only
when the staged runtime passes its CPU self-test. Existing runtime snapshots are
retained as timestamped backups for rollback.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

TORCH_VERSION = "2.14.1"
TORCHVISION_VERSION = "0.29.1"
ROOT = Path(__file__).resolve().parents[2]
PROBE = ROOT / "scripts" / "ops" / "torch_runtime_probe.py"


def _run_probe(site: Path, torch_home: Path, option: str, timeout: int = 600) -> tuple[bool, str]:
    env = os.environ.copy()
    env["DVP_TORCH_SITE"] = str(site)
    env["TORCH_HOME"] = str(torch_home)
    env["DVP_TORCH_PROBE_TRACEBACK"] = "1"
    command = [sys.executable, str(PROBE), option]
    if option == "--prepare-pretrained" and env.get("DVP_CLI_PROGRESS") == "1":
        # torch.hub/tqdm writes the official checkpoint progress to stderr.
        # Merge it into the managed stdout pipe so CMD and the per-item log see it.
        process = subprocess.Popen(command, stdout=sys.stdout, stderr=sys.stdout, env=env)
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill(); process.wait(timeout=10)
            return False, f"Pretrained checkpoint probe timed out after {timeout}s"
        return code == 0, ("" if code == 0 else f"prepare-pretrained probe exit={code}; see UAIP provisioning log")
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, env=env, check=False)
    detail = ((result.stdout or "") + "\n" + (result.stderr or "")).strip()
    return result.returncode == 0, detail[-5000:]


def _log_path() -> Path:
    log_dir = Path(os.environ.get("DVP_LOG_DIR") or (Path(os.environ.get("DVP_AI_CACHE_ROOT") or Path.home() / ".cache" / "dvp") / "logs"))
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / f"ai-torch-standalone-{time.strftime('%Y%m%d-%H%M%S')}.log"


def main() -> int:
    if sys.version_info < (3, 11) or sys.maxsize <= 2**32:
        raise RuntimeError("PyTorch CPU control-plane memerlukan Python 3.11+ 64-bit.")
    raw_target = os.environ.get("DVP_TORCH_SITE")
    if not raw_target:
        raise RuntimeError("DVP_TORCH_SITE tidak ditetapkan oleh storage resolver.")
    target = Path(raw_target).expanduser().resolve()
    torch_home = Path(os.environ.get("TORCH_HOME") or (Path(os.environ.get("DVP_AI_CACHE_ROOT") or target.parent) / "torch")).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    torch_home.mkdir(parents=True, exist_ok=True)
    log_path = _log_path()

    # Reuse a prior working runtime; missing/corrupt pretrained weights are repaired
    # separately without reinstalling hundreds of megabytes of valid wheels.
    if target.is_dir():
        healthy, detail = _run_probe(target, torch_home, "--self-test", timeout=300)
        if healthy:
            print("[REUSE] PyTorch/TorchVision runtime existing lulus CPU self-test.", flush=True)
        else:
            print("[REPAIR] Runtime Torch lama tidak lolos probe; membuat staging baru.", flush=True)
            print(detail, flush=True)
    else:
        healthy = False

    if not healthy:
        stage = target.with_name(target.name + ".staging")
        if stage.exists():
            failed = target.with_name(target.name + f".staging-incomplete-{time.strftime('%Y%m%d-%H%M%S')}")
            os.replace(stage, failed)
            print(f"[PRESERVE] Staging lama dipertahankan: {failed}", flush=True)
        stage.mkdir(parents=True, exist_ok=True)
        try:
            try:
                import pip  # noqa: F401
            except Exception:
                ensure = subprocess.run([sys.executable, "-m", "ensurepip", "--upgrade"],
                                         capture_output=True, text=True, timeout=300, check=False)
                if ensure.returncode:
                    raise RuntimeError("ensurepip gagal: " + ((ensure.stdout or "") + (ensure.stderr or ""))[-1800:])
            free = shutil.disk_usage(target.parent).free
            if free < 4 * 1024**3:
                raise RuntimeError(f"Ruang disk Torch kurang dari 4 GiB; tersedia {free / 1024**3:.1f} GiB.")
            command = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
                       "--progress-bar", "on", "--no-warn-script-location", "--retries", "8", "--timeout", "60",
                       "--only-binary=:all:", "--upgrade", "--target", str(stage),
                       "--index-url", "https://download.pytorch.org/whl/cpu",
                       f"torch=={TORCH_VERSION}", f"torchvision=={TORCHVISION_VERSION}"]
            print("[INSTALL] Menyiapkan wheel CPU PyTorch/TorchVision pada staging terpisah.", flush=True)
            install_env = os.environ.copy()
            install_env["PIP_PROGRESS_BAR"] = "on"
            install_env["PIP_NO_INPUT"] = "1"
            log_path.write_text("PyTorch/TorchVision pip install output is streamed live to the managed UAIP provisioning log.\nCOMMAND: " + subprocess.list2cmdline(command) + "\n", encoding="utf-8")
            try:
                result = subprocess.run(command, stdout=sys.stdout, stderr=sys.stdout, timeout=2400,
                                        check=False, env=install_env)
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"pip PyTorch/TorchVision melewati batas 40 menit; lihat log {log_path} dan UAIP provisioning log.") from exc
            with log_path.open("a", encoding="utf-8") as log:
                log.write(f"\nEXIT_CODE: {result.returncode}\n")
            if result.returncode:
                raise RuntimeError(f"pip exit={result.returncode}; command log={log_path}; detail tersedia pada UAIP provisioning log")
            staged_ok, staged_detail = _run_probe(stage, torch_home, "--self-test", timeout=600)
            if not staged_ok:
                raise RuntimeError("Staging Torch tidak lolos CPU self-test: " + staged_detail[-2500:])

            backup = None
            if target.exists():
                backup = target.with_name(target.name + f".previous-{time.strftime('%Y%m%d-%H%M%S')}")
                os.replace(target, backup)
            try:
                os.replace(stage, target)
            except Exception:
                if backup and backup.exists() and not target.exists():
                    os.replace(backup, target)
                raise
            print("[OK] Runtime CPU dipromosikan setelah self-test.", flush=True)
            if backup:
                print(f"[PRESERVE] Runtime sebelumnya disimpan: {backup}", flush=True)
        except Exception:
            if stage.exists():
                failed = target.with_name(target.name + f".staging-failed-{time.strftime('%Y%m%d-%H%M%S')}")
                try:
                    os.replace(stage, failed)
                    print(f"[PRESERVE] Staging gagal dipertahankan untuk diagnosis: {failed}", flush=True)
                except OSError:
                    pass
            raise

    # This fetch uses TorchVision's official weights URL + check_hash=True and then
    # verifies the filename's embedded SHA-256 prefix before a real tensor forward.
    ready, detail = _run_probe(target, torch_home, "--prepare-pretrained", timeout=1800)
    if not ready:
        raise RuntimeError("MobileNetV3 official checkpoint/self-test gagal: " + detail[-3000:])
    print("[OK] PyTorch CPU, TorchVision, dan MobileNetV3 pretrained siap; backend belum memuat model ke memori.", flush=True)
    print(json.dumps({"state": "ready", "torch_site": str(target), "torch_home": str(torch_home),
                      "torch_version": TORCH_VERSION, "torchvision_version": TORCHVISION_VERSION,
                      "pretrained_forward_test": "passed", "log": str(log_path)}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.TimeoutExpired as exc:
        print(f"[ERROR] Proses Torch melewati batas waktu: {exc}", flush=True)
        raise SystemExit(2)
    except Exception as exc:
        print(f"[ERROR] {type(exc).__name__}: {exc}", flush=True)
        raise SystemExit(2)
