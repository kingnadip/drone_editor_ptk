"""Idempotent UAIP runtime bootstrap (Windows-first, local-only AI).

The existing app remains usable without Ollama. When network and installation
permissions are available, this helper installs Ollama via WinGet, starts its local
service, pulls Moondream only when missing, and validates a vision request. It never
uses a cloud API, account login, or API key.
"""
from __future__ import annotations
import argparse, json, os, shutil, subprocess, sys, time, urllib.error, urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODEL = os.environ.get("DVP_OLLAMA_VISION_MODEL", "moondream:latest")
BASE = "http://127.0.0.1:11434"
DATA = Path(os.environ.get("DVP_DATA_DIR") or os.environ.get("ADT_DATA_DIR") or (ROOT / "data"))
STATUS = DATA / "models" / "ollama_bootstrap_status.json"


@contextmanager
def single_instance_lock():
    """Prevent overlapping Ollama installer/pull processes across app restarts."""
    lock_path = STATUS.parent / ".ollama-bootstrap.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    stream = lock_path.open("a+b")
    acquired = False
    try:
        if os.name == "nt":
            import msvcrt
            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"\0"); stream.flush()
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                acquired = False
        else:
            import fcntl
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                acquired = False
        yield acquired
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        stream.close()


def write_status(state: str, message: str, **extra) -> None:
    STATUS.parent.mkdir(parents=True, exist_ok=True)
    payload = {"state": state, "message": message, "model": MODEL,
               "local_endpoint": BASE, "updated_at": datetime.now(timezone.utc).isoformat(), **extra}
    tmp = STATUS.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATUS)
    print(f"[{state.upper()}] {message}", flush=True)


def request(path: str, payload: dict | None = None, timeout: int = 20) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data,
        headers={"Accept":"application/json", **({"Content-Type":"application/json"} if data else {})})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read(8 * 1024 * 1024).decode("utf-8", "replace"))


def find_ollama() -> str | None:
    found = shutil.which("ollama")
    if found: return found
    candidates = []
    for var in ("LOCALAPPDATA", "ProgramFiles"):
        root = os.environ.get(var)
        if root:
            candidates.extend([Path(root)/"Programs"/"Ollama"/"ollama.exe", Path(root)/"Ollama"/"ollama.exe"])
    for path in candidates:
        if path.is_file(): return str(path)
    return None


