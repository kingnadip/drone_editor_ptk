"""Compute COCO mAP plus precision/recall for a YOLOX ONNX model on held-out test data."""
from __future__ import annotations
import argparse, json, sys
from pathlib import Path
import cv2

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", required=True, type=Path)
    ap.add_argument("--onnx", required=True, type=Path)
    ap.add_argument("--classes", required=True, type=Path)
    ap.add_argument("--output", required=True, type=Path)
    ap.add_argument("--confidence", type=float, default=0.001)
    args = ap.parse_args()
    try:
        from pycocotools.coco import COCO
        from pycocotools.cocoeval import COCOeval
        from app.services.ai_service import YoloOnnxDetector
    except Exception as exc:
        raise SystemExit(f"Dependensi evaluasi tidak tersedia: {exc}")
    classes = json.loads(args.classes.read_text(encoding="utf-8"))
    ann_path = args.dataset / "annotations" / "instances_test2017.json"
    if not ann_path.is_file():
        raise SystemExit("Test split independen tidak tersedia; evaluasi mAP tidak boleh memakai train.")
    coco_gt = COCO(str(ann_path))
    cat_ids = coco_gt.getCatIds()
    if not cat_ids:
        raise SystemExit("Test set tidak memiliki kategori anotasi.")
    detector = YoloOnnxDetector(str(args.onnx), use_cuda=False, conf=args.confidence,
                                input_size=640, class_names=classes, slice_small_objects=False,
                                runtime="opencv")
    predictions = []
    image_rows = coco_gt.loadImgs(coco_gt.getImgIds())
    for index, image in enumerate(image_rows, 1):
        path = args.dataset / "test2017" / image["file_name"]
        frame = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if frame is None:
            continue
        h, w = frame.shape[:2]
        for det in detector.detect_regions(frame):
            cid = int(det.get("class_id", -1))
            if cid < 0 or cid >= len(classes):
                continue
            x1, y1, x2, y2 = [float(v) for v in det["box"]]
            if max(abs(x1), abs(y1), abs(x2), abs(y2)) <= 1.5:
                x1, x2, y1, y2 = x1*w, x2*w, y1*h, y2*h
            bw, bh = max(0.0, x2-x1), max(0.0, y2-y1)
            if bw <= 0 or bh <= 0:
                continue
            predictions.append({"image_id": image["id"], "category_id": cid+1,
                                "bbox": [x1, y1, bw, bh], "score": float(det["confidence"])})
        if index % 50 == 0:
            print(f"Evaluated {index}/{len(image_rows)} test images", flush=True)
    if not predictions:
        raise SystemExit("Tidak ada prediksi pada test set; precision/recall tidak dapat dihitung.")
    result = coco_gt.loadRes(predictions)
    evaluator = COCOeval(coco_gt, result, "bbox")
    evaluator.evaluate(); evaluator.accumulate(); evaluator.summarize()
    precision = evaluator.eval.get("precision")
    recall = evaluator.eval.get("recall")
    # COCO tensor: [IoU, recall-threshold, category, area, maxDets]
    import numpy as np
    p50 = precision[0, :, :, 0, -1]
    r50 = recall[0, :, 0, -1]
    p_values = p50[p50 > -1]
    r_values = r50[r50 > -1]
    metrics = {
        "test_images": len(image_rows), "predictions": len(predictions),
        "precision_iou50_mean": float(np.mean(p_values)) if p_values.size else None,
        "recall_iou50_mean": float(np.mean(r_values)) if r_values.size else None,
        "mAP_50_95": float(evaluator.stats[0]), "mAP_50": float(evaluator.stats[1]),
        "mAP_75": float(evaluator.stats[2]),
        "per_class": {}, "note": "Held-out source-video test split; synthetic augmentation is train-only."
    }
    for cat_id, name in zip(cat_ids, classes):
        cat_index = cat_ids.index(cat_id)
        cp = precision[0, :, cat_index, 0, -1]
        cr = recall[0, cat_index, 0, -1]
        metrics["per_class"][name] = {
            "precision_iou50": float(np.mean(cp[cp > -1])) if np.any(cp > -1) else None,
            "recall_iou50": float(cr) if cr > -1 else None,
        }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    print(json.dumps(metrics, indent=2), flush=True)

if __name__ == "__main__":
    main()
