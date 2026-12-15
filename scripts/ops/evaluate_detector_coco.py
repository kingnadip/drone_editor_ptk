#!/usr/bin/env python3
"""Evaluate installed DVP detectors on a local COCO-format labeled dataset.

Use independent videos for train/validation/test splits. Do not split adjacent
frames from the same recording across those sets; that leaks scene identity.
This script reports mAP50, mAP75 and mAP50:95 without pycocotools.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from pathlib import Path

import cv2

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def iou_xyxy(a, b):
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    return inter / max(1e-12, area_a + area_b - inter)


def average_precision(gt_by_image, predictions, threshold):
    total_gt = sum(len(items) for items in gt_by_image.values())
    if total_gt == 0:
        return None
    matched = defaultdict(set)
    predictions = sorted(predictions, key=lambda item: item["score"], reverse=True)
    tp, fp = [], []
    for prediction in predictions:
        image_id = prediction["image_id"]
        candidates = gt_by_image.get(image_id, [])
        best_index, best_iou = None, 0.0
        for index, target in enumerate(candidates):
            if index in matched[image_id]:
                continue
            overlap = iou_xyxy(prediction["box"], target)
            if overlap > best_iou:
                best_index, best_iou = index, overlap
        if best_index is not None and best_iou >= threshold:
            matched[image_id].add(best_index)
            tp.append(1.0)
            fp.append(0.0)
        else:
            tp.append(0.0)
            fp.append(1.0)
    if not tp:
        return 0.0
    import numpy as np
    tp_cum = np.cumsum(tp)
    fp_cum = np.cumsum(fp)
    recall = tp_cum / max(1, total_gt)
    precision = tp_cum / np.maximum(1e-12, tp_cum + fp_cum)
    # COCO-style 101-point interpolated AP.
    samples = np.linspace(0.0, 1.0, 101)
    interpolated = [float(np.max(precision[recall >= r])) if np.any(recall >= r) else 0.0 for r in samples]
    return float(np.mean(interpolated))


def evaluate_model(model_id, detector, annotation, image_root, image_limit=0, class_filter=None):
    images = list(annotation.get("images") or [])
    if image_limit > 0:
        images = images[:image_limit]
    image_ids = {row["id"] for row in images}
    category_name = {row["id"]: str(row["name"]).strip().casefold() for row in annotation.get("categories", [])}
    gt_by_class = defaultdict(lambda: defaultdict(list))
    for row in annotation.get("annotations", []):
        if row.get("image_id") not in image_ids or int(row.get("iscrowd", 0)):
            continue
        name = category_name.get(row.get("category_id"))
        if not name or (class_filter and name not in class_filter):
            continue
        x, y, w, h = [float(v) for v in row.get("bbox", [0, 0, 0, 0])]
        if w <= 0 or h <= 0:
            continue
        gt_by_class[name][row["image_id"]].append([x, y, x + w, y + h])

    pred_by_class = defaultdict(list)
    processed, missing = 0, 0
    started = time.time()
    class_names = getattr(detector, "class_names", {}) or {}
    for index, image_info in enumerate(images, 1):
        image_path = image_root / image_info["file_name"]
        frame = cv2.imread(str(image_path), cv2.IMREAD_COLOR)
        if frame is None:
            missing += 1
            continue
        height, width = frame.shape[:2]
        for row in detector.detect_regions(frame):
            label = str(row.get("label") or class_names.get(int(row.get("class_id", -1)), "")).strip().casefold()
            if not label or (class_filter and label not in class_filter):
                continue
            box = row.get("box") or []
            if len(box) != 4:
                continue
            x1, y1, x2, y2 = [float(v) for v in box]
            if max(abs(x1), abs(y1), abs(x2), abs(y2)) <= 1.5:
                x1, x2 = x1 * width, x2 * width
                y1, y2 = y1 * height, y2 * height
            if x2 <= x1 or y2 <= y1:
                continue
            pred_by_class[label].append({
                "image_id": image_info["id"],
                "score": float(row.get("confidence") or 0.0),
                "box": [x1, y1, x2, y2],
            })
        processed += 1
        if index % 50 == 0 or index == len(images):
            print(f"[{model_id}] {index}/{len(images)} images · {processed} decoded · {missing} missing", flush=True)

    classes = sorted(set(gt_by_class) | set(pred_by_class))
    thresholds = [round(0.50 + i * 0.05, 2) for i in range(10)]
    per_class = {}
    for name in classes:
        aps = [average_precision(gt_by_class[name], pred_by_class[name], threshold) for threshold in thresholds]
        valid = [value for value in aps if value is not None]
        if not valid:
            continue
        per_class[name] = {
            "ground_truth_count": sum(len(v) for v in gt_by_class[name].values()),
            "prediction_count": len(pred_by_class[name]),
            "AP50": aps[0], "AP75": aps[5], "AP50_95": float(sum(valid) / len(valid)),
        }
    class_aps = [row["AP50_95"] for row in per_class.values()]
    ap50s = [row["AP50"] for row in per_class.values()]
    ap75s = [row["AP75"] for row in per_class.values()]
    return {
        "model_id": model_id,
        "model_name": getattr(detector, "name", model_id),
        "runtime": getattr(detector, "runtime", None),
        "dataset_images_requested": len(images),
        "images_processed": processed,
        "images_missing": missing,
        "classes_evaluated": len(per_class),
        "mAP50": float(sum(ap50s) / len(ap50s)) if ap50s else None,
        "mAP75": float(sum(ap75s) / len(ap75s)) if ap75s else None,
        "mAP50_95": float(sum(class_aps) / len(class_aps)) if class_aps else None,
        "elapsed_seconds": round(time.time() - started, 2),
        "per_class": per_class,
        "limitations": [
            "This script evaluates only the selected local labeled dataset; COCO benchmark numbers are not transferred to drone footage.",
            "Use source-video-separated train/validation/test sets to avoid adjacent-frame leakage.",
            "The evaluator ignores crowd annotations and computes class-wise 101-point AP; use official COCO API for formal COCO submissions.",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--annotations", required=True, type=Path, help="COCO instances JSON")
    parser.add_argument("--images", required=True, type=Path, help="Folder containing COCO file_name paths")
    parser.add_argument("--model", choices=("rtdetrv4_s", "yolox_s", "both"), default="rtdetrv4_s")
    parser.add_argument("--limit", type=int, default=0, help="Optional image limit; 0 means all")
    parser.add_argument("--classes", default="", help="Optional comma-separated COCO class names")
    parser.add_argument("--output", type=Path, default=Path("detector-evaluation.json"))
    args = parser.parse_args()
    if not args.annotations.is_file() or not args.images.is_dir():
        parser.error("Annotations JSON and image folder must exist.")
    annotation = json.loads(args.annotations.read_text(encoding="utf-8"))
    class_filter = {x.strip().casefold() for x in args.classes.split(",") if x.strip()} or None

    from app.services import ai_service
    models = []
    if args.model in ("rtdetrv4_s", "both"):
        detector = ai_service.load_rtdetrv4_detector()
        if detector is None:
            raise SystemExit("RT-DETRv4-S belum terpasang. Jalankan start.bat dan tunggu bootstrap detector selesai.")
        models.append(("rtdetrv4_s", detector))
    if args.model in ("yolox_s", "both"):
        detector = ai_service.load_yolox_s_detector()
        if detector is None:
            raise SystemExit("RT-DETRv4-S primary/YOLOX-S fallback belum tersedia. Jalankan start.bat dan tunggu bootstrap detector selesai.")
        models.append(("yolox_s", detector))

    results = [evaluate_model(model_id, detector, annotation, args.images,
                              image_limit=max(0, args.limit), class_filter=class_filter)
               for model_id, detector in models]
    payload = {
        "dataset": str(args.annotations),
        "images_root": str(args.images),
        "generated_at_epoch": time.time(),
        "results": results,
        "comparison_note": "Compare only results produced on the same labeled images, image dimensions, class mapping, and evaluation settings.",
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    print(f"Saved: {args.output}")


if __name__ == "__main__":
    main()
