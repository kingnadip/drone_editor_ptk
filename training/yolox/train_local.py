"""Isolated, no-login local YOLOX-S fine-tuning bootstrap for Windows/Linux."""
from __future__ import annotations
import argparse, json, os, shutil, subprocess, sys, time, urllib.request, zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def write_status(path: Path, **values):
    path.parent.mkdir(parents=True, exist_ok=True)
    current = {}
    try: current = json.loads(path.read_text(encoding="utf-8"))
    except Exception: pass
    current.update(values, updated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(current, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def run(command, *, cwd=None, env=None, log=None, check=True):
    print("RUN:", " ".join(map(str, command)), flush=True)
    with (log.open("a", encoding="utf-8", errors="replace") if log else open(os.devnull, "w")) as out:
        proc = subprocess.run(list(map(str, command)), cwd=str(cwd) if cwd else None, env=env,
                              stdout=out, stderr=subprocess.STDOUT, check=False)
    if check and proc.returncode:
        raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(map(str, command))}")
    return proc.returncode


def download(url: str, dest: Path):
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "DroneVideoPlatform-local-training/1.0"})
    with urllib.request.urlopen(req, timeout=90) as response, temp.open("wb") as out:
        shutil.copyfileobj(response, out)
    if temp.stat().st_size < 1024:
        raise RuntimeError(f"Download terlalu kecil: {url}")
    os.replace(temp, dest)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset-zip", type=Path)
    ap.add_argument("--dataset-dir", type=Path)
    ap.add_argument("--job-dir", required=True, type=Path)
    ap.add_argument("--data-root", required=True, type=Path)
    ap.add_argument("--epochs", type=int, default=30)
    ap.add_argument("--batch-size", type=int, default=4)
    ap.add_argument("--workers", type=int, default=2)
    args = ap.parse_args()
    job = args.job_dir.resolve(); job.mkdir(parents=True, exist_ok=True)
    status_path = job / "status.json"; log_path = job / "training.log"
    data_root = args.data_root.resolve()
    runtime = data_root / "models" / "yolox_training_runtime"
    venv = runtime / "venv"
    py = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    repo_zip = runtime / "YOLOX-0.3.0.zip"; repo = runtime / "YOLOX-0.3.0"
    weights = runtime / "yolox_s.pth"
    output = job / "output"
    try:
        write_status(status_path, status="preparing", progress=2, stage="Memeriksa dataset", error=None)
        if bool(args.dataset_zip) == bool(args.dataset_dir):
            raise RuntimeError("Pilih tepat satu sumber dataset: --dataset-zip atau --dataset-dir.")
        if args.dataset_zip and not args.dataset_zip.is_file(): raise RuntimeError("Dataset ZIP tidak ditemukan.")
        if args.dataset_dir and (not args.dataset_dir.is_dir() or not (args.dataset_dir / "manifest.json").is_file()):
            raise RuntimeError("Folder dataset COCO tidak valid atau manifest.json tidak ditemukan.")
        if venv.exists() and not py.is_file(): shutil.rmtree(venv, ignore_errors=True)
        if not py.is_file():
            write_status(status_path, status="installing", progress=5, stage="Membuat runtime Python terisolasi")
            base_python = [sys.executable]
            if sys.version_info[:2] not in {(3, 11), (3, 12)}:
                # YOLOX upstream training stack is pinned to Python 3.11/3.12
                # for stable PyTorch 2.5.1 and legacy exporter compatibility.
                base_python = []
                if os.name == "nt":
                    for minor in ("3.12", "3.11"):
                        candidate = ["py", f"-{minor}"]
                        probe = subprocess.run(candidate + ["-c", "import sys; print(sys.version_info[:2])"],
                                               capture_output=True, text=True)
                        if probe.returncode == 0:
                            base_python = candidate
                            break
                if not base_python:
                    raise RuntimeError("Fine-tuning YOLOX lokal memerlukan Python 3.11 atau 3.12. Pasang Python 3.12 (core Drone Platform tetap dapat berjalan tanpa komponen training ini), lalu ulangi.")
            run(base_python + ["-m", "venv", venv], log=log_path)
        write_status(status_path, status="installing", progress=8, stage="Memasang PyTorch CUDA dan dependensi publik tanpa login")
        run([py, "-m", "pip", "install", "--upgrade", "pip", "setuptools", "wheel"], log=log_path)
        run([py, "-m", "pip", "install", "torch==2.5.1+cu118", "torchvision==0.20.1+cu118",
             "--index-url", "https://download.pytorch.org/whl/cu118"], log=log_path)
        cuda_probe = subprocess.run([py, "-c", "import torch; print(torch.cuda.is_available()); print(torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'NO_CUDA')"],
                                    capture_output=True, text=True)
        if cuda_probe.returncode != 0 or not cuda_probe.stdout.splitlines() or cuda_probe.stdout.splitlines()[0].strip().lower() != "true":
            raise RuntimeError("Fine-tuning YOLOX-S upstream memerlukan GPU NVIDIA CUDA. CUDA tidak terdeteksi pada runtime training terisolasi; anotasi, dataset export, evaluasi, dan inferensi CPU tetap dapat digunakan, tetapi training tidak dimulai.")
        write_status(status_path, status="installing", progress=16, stage=f"GPU training siap: {cuda_probe.stdout.splitlines()[1] if len(cuda_probe.stdout.splitlines()) > 1 else 'NVIDIA CUDA'}")
        run([py, "-m", "pip", "install", "numpy==1.26.4", "onnx==1.17.0", "onnx-simplifier==0.4.36",
             "pycocotools", "opencv-python-headless==4.10.0.84", "loguru", "tqdm", "tabulate",
             "thop", "ninja", "psutil", "tensorboard", "scipy", "Pillow", "rich"], log=log_path)
        if not repo.is_dir():
            write_status(status_path, status="installing", progress=20, stage="Mengunduh source YOLOX resmi")
            download("https://codeload.github.com/Megvii-BaseDetection/YOLOX/zip/refs/tags/0.3.0", repo_zip)
            with zipfile.ZipFile(repo_zip) as archive: archive.extractall(runtime)
        write_status(status_path, status="installing", progress=35, stage="Memasang framework YOLOX v0.3.0 lokal", framework_version="0.3.0")
        run([py, "-m", "pip", "install", "-v", "--no-deps", "-e", repo], log=log_path)
        if not weights.is_file():
            write_status(status_path, status="installing", progress=42, stage="Mengunduh bobot awal YOLOX-S publik")
            download("https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_s.pth", weights)
        if args.dataset_dir:
            dataset = args.dataset_dir.resolve()
        else:
            dataset = job / "dataset"; dataset.mkdir(exist_ok=True)
            with zipfile.ZipFile(args.dataset_zip) as archive: archive.extractall(dataset)
        manifest = json.loads((dataset / "manifest.json").read_text(encoding="utf-8"))
        if not manifest.get("training_ready"):
            raise RuntimeError(manifest.get("training_block_reason") or "Dataset belum memiliki split independen.")
        classes = manifest.get("class_names") or []
        if not classes: raise RuntimeError("Dataset tidak memiliki class_names.")
        exp = ROOT / "training" / "yolox" / "dvp_yolox_exp.py"
        env = os.environ.copy(); env.update({
            "DVP_COCO_DATASET": str(dataset), "DVP_NUM_CLASSES": str(len(classes)),
            "DVP_EPOCHS": str(max(5, min(300, args.epochs))), "DVP_WORKERS": str(max(0, min(8, args.workers))),
            "DVP_EVAL_SPLIT": "val2017",
        })
        output.mkdir(parents=True, exist_ok=True)
        write_status(status_path, status="training", progress=48, stage="Fine-tuning YOLOX-S pada GPU lokal",
                     classes=classes, dataset_manifest=manifest,
                     training_device=(cuda_probe.stdout.splitlines()[1] if len(cuda_probe.stdout.splitlines()) > 1 else "NVIDIA CUDA"))
        train_cmd = [py, repo / "tools" / "train.py", "-f", exp, "-d", "1", "-b", str(max(1, min(16, args.batch_size))),
                     "-o", "-c", weights, "--experiment-name", "dvp_yolox_s"]
        run(train_cmd, cwd=repo, env=env, log=log_path)
        ckpt = repo / "YOLOX_outputs" / "dvp_yolox_s" / "best_ckpt.pth"
        if not ckpt.is_file():
            # Fallback to the most recent checkpoint only if best_ckpt was not emitted.
            candidates = sorted((repo / "YOLOX_outputs" / "dvp_yolox_s").glob("*.pth"), key=lambda p: p.stat().st_mtime, reverse=True)
            if not candidates: raise RuntimeError("Training selesai tanpa checkpoint yang dapat digunakan.")
            ckpt = candidates[0]
        write_status(status_path, status="exporting", progress=82, stage="Ekspor checkpoint ke ONNX")
        onnx_path = output / f"yolox_s_drone_{job.name}.onnx"
        export_cmd = [py, repo / "tools" / "export_onnx.py", "-f", exp, "-c", ckpt,
                      "--output-name", onnx_path, "--input", "input"]
        run(export_cmd, cwd=repo, env=env, log=log_path)
        # The official exporter may place output in CWD when --output-name is not honored.
        if not onnx_path.is_file():
            matches = list(repo.glob("*.onnx")) + list(output.glob("*.onnx"))
            if matches: shutil.copy2(max(matches, key=lambda p: p.stat().st_mtime), onnx_path)
        if not onnx_path.is_file(): raise RuntimeError("Ekspor ONNX tidak menghasilkan file model.")
        write_status(status_path, status="evaluating", progress=90, stage="Evaluasi test independen (precision, recall, mAP)")
        env["DVP_EVAL_SPLIT"] = "test2017"
        metrics_path = output / "metrics.json"
        run([py, ROOT / "training" / "yolox" / "evaluate_onnx_metrics.py", "--dataset", dataset,
             "--onnx", onnx_path, "--classes", dataset / "classes.json", "--output", metrics_path],
            cwd=ROOT, env=env, log=log_path)
        metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
        final_model_dir = data_root / "models" / "trained"; final_model_dir.mkdir(parents=True, exist_ok=True)
        final_model = final_model_dir / onnx_path.name
        shutil.copy2(onnx_path, final_model)
        import hashlib
        digest = hashlib.sha256(final_model.read_bytes()).hexdigest()
        write_status(status_path, status="completed", progress=100, stage="Training, export, dan evaluasi selesai",
                     checkpoint=str(ckpt), onnx_path=str(final_model), sha256=digest, metrics=metrics,
                     promotion_status="pending_operator_validation",
                     note="Model disimpan sebagai kandidat lokal. Tidak otomatis menggantikan detektor produksi sebelum operator meninjau metrik dan uji video.")
    except Exception as exc:
        write_status(status_path, status="failed", progress=100, stage="Proses dihentikan dengan aman", error=f"{type(exc).__name__}: {exc}")
        raise

if __name__ == "__main__":
    main()
