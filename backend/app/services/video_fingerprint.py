"""Offline perceptual video fingerprinting for operator-reviewed duplicate candidates."""
from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path

import cv2
import numpy as np

from ..core.config import paths

FINGERPRINTS_PATH = paths.data / "intelligence" / "video_fingerprints.json"
_CACHE_LOCK = threading.RLock()


def _phash(frame) -> str:
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    resized = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA).astype(np.float32)
    dct = cv2.dct(resized)
    low = dct[:8, :8].copy()
    median = float(np.median(low.reshape(-1)[1:]))
    bits = (low >= median).reshape(-1)
    value = 0
    for bit in bits:
        value = (value << 1) | int(bool(bit))
    return f"{value:016x}"


def _hamming(left: str, right: str) -> int:
    return (int(left, 16) ^ int(right, 16)).bit_count()


def _sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def compute_video_fingerprint(path: str | Path, samples: int = 12) -> dict:
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(str(target))
    cap = cv2.VideoCapture(str(target))
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
        count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        duration = count / fps if fps > 0 and count > 0 else 0
        if duration <= 0:
            raise ValueError("Durasi video tidak terbaca.")
        hashes = []
        fractions = np.linspace(0.06, 0.94, max(4, min(24, int(samples))))
        for fraction in fractions:
            cap.set(cv2.CAP_PROP_POS_MSEC, duration * float(fraction) * 1000)
            ok, frame = cap.read()
            if ok and frame is not None:
                hashes.append(_phash(frame))
        if len(hashes) < 4:
            raise ValueError("Frame fingerprint tidak cukup.")
        stat = target.stat()
        content_sha256 = _sha256_file(target)
        return {"hashes": hashes, "duration_s": round(duration, 3), "width": int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
                "height": int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)), "size_bytes": stat.st_size,
                "mtime_ns": stat.st_mtime_ns, "content_sha256": content_sha256,
                "sample_count": len(hashes), "method": "opencv_dct_phash_8x8_plus_sha256"}
    finally:
        cap.release()


def _cache_read() -> dict:
    try:
        data = json.loads(FINGERPRINTS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def fingerprint_video(video_id: int, path: str | Path) -> dict:
    """Compute or reuse one fingerprint without racing other local scan requests."""
    FINGERPRINTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    target = Path(path).expanduser().resolve()
    with _CACHE_LOCK:
        stat = target.stat()
        cache = _cache_read()
        old = cache.get(str(video_id)) or {}
        if (old.get("size_bytes") == stat.st_size and old.get("mtime_ns") == stat.st_mtime_ns
                and old.get("hashes") and old.get("content_sha256")):
            return old
        result = compute_video_fingerprint(target)
        cache[str(video_id)] = result
        temp = FINGERPRINTS_PATH.with_suffix(".tmp")
        temp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, FINGERPRINTS_PATH)
        return result


def compare_fingerprints(left: dict, right: dict) -> dict:
    left_digest = str(left.get("content_sha256") or "").casefold()
    right_digest = str(right.get("content_sha256") or "").casefold()
    if left_digest and right_digest and left_digest == right_digest:
        return {"candidate": True, "exact_match": True, "classification": "confirmed_duplicate",
                "match_ratio": 1.0, "duration_similarity": 1.0, "level": "exact_content_match",
                "auto_deduplicate": False, "reason": "SHA-256 seluruh berkas identik; konten file terkonfirmasi sama.",
                "method": "sha256_exact_file_match"}
    a, b = left.get("hashes") or [], right.get("hashes") or []
    if len(a) < 4 or len(b) < 4:
        return {"candidate": False, "exact_match": False, "classification": "no_match",
                "match_ratio": 0.0, "reason": "Fingerprint tidak cukup."}

    # Evaluate both directions so a short trimmed excerpt can match a longer
    # source: every frame in the excerpt may exist in the full recording even
    # when only a small fraction of the longer file overlaps.
    distances_ab = [min(_hamming(x, y) for y in b) for x in a]
    distances_ba = [min(_hamming(x, y) for y in a) for x in b]
    ratio_ab = sum(distance <= 8 for distance in distances_ab) / max(1, len(distances_ab))
    ratio_ba = sum(distance <= 8 for distance in distances_ba) / max(1, len(distances_ba))
    duration_a, duration_b = float(left.get("duration_s") or 0), float(right.get("duration_s") or 0)
    duration_ratio = min(duration_a, duration_b) / max(duration_a, duration_b, 1e-6)
    # A high one-way coverage is useful evidence for a trimmed/re-uploaded
    # excerpt. The result remains a review candidate, never an automatic delete.
    ratio = max(ratio_ab, ratio_ba)
    mean_distance = min(float(np.mean(distances_ab)), float(np.mean(distances_ba)))
    candidate = ratio >= 0.72 and (duration_ratio >= 0.12 or ratio >= 0.90)
    return {"candidate": candidate, "exact_match": False,
            "classification": "possible_duplicate_review" if candidate else "no_match",
            "match_ratio": round(ratio, 3),
            "coverage_left_to_right": round(ratio_ab, 3),
            "coverage_right_to_left": round(ratio_ba, 3),
            "mean_hamming_distance": round(mean_distance, 2),
            "duration_similarity": round(duration_ratio, 3),
            "level": "high_visual_similarity_review" if candidate else "no_strong_visual_match",
            "auto_deduplicate": False,
            "needs_review": bool(candidate),
            "reason": "Kemiripan frame pHash; cocok sebagai kandidat unggah ulang atau potongan video dan wajib diverifikasi operator." if candidate
                      else "Tidak ditemukan kemiripan frame yang cukup pada sampel.",
            "method": "bidirectional_multi_frame_perceptual_hash_operator_review"}