def install_ollama() -> str | None:
    binary = find_ollama()
    if binary: return binary
    winget = shutil.which("winget")
    if not winget:
        write_status("blocked", "Ollama belum terpasang dan WinGet tidak tersedia. Instalasi otomatis tidak dapat dijalankan pada host ini.",
                     retryable=True, reason="winget_unavailable")
        return None
    write_status("installing", "Memasang Ollama resmi melalui WinGet (scope pengguna).")
    command = [winget, "install", "--id", "Ollama.Ollama", "--exact", "--scope", "user",
               "--accept-package-agreements", "--accept-source-agreements", "--disable-interactivity"]
    if os.environ.get("DVP_CLI_PROGRESS", "0") == "1":
        # Do not use --silent in foreground setup: WinGet can show its native progress.
        result = subprocess.run(command, stdout=sys.stdout, stderr=sys.stdout, timeout=900, check=False)
        output = "Detail WinGet tercatat pada log ollama-bootstrap.log."
    else:
        result = subprocess.run(command + ["--silent"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, timeout=900, check=False)
        output = (result.stdout or "")[-4000:]
    binary = find_ollama()
    if result.returncode != 0 and not binary:
        write_status("failed", "Instalasi Ollama melalui WinGet gagal.", returncode=result.returncode,
                     output=output, retryable=True)
        return None
    if not binary:
        write_status("installed_pending_path", "Installer selesai tetapi binary Ollama belum ditemukan. Restart proses/Windows lalu ulangi bootstrap.",
                     returncode=result.returncode, retryable=True)
        return None
    return binary


def start_service(binary: str, *, record_status=True) -> bool:
    try:
        request("/api/version", timeout=3)
        return True
    except Exception:
        pass
    if record_status:write_status("starting_service", "Menjalankan Ollama pada loopback 127.0.0.1:11434.")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    service_env = os.environ.copy()
    model_root = service_env.get("DVP_OLLAMA_MODELS")
    if model_root:
        Path(model_root).mkdir(parents=True, exist_ok=True)
        service_env["OLLAMA_MODELS"] = model_root
    try:
        subprocess.Popen([binary, "serve"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=flags, cwd=str(ROOT), env=service_env)
    except (OSError, subprocess.SubprocessError) as exc:
        if record_status:write_status("failed", f"Tidak dapat menjalankan Ollama service: {exc}", retryable=True)
        return False
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            request("/api/version", timeout=3)
            return True
        except Exception: time.sleep(2)
    if record_status:write_status("service_unavailable", "Ollama service belum merespons pada localhost:11434.", retryable=True)
    return False


def pull_and_validate(binary: str, *, download_only=False) -> bool:
    try:
        tags = request("/api/tags", timeout=15)
    except Exception as exc:
        write_status("service_unavailable", f"Ollama API tidak dapat dibaca: {exc}", retryable=True)
        return False
    names = {str(row.get("name") or row.get("model") or "") for row in tags.get("models", []) if isinstance(row, dict)}
    if MODEL not in names and MODEL.split(":")[0] not in {x.split(":")[0] for x in names}:
        write_status("downloading_model", f"Mengunduh {MODEL} dari registry Ollama publik. Unduhan hanya dilakukan jika model belum tersedia.")
        try:
            # Ollama emits per-layer byte/percent progress. Inherit the managed
            # stdout pipe so the foreground AI Manager can show it live in CMD.
            process = subprocess.Popen([binary, "pull", MODEL], stdin=subprocess.DEVNULL,
                                       stdout=sys.stdout, stderr=sys.stdout)
            returncode = process.wait(timeout=7200)
        except subprocess.TimeoutExpired:
            try:
                process.terminate()
                process.wait(timeout=10)
            except Exception:
                try: process.kill()
                except Exception: pass
            write_status("download_interrupted", "Unduhan Moondream melewati batas waktu. Ulangi bootstrap; Ollama akan melanjutkan sesuai kemampuan downloader.", retryable=True)
            return False
        if returncode != 0:
            write_status("download_failed", "Ollama gagal mengunduh Moondream.", returncode=returncode,
                         output="Detail progres/diagnostik tercatat pada log ollama-bootstrap.log.", retryable=True)
            return False
    # Verify the model is registered and can process a tiny image payload.
    try:
        tags = request("/api/tags", timeout=15)
        selected_row = next((row for row in tags.get("models", [])
                             if isinstance(row, dict) and str(row.get("name") or row.get("model") or "").split(":")[0] == MODEL.split(":")[0]), None)
        selected = str(selected_row.get("name") or selected_row.get("model")) if selected_row else None
        if not selected: raise RuntimeError("Model belum muncul pada daftar tag setelah pull.")
        model_digest = str((selected_row or {}).get("digest") or "")
        if download_only:
            if not model_digest:raise RuntimeError('Model digest absent')
            write_status('assets_cached','Moondream tersedia di penyimpanan lokal; inferensi belum diuji.',selected_model=selected,model_digest=model_digest,self_test='pending')
            return True
        details = request("/api/show", {"model":selected}, timeout=45)
        capabilities = [str(x).casefold() for x in details.get("capabilities", [])]
        if capabilities and "vision" not in capabilities:
            raise RuntimeError(f"Model tidak menyatakan kapabilitas vision: {capabilities}")
        # Minimal 1x1 PNG. This checks the image endpoint without inventing a scene label.
        pixel_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p2sAAAAASUVORK5CYII="
        import base64
        prompt = {"model":selected,"prompt":"Describe the image briefly.","images":[pixel_png_b64],"stream":False,"keep_alive":0}
        response = request("/api/generate", prompt, timeout=120)
        if not isinstance(response.get("response"), str): raise RuntimeError("Respons vision tidak memiliki field response.")
        write_status("ready", "Ollama aktif dan model vision lulus self-test gambar lokal.",
                     selected_model=selected, model_digest=model_digest, capabilities=capabilities, self_test="passed",
                     response_preview=response.get("response", "")[:160])
        return True
    except Exception as exc:
        write_status("validation_failed", f"Moondream terpasang tetapi self-test vision gagal: {exc}", retryable=True)
        return False


def main() -> int:
    parser=argparse.ArgumentParser()
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--download-only", action="store_true")
    parser.add_argument("--start-service-only", action="store_true")
    args=parser.parse_args()
    binary=find_ollama()
    if args.start_service_only:
        with single_instance_lock() as acquired:
            return 0 if acquired and binary and start_service(binary,record_status=False) else 3
    if args.check_only:
        try:
            version=request("/api/version",timeout=3)
            tags=request("/api/tags",timeout=5)
            print(json.dumps({"binary":binary,"service":version,"models":[x.get("name") for x in tags.get("models",[])]},ensure_ascii=False))
            return 0
        except Exception as exc:
            print(json.dumps({"binary":binary,"error":str(exc)},ensure_ascii=False))
            return 1
    with single_instance_lock() as acquired:
        if not acquired:
            print(json.dumps({"state":"already_running","message":"Bootstrap Ollama lain sedang berjalan; proses ini tidak membuat pull duplikat."}),flush=True)
            return 5
        write_status("checking", "Memeriksa instalasi Ollama dan model vision lokal.")
        binary=install_ollama()
        if not binary: return 2
        if not start_service(binary): return 3
        return 0 if pull_and_validate(binary,download_only=args.download_only) else 4

if __name__ == "__main__": raise SystemExit(main())
