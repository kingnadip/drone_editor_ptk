#!/usr/bin/env python3
"""Train a temporal CNN-RNN drone-shot-quality model and export it to ONNX.

Only labelled VIDEO clips are used for temporal training. Still images remain
available for visual reference and the legacy 2-D classifier, but cannot teach
motion, scale trend, flight stability, or retreating-camera behaviour.

Manifest: data/models/shot_quality_dataset/index.jsonl
Labels: good / bad; bad reason is retained for audit and future multi-task training.
Output: shot_quality_temporal.onnx + metadata + checkpoint.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
SEQUENCE_LENGTH = 8
INPUT_SIZE = 224


def is_video_path(path: Path) -> bool:
    return path.suffix.lower() in {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".mts", ".webm", ".ts"}


def read_manifest(dataset_dir: Path):
    manifest = dataset_dir / "index.jsonl"
    rows = []
    if not manifest.is_file():
        return rows
    for line in manifest.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        path = Path(row.get("path", ""))
        if row.get("label") in {"good", "bad"} and path.is_file() and is_video_path(path):
            rows.append(row)
    return rows


def source_group(row: dict) -> str:
    return str(row.get("sha256") or row.get("id") or row.get("path"))


def grouped_split(rows, seed=42):
    """Split by source file, not by frame, to prevent temporal/data leakage."""
    rng = random.Random(seed)
    train, val = [], []
    for label in ("bad", "good"):
        groups: dict[str, list[dict]] = {}
        for row in rows:
            if row.get("label") == label:
                groups.setdefault(source_group(row), []).append(row)
        keys = list(groups)
        rng.shuffle(keys)
        if len(keys) < 10:
            raise ValueError(f"Perlu sedikitnya 10 video sumber per label; {label} baru {len(keys)}.")
        val_count = max(5, int(round(len(keys) * 0.20)))
        val_count = min(val_count, len(keys) - 5)
        val_keys, train_keys = set(keys[:val_count]), set(keys[val_count:])
        train.extend(row for key in train_keys for row in groups[key])
        val.extend(row for key in val_keys for row in groups[key])
    return train, val


def read_sequence(path: Path, sequence_length: int = SEQUENCE_LENGTH):
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise RuntimeError(f"Video tidak dapat dibuka: {path}")
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
    count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    duration = count / fps if fps > 0 and count > 0 else 0.0
    if duration <= 0:
        cap.release()
        raise RuntimeError(f"Durasi video tidak valid: {path}")
    # Avoid the very first and last frames: these often contain take-off/landing
    # or a truncated end card rather than representative flight footage.
    fractions = np.linspace(0.06, 0.94, sequence_length)
    frames = []
    for fraction in fractions:
        cap.set(cv2.CAP_PROP_POS_MSEC, float(duration * fraction) * 1000.0)
        ok, frame = cap.read()
        if not ok or frame is None:
            cap.release()
            raise RuntimeError(f"Gagal membaca frame pada {fraction:.2f}: {path}")
        frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        frame = cv2.resize(frame, (INPUT_SIZE, INPUT_SIZE), interpolation=cv2.INTER_AREA)
        frames.append(frame)
    cap.release()
    return np.stack(frames, axis=0)


class VideoSequenceDataset:
    def __init__(self, rows, training: bool, sequence_length: int = SEQUENCE_LENGTH):
        import torch
        from torch.utils.data import Dataset
        from torchvision.transforms import functional as TF

        class _Dataset(Dataset):
            def __init__(self, items):
                self.items = items
                self.training = training

            def __len__(self):
                return len(self.items)

            def __getitem__(self, index):
                row = self.items[index]
                path = Path(row["path"])
                raw = read_sequence(path, sequence_length)
                # All frames in one clip receive the SAME mild photometric change.
                # Independent frame augmentations would introduce artificial flicker.
                brightness = random.uniform(0.94, 1.06) if self.training else 1.0
                contrast = random.uniform(0.94, 1.06) if self.training else 1.0
                frames = []
                for frame in raw:
                    tensor = torch.from_numpy(frame.copy()).permute(2, 0, 1).float() / 255.0
                    if self.training:
                        tensor = TF.adjust_brightness(tensor, brightness)
                        tensor = TF.adjust_contrast(tensor, contrast)
                    mean = tensor.new_tensor([0.485, 0.456, 0.406]).view(3, 1, 1)
                    std = tensor.new_tensor([0.229, 0.224, 0.225]).view(3, 1, 1)
                    frames.append((tensor - mean) / std)
                clip = torch.stack(frames, dim=0)  # [T,C,H,W]
                label = 1 if row["label"] == "good" else 0
                return clip, torch.tensor(label, dtype=torch.long), source_group(row)
        self.dataset = _Dataset(rows)

    def __len__(self):
        return len(self.dataset)

    def __getitem__(self, index):
        return self.dataset[index]


def calculate_metrics(y_true: list[int], y_pred: list[int]) -> dict:
    tp = sum(1 for a, b in zip(y_true, y_pred) if a == 1 and b == 1)
    fp = sum(1 for a, b in zip(y_true, y_pred) if a == 0 and b == 1)
    fn = sum(1 for a, b in zip(y_true, y_pred) if a == 1 and b == 0)
    tn = sum(1 for a, b in zip(y_true, y_pred) if a == 0 and b == 0)
    precision = tp / max(1, tp + fp)
    recall = tp / max(1, tp + fn)
    f1 = 2 * precision * recall / max(1e-9, precision + recall)
    accuracy = (tp + tn) / max(1, len(y_true))
    return {"accuracy": accuracy, "precision_good": precision, "recall_good": recall,
            "f1_good": f1, "true_positive": tp, "false_positive": fp,
            "false_negative": fn, "true_negative": tn, "validation_clips": len(y_true)}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dataset-dir", default=str(ROOT / "data" / "models" / "shot_quality_dataset"))
    ap.add_argument("--output-dir", default=str(ROOT / "data" / "models"))
    ap.add_argument("--epochs", type=int, default=20)
    ap.add_argument("--batch-size", type=int, default=2)
    ap.add_argument("--device", choices=["auto", "cpu", "0"], default="auto")
    ap.add_argument("--allow-cpu", action="store_true")
    ap.add_argument("--architecture", choices=["cnn_gru", "lrcn_lstm", "convlstm", "cnn3d_gru", "cnn_transformer"], default="cnn_gru")
    ap.add_argument("--sequence-length", type=int, default=SEQUENCE_LENGTH)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--resume", action="store_true",
                    help="Lanjutkan dari checkpoint epoch terakhir yang cocok dengan dataset/arsitektur.")
    args = ap.parse_args()
    if not 4 <= args.epochs <= 50 or not 1 <= args.batch_size <= 8:
        ap.error("epochs harus 4..50 dan batch-size 1..8 untuk menjaga memori GPU")
    if not 4 <= args.sequence_length <= 16:
        ap.error("sequence-length harus 4..16")

    try:
        import torch
        from torch import nn
        from torch.utils.data import DataLoader
        from temporal_models import (ARCHITECTURE_LABELS, build_model, configure_finetuning)
    except ImportError as exc:
        ap.error(f"Dependensi temporal training belum terpasang. Detail: {exc}")

    dataset_dir = Path(args.dataset_dir).expanduser().resolve()
    rows = read_manifest(dataset_dir)
    manifest_path = dataset_dir / "index.jsonl"
    dataset_fingerprint = hashlib.sha256(
        manifest_path.read_bytes() if manifest_path.is_file() else b""
    ).hexdigest()
    output_dir = Path(args.output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    training_checkpoint_path = output_dir / "shot_quality_training_state.pt"
    progress_path = output_dir / "shot_quality_training_progress.json"

    def write_progress(payload):
        temporary = progress_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, progress_path)

    counts = Counter(row["label"] for row in rows)
    if min(counts.get("good", 0), counts.get("bad", 0)) < 10:
        ap.error(f"Minimal 10 video sumber per label. Saat ini good={counts.get('good', 0)}, bad={counts.get('bad', 0)}. Foto tidak dihitung untuk model temporal.")
    try:
        train_rows, val_rows = grouped_split(rows, args.seed)
    except ValueError as exc:
        ap.error(str(exc))

    device = "cuda" if (args.device == "0" or (args.device == "auto" and torch.cuda.is_available())) and torch.cuda.is_available() else "cpu"
    if device == "cpu" and not args.allow_cpu:
        ap.error("Training CPU sangat lambat untuk CNN temporal. Pilih GPU NVIDIA atau set --allow-cpu setelah mempertimbangkan waktu proses.")

    torch.manual_seed(args.seed)
    np.random.seed(args.seed)
    random.seed(args.seed)
    train_ds = VideoSequenceDataset(train_rows, True, args.sequence_length)
    val_ds = VideoSequenceDataset(val_rows, False, args.sequence_length)
    train_dl = DataLoader(train_ds, batch_size=args.batch_size, shuffle=True, num_workers=0,
                          pin_memory=(device == "cuda"), drop_last=False)
    val_dl = DataLoader(val_ds, batch_size=args.batch_size, shuffle=False, num_workers=0,
                        pin_memory=(device == "cuda"), drop_last=False)

    try:
        model = build_model(args.architecture, pretrained=True, sequence_length=args.sequence_length)
    except Exception as exc:
        ap.error(f"Backbone pretrained gagal dimuat. Pastikan internet tersedia untuk unduh bobot torchvision pertama kali. Detail: {exc}")
    trainable = configure_finetuning(model, train_last_blocks=3)
    model.to(device)

    class_counts = Counter(1 if row["label"] == "good" else 0 for row in train_rows)
    class_weights = torch.tensor([
        len(train_rows) / max(1, 2 * class_counts[0]),
        len(train_rows) / max(1, 2 * class_counts[1]),
    ], dtype=torch.float32, device=device)
    criterion = nn.CrossEntropyLoss(weight=class_weights)
    optimizer = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad],
                                  lr=1.2e-4, weight_decay=1e-4)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=args.epochs)
    best_f1, best_state, best_metrics, best_epoch, stale = -1.0, None, None, 0, 0
    start_epoch = 0
    if args.resume and training_checkpoint_path.is_file():
        checkpoint = torch.load(training_checkpoint_path, map_location=device, weights_only=False)
        compatible = (
            checkpoint.get("dataset_fingerprint") == dataset_fingerprint
            and checkpoint.get("architecture") == args.architecture
            and int(checkpoint.get("sequence_length") or 0) == args.sequence_length
            and int(checkpoint.get("batch_size") or 0) == args.batch_size
            and str(checkpoint.get("device") or args.device) == args.device
            and bool(checkpoint.get("allow_cpu")) == bool(args.allow_cpu)
        )
        if not compatible:
            raise RuntimeError(
                "Checkpoint training tidak cocok dengan dataset/arsitektur/sequence/batch saat ini. "
                "Sistem tidak akan diam-diam memulai training dari epoch 0."
            )
        model.load_state_dict(checkpoint["model_state_dict"])
        optimizer.load_state_dict(checkpoint["optimizer_state_dict"])
        if int(checkpoint.get("epochs") or 0) == args.epochs and checkpoint.get("scheduler_state_dict"):
            scheduler.load_state_dict(checkpoint["scheduler_state_dict"])
        best_f1 = float(checkpoint.get("best_f1", -1.0))
        best_state = checkpoint.get("best_state")
        best_metrics = checkpoint.get("best_metrics")
        best_epoch = int(checkpoint.get("best_epoch") or 0)
        stale = int(checkpoint.get("stale") or 0)
        start_epoch = min(args.epochs, max(0, int(checkpoint.get("completed_epoch") or 0)))
        if checkpoint.get("python_rng_state"):
            random.setstate(checkpoint["python_rng_state"])
        if checkpoint.get("numpy_rng_state") is not None:
            np.random.set_state(checkpoint["numpy_rng_state"])
        if checkpoint.get("torch_rng_state") is not None:
            torch.set_rng_state(checkpoint["torch_rng_state"].cpu())
        if device == "cuda" and checkpoint.get("cuda_rng_state"):
            torch.cuda.set_rng_state_all(checkpoint["cuda_rng_state"])
        print(f"RESUME CHECKPOINT: epoch {start_epoch}/{args.epochs}; best_epoch={best_epoch}; best_f1={best_f1:.4f}", flush=True)
    elif args.resume:
        print("RESUME CHECKPOINT: belum ada checkpoint; training dimulai dari epoch pertama.", flush=True)

    for epoch in range(start_epoch, args.epochs):
        model.train()
        running = 0.0
        for clips, labels, _groups in train_dl:
            clips, labels = clips.to(device, non_blocking=True), labels.to(device, non_blocking=True)
            optimizer.zero_grad(set_to_none=True)
            logits = model(clips)
            loss = criterion(logits, labels)
            loss.backward()
            torch.nn.utils.clip_grad_norm_([p for p in model.parameters() if p.requires_grad], 2.0)
            optimizer.step()
            running += float(loss.detach().cpu())
        scheduler.step()

        model.eval()
        y_true, y_pred = [], []
        with torch.no_grad():
            for clips, labels, _groups in val_dl:
                logits = model(clips.to(device, non_blocking=True))
                y_true.extend(labels.tolist())
                y_pred.extend(logits.argmax(dim=1).cpu().tolist())
        metrics = calculate_metrics(y_true, y_pred)
        avg_loss = running / max(1, len(train_dl))
        print(f"Epoch {epoch + 1}/{args.epochs} loss={avg_loss:.4f} val_acc={metrics['accuracy']:.3f} "
              f"precision_good={metrics['precision_good']:.3f} recall_good={metrics['recall_good']:.3f} "
              f"f1_good={metrics['f1_good']:.3f}", flush=True)
        if metrics["f1_good"] > best_f1:
            best_f1, stale = metrics["f1_good"], 0
            best_epoch = epoch + 1
            best_metrics = {**metrics, "best_epoch": best_epoch, "loss": avg_loss}
            best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
        else:
            stale += 1

        checkpoint_payload = {
            "checkpoint_schema": 1, "architecture": args.architecture,
            "sequence_length": args.sequence_length, "batch_size": args.batch_size,
            "epochs": args.epochs, "device": args.device, "allow_cpu": bool(args.allow_cpu),
            "dataset_fingerprint": dataset_fingerprint,
            "completed_epoch": epoch + 1,
            "model_state_dict": {k: v.detach().cpu().clone() for k, v in model.state_dict().items()},
            "optimizer_state_dict": optimizer.state_dict(),
            "scheduler_state_dict": scheduler.state_dict(),
            "best_f1": best_f1, "best_state": best_state, "best_metrics": best_metrics,
            "best_epoch": best_epoch, "stale": stale,
            "python_rng_state": random.getstate(), "numpy_rng_state": np.random.get_state(),
            "torch_rng_state": torch.get_rng_state(),
            "cuda_rng_state": torch.cuda.get_rng_state_all() if device == "cuda" else None,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        temp_checkpoint = training_checkpoint_path.with_suffix(".pt.tmp")
        torch.save(checkpoint_payload, temp_checkpoint)
        os.replace(temp_checkpoint, training_checkpoint_path)
        write_progress({
            "status": "training", "completed_epoch": epoch + 1, "total_epochs": args.epochs,
            "best_epoch": best_epoch, "best_f1": best_f1, "best_metrics": best_metrics,
            "architecture": args.architecture, "sequence_length": args.sequence_length,
            "batch_size": args.batch_size, "dataset_fingerprint": dataset_fingerprint,
            "checkpoint_path": str(training_checkpoint_path),
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })
        if stale >= 5:
            print("Early stopping: metrik validasi tidak membaik.", flush=True)
            break

    if best_state is None:
        raise RuntimeError("Training tidak menghasilkan checkpoint terbaik.")
    model.load_state_dict(best_state)
    model.eval().to("cpu")

    final_path = output_dir / "shot_quality_temporal.onnx"
    temp_path = output_dir / "shot_quality_temporal.tmp.onnx"

    class ExportModel(nn.Module):
        def __init__(self, base):
            super().__init__()
            self.base = base
        def forward(self, clips):
            return torch.softmax(self.base(clips), dim=1)

    export_model = ExportModel(model).eval()
    dummy = torch.zeros((1, args.sequence_length, 3, INPUT_SIZE, INPUT_SIZE), dtype=torch.float32)
    # Prefer the modern torch.export-based exporter. Recurrent/ConvLSTM graphs can
    # still hit operator gaps depending on the installed torch/onnxscript versions,
    # so fall back to the legacy exporter only when the modern path cannot capture.
    export_method = "dynamo"
    try:
        torch.onnx.export(
            export_model, dummy, str(temp_path), input_names=["clips"], output_names=["probabilities"],
            opset_version=17, do_constant_folding=True, dynamo=True,
        )
    except Exception as modern_exc:  # noqa: BLE001
        temp_path.unlink(missing_ok=True)
        export_method = "legacy_fallback"
        print(f"Exporter dynamo tidak dapat mengonversi arsitektur ini ({modern_exc}); mencoba fallback legacy.", flush=True)
        torch.onnx.export(
            export_model, dummy, str(temp_path), input_names=["clips"], output_names=["probabilities"],
            opset_version=17, do_constant_folding=True,
            dynamic_axes={"clips": {0: "batch"}, "probabilities": {0: "batch"}},
            dynamo=False,
        )
    if not temp_path.is_file() or temp_path.stat().st_size < 100_000:
        temp_path.unlink(missing_ok=True)
        raise RuntimeError("Ekspor ONNX tidak menghasilkan file temporal yang valid.")
    try:
        import onnx
        graph = onnx.load(str(temp_path))
        onnx.checker.check_model(graph)
        del graph
    except ImportError as exc:
        temp_path.unlink(missing_ok=True)
        raise RuntimeError("Paket onnx wajib dipasang untuk memvalidasi hasil ekspor.") from exc
    temp_path.replace(final_path)

    val_counts = Counter(row["label"] for row in val_rows)
    source_counts = Counter(row["label"] for row in rows)
    auto_cut_ready = (
        val_counts.get("good", 0) >= 5 and val_counts.get("bad", 0) >= 5
        and best_metrics["precision_good"] >= 0.85
        and best_metrics["recall_good"] >= 0.70
        and best_metrics["f1_good"] >= 0.78
    )
    meta = {
        "model": "MobileNetV3-Small + temporal head",
        "architecture": args.architecture,
        "onnx_exporter": export_method,
        "architecture_label": ARCHITECTURE_LABELS[args.architecture],
        "pretrained": "MobileNet_V3_Small_Weights.DEFAULT (ImageNet)",
        "task": "temporal_drone_shot_quality",
        "classes": ["bad", "good"],
        "input_layout": "B,T,C,H,W",
        "input_size": INPUT_SIZE,
        "sequence_length": args.sequence_length,
        "normalization": {"mean": [0.485, 0.456, 0.406], "std": [0.229, 0.224, 0.225]},
        "sample_positions": [round(float(x), 4) for x in np.linspace(0.06, 0.94, args.sequence_length)],
        "trained_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "dataset_sources": len(rows),
        "source_counts": {"good": source_counts.get("good", 0), "bad": source_counts.get("bad", 0)},
        "validation_source_counts": {"good": val_counts.get("good", 0), "bad": val_counts.get("bad", 0)},
        "trainable_parameter_tensors": len(trainable),
        "validation": {k: round(float(v), 4) if isinstance(v, (float, int)) else v for k, v in best_metrics.items()},
        "auto_cut_ready": bool(auto_cut_ready),
        "auto_cut_gate": {"min_validation_sources_per_class": 5, "min_precision_good": 0.85,
                          "min_recall_good": 0.70, "min_f1_good": 0.78},
        "inference": {"requires_onnxruntime": True, "preferred_providers": ["CUDAExecutionProvider", "DmlExecutionProvider", "CPUExecutionProvider"]},
        "training_note": "Image examples are excluded from temporal training; only independent video sources are used.",
    }
    (output_dir / "shot_quality_temporal.meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    torch.save({"state_dict": best_state, "metadata": meta}, output_dir / "shot_quality_temporal_checkpoint.pt")
    write_progress({
        "status": "completed", "completed_epoch": int(start_epoch if start_epoch >= args.epochs else (epoch + 1)),
        "total_epochs": args.epochs, "best_epoch": best_epoch, "best_f1": best_f1,
        "best_metrics": best_metrics, "architecture": args.architecture,
        "sequence_length": args.sequence_length, "batch_size": args.batch_size,
        "dataset_fingerprint": dataset_fingerprint, "checkpoint_path": str(training_checkpoint_path),
        "model_path": str(final_path), "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    })
    print(f"Model ONNX temporal siap: {final_path}", flush=True)
    print(f"Arsitektur: {ARCHITECTURE_LABELS[args.architecture]} | sequence={args.sequence_length} frame", flush=True)
    print(f"Dataset video: {len(rows)} | good={source_counts.get('good', 0)} | bad={source_counts.get('bad', 0)}", flush=True)
    print("AUTO-CUT READY=" + ("YES" if auto_cut_ready else "NO - review only; validation gate belum terpenuhi"), flush=True)
    print("Validasi ulang pada hari/penerbangan yang tidak ikut training tetap diwajibkan.", flush=True)


if __name__ == "__main__":
    main()
