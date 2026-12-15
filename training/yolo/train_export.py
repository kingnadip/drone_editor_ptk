#!/usr/bin/env python3
"""Optional Ultralytics YOLO fine-tuning and ONNX export for the DVP runtime."""
from __future__ import annotations

import argparse
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", default=str(Path(__file__).resolve().parent / "dataset.yaml"))
    parser.add_argument("--model", default="yolo11n.pt", help="Mis. yolo11n.pt atau yolov8n.pt")
    parser.add_argument("--epochs", type=int, default=40)
    parser.add_argument("--imgsz", type=int, default=640)
    parser.add_argument("--batch", type=int, default=2)
    parser.add_argument("--workers", type=int, default=0)
    parser.add_argument("--device", default="auto", help="auto, cpu, 0, atau ID GPU")
    parser.add_argument("--name", default="drone_custom")
    parser.add_argument("--output-dir", default=str(ROOT / "data" / "models"))
    parser.add_argument("--allow-small-cpu", action="store_true", help="Izinkan CPU kecil; sangat lambat dan tidak direkomendasikan")
    args = parser.parse_args()
    if args.epochs < 1 or args.imgsz < 320 or args.batch < 1 or args.workers < 0:
        parser.error("epochs/batch harus positif, imgsz minimal 320, workers tidak boleh negatif")
    data_yaml = Path(args.data).expanduser().resolve()
    if not data_yaml.is_file():
        parser.error(f"Dataset YAML tidak ditemukan: {data_yaml}. Salin dataset.yaml.example menjadi dataset.yaml dan sesuaikan path/names.")

    try:
        import torch
        from ultralytics import YOLO
    except ImportError as exc:
        parser.error(f"Ultralytics/PyTorch belum terpasang. Baca training/yolo/README.md. Detail: {exc}")

    use_cuda = bool(torch.cuda.is_available())
    if args.device == "auto":
        device = "0" if use_cuda else "cpu"
    else:
        device = args.device
    if device == "cpu" and not args.allow_small_cpu:
        parser.error("Training CPU lokal dinonaktifkan secara default untuk melindungi RAM/perangkat. Gunakan Colab/GPU; bila perangkat cukup kuat, tambahkan --allow-small-cpu secara sadar.")
    print(f"Model={args.model} | device={device} | batch={args.batch} | imgsz={args.imgsz} | workers={args.workers}")
    model = YOLO(args.model)
    model.train(data=str(data_yaml), epochs=args.epochs, imgsz=args.imgsz,
                batch=args.batch, workers=args.workers, device=device,
                project=str(Path(__file__).resolve().parent / "runs"), name=args.name,
                exist_ok=True, cache=False, amp=(device != "cpu"), patience=10,
                pretrained=True, verbose=True)
    trainer = getattr(model, "trainer", None)
    best_from_trainer = getattr(trainer, "best", None)
    best_pt = Path(best_from_trainer) if best_from_trainer else (Path(__file__).resolve().parent / "runs" / args.name / "weights" / "best.pt")
    if not best_pt.is_file():
        raise RuntimeError(f"Weights terbaik tidak ditemukan: {best_pt}")
    trained = YOLO(str(best_pt))
    exported = Path(trained.export(format="onnx", imgsz=args.imgsz, opset=12,
                                   simplify=False, dynamic=False, half=False))
    output_dir = Path(args.output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    final_onnx = output_dir / f"{args.name}_best.onnx"
    shutil.copy2(exported, final_onnx)
    names = trained.names
    if isinstance(names, dict):
        class_names = [str(names[i]) for i in sorted(names)]
    else:
        class_names = [str(x) for x in names]
    (final_onnx.with_suffix(".classes.txt")).write_text("\n".join(class_names) + "\n", encoding="utf-8")
    print(f"ONNX siap: {final_onnx}")
    print("Urutan class ID (masukkan persis pada menu Model AI): " + ", ".join(class_names))
    print("Validasi model dengan data uji terpisah sebelum mengaktifkan detector dalam pipeline produksi.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
