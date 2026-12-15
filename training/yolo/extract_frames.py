#!/usr/bin/env python3
"""Prepare a compact YOLO image dataset from manually supplied drone photos/videos.

This extracts/copies images only. It does NOT invent bounding-box labels: annotate
objects with CVAT, Label Studio, or another YOLO-compatible annotation tool first.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from pathlib import Path

import cv2

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".mts", ".webm", ".ts"}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_split(path: Path) -> str:
    # Split by source file, not by frame, to reduce train/validation leakage.
    bucket = int(hashlib.sha1(str(path.resolve()).encode("utf-8")).hexdigest()[:8], 16) % 100
    return "val" if bucket < 20 else "train"


def extract_video(path: Path, out_dir: Path, split: str, interval: float, max_frames: int) -> int:
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        print(f"[SKIP] Video tidak dapat dibuka: {path}")
        return 0
    fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
    frame_count = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0
    duration = frame_count / fps if fps > 0 and frame_count > 0 else 0.0
    step = max(1, int(round((fps if fps > 0 else 25.0) * interval)))
    prefix = sha256_file(path)[:12]
    saved, frame_index = 0, 0
    while saved < max_frames:
        cap.set(cv2.CAP_PROP_POS_FRAMES, frame_index)
        ok, frame = cap.read()
        if not ok:
            break
        name = f"{prefix}_{frame_index:09d}.jpg"
        if cv2.imwrite(str(out_dir / name), frame, [cv2.IMWRITE_JPEG_QUALITY, 92]):
            saved += 1
        frame_index += step
        if duration and frame_index / max(fps, 1.0) > duration:
            break
    cap.release()
    print(f"[VIDEO] {path.name}: {saved} frame -> {split}")
    return saved


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", required=True, help="Folder foto/video drone yang Anda miliki/diizinkan")
    parser.add_argument("--output-dir", default=str(Path(__file__).resolve().parent / "dataset"))
    parser.add_argument("--interval-seconds", type=float, default=2.0)
    parser.add_argument("--max-frames-per-video", type=int, default=300)
    args = parser.parse_args()
    if args.interval_seconds <= 0 or args.max_frames_per_video < 1:
        parser.error("interval-seconds harus > 0 dan max-frames-per-video minimal 1")
    source = Path(args.input_dir).expanduser().resolve()
    output = Path(args.output_dir).expanduser().resolve()
    if not source.is_dir():
        parser.error(f"Folder input tidak ditemukan: {source}")
    files = sorted(p for p in source.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_EXTS | VIDEO_EXTS)
    if not files:
        parser.error("Tidak ada foto/video yang didukung pada folder input.")

    assignments = {p: source_split(p) for p in files}
    if len(files) >= 2 and len({assignments[p] for p in files}) == 1:
        assignments[files[-1]] = "val" if assignments[files[0]] == "train" else "train"
    for split in ("train", "val"):
        (output / "images" / split).mkdir(parents=True, exist_ok=True)
        (output / "labels" / split).mkdir(parents=True, exist_ok=True)

    seen: set[str] = set()
    copied, extracted, skipped = 0, 0, 0
    for path in files:
        split = assignments[path]
        target_dir = output / "images" / split
        if path.suffix.lower() in IMAGE_EXTS:
            digest = sha256_file(path)
            if digest in seen:
                skipped += 1
                continue
            seen.add(digest)
            target = target_dir / f"{digest[:12]}{path.suffix.lower()}"
            if not target.exists():
                shutil.copy2(path, target)
            copied += 1
        else:
            count = extract_video(path, target_dir, split, args.interval_seconds, args.max_frames_per_video)
            extracted += count
            skipped += int(count == 0)

    train_images = sorted((output / "images" / "train").glob("*"))
    val_images = sorted((output / "images" / "val").glob("*"))
    fallback_split = False
    if not val_images and len(train_images) >= 2:
        # Single-source input still needs a validation folder. This fallback is
        # weaker than source-level splitting and is explicitly reported.
        fallback_split = True
        count = max(1, int(round(len(train_images) * 0.2)))
        for image in train_images[-count:]:
            shutil.move(str(image), str(output / "images" / "val" / image.name))
    summary = {"sources": len(files), "photos_copied": copied, "video_frames_extracted": extracted,
               "skipped": skipped, "validation_split_fallback": fallback_split,
               "note": "Foto/video belum memiliki bounding box. Anotasi YOLO harus dibuat sebelum training. Jika satu sumber saja digunakan, validation split berasal dari sumber yang sama dan bukan pengujian independen."}
    (output / "preparation_summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    print("Langkah berikutnya: anotasi images/train dan images/val; simpan label .txt pada folder labels yang cocok.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
