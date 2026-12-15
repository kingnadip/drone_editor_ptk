"""Seleksi momen terbaik dan alokasi durasi video hasil (15–60 detik, kelipatan 5).

Skema platform: SATU video sumber menghasilkan SATU video hasil. Durasi target
(15–60 dtk, kelipatan 5) berlaku untuk setiap video hasil, yaitu total potongan yang diambil
dari video sumber tersebut. Setiap potongan mendapat alokasi proporsional menurut
bobot kepentingan titik, relevansi (aktivitas/kepadatan), kualitas visual, dan
keterwakilan titik yang terekam. Pengisi durasi hanya boleh memakai interval yang telah
lolos quality gate AI; footage yang belum dinilai atau ditolak tidak dipakai sebagai fallback.
"""
from __future__ import annotations

import math

import numpy as np

from ..core.templates_config import point_map

EPS = 1e-6


def candidate_score(c: dict) -> float:
    """Area-first editorial score; clear target, sharpness and smooth camera win.

    Object/activity density (cars or people) is deliberately a minor term. A
    template-bound transport area must have affirmative visual evidence; unknown,
    weak, wrong-area or offline evidence stays review-only. Heavy obstruction,
    blur, stutter and take-off remain hard quality gates.
    """
    f = c.get("features") or {}
    frame_audit = f.get("frame_quality_audit") or c.get("frame_quality_audit")
    if not isinstance(frame_audit, dict) or frame_audit.get("auto_cut_passed") is not True:
        return -1.0
    area_state_initial = str(f.get("area_validation") or "")
    fit_state_initial = str((f.get("target_scene_fit") or {}).get("state") or "")
    # SQLite returns INTEGER 1 for verified, not the Python singleton True.
    # Normalize truthiness so an explicit operator approval really opens the
    # area-only review gate (while technical/frame hard gates remain enforced).
    manual_area_approved = bool(
        bool(c.get("verified"))
        and area_state_initial in {"needs_operator_review", "pending_operator_review", "pending_local_vision",
                                   "no_scene_model_evidence", "not_evaluated"}
        and (f.get("eligible") is not False or f.get("area_gate_blocked") is True)
        and fit_state_initial not in {"rejected_wrong_area"}
    )
    if ((f.get("eligible") is False or f.get("auto_select_eligible") is False
         or f.get("requires_operator_review") is True) and not manual_area_approved):
        return -1.0
    blocking_flags = {str(x).upper() for x in (f.get("quality_flags") or [])} - {"AREA_NOT_VERIFIED"}
    blocking_reasons = {str(x).strip().upper().replace("-", "_").replace(" ", "_")
                        for x in (f.get("rejection_reasons") or [])}
    hard_motion_reasons = {
        "UNSTABLE_CAMERA", "STUTTER", "CAMERA_RETREATING",
        "TAKEOFF_OR_SETTLING", "FRAME_STUTTER", "DRONE_STATIONARY_3S",
    }
    if blocking_flags or blocking_reasons.intersection(hard_motion_reasons):
        return -1.0
    # Older analysis versions sometimes persisted the numeric evidence but not
    # the corresponding quality flag. Re-apply the same conservative gate here.
    try:
        if float(f.get("unstable_fraction") or 0.0) > 0.20:
            return -1.0
        if float(f.get("severe_stutter_fraction") or 0.0) > 0.10:
            return -1.0
        if float(f.get("stutter_fraction") or 0.0) > 0.10:
            return -1.0
        stability = c.get("stability_score")
        if stability is not None:
            stability = float(stability)
            stability = stability / 100.0 if stability > 1.0 else stability
            if stability < 0.30:
                return -1.0
    except (TypeError, ValueError, OverflowError):
        return -1.0
    if f.get("retreating_motion_detected") or (f.get("camera_scale") or {}).get("retreating"):
        return -1.0
    if f.get("framing_validation") == "rejected":
        return -1.0
    trained = f.get("trained_shot_quality") or {}
    # Model temporal yang belum tervalidasi hanya catatan review; ia tidak boleh
    # mengosongkan seluruh timeline. Hard reject hanya berlaku untuk model yang
    # sudah lolos auto_cut_ready dan secara eksplisit menolak klip.
    trained_ready = bool(trained.get("available") and trained.get("auto_cut_ready"))
    if trained_ready and trained.get("status") == "rejected":
        return -1.0
    has_area_target = bool(c.get("target_cues") or c.get("template_area_required") or c.get("point_code"))
    area_state = str(f.get("area_validation") or "")
    target_fit = f.get("target_scene_fit") or {}
    target_fit_state = str(target_fit.get("state") or "")
    fit_value = target_fit.get("score")
    try:
        fit_value = max(0.0, min(1.0, float(fit_value))) if fit_value is not None else None
    except (TypeError, ValueError, OverflowError):
        fit_value = None
    area_match = float(f.get("area_match_score") or 0.0)
    if has_area_target and (area_state == "rejected_wrong_area" or target_fit_state == "rejected_wrong_area"):
        return -1.0
    if has_area_target and (f.get("target_scene_mismatch") is True
                            or f.get("target_too_small_or_far") is True
                            or f.get("wrong_monitoring_area") is True):
        return -1.0
    area_confirmed = (area_state == "matched_by_local_vision"
                      or (target_fit_state == "matched_by_pretrained_scene" and fit_value is not None and fit_value >= 0.58)
                      or (area_state == "matched_by_detector_temporal"
                          and target_fit_state == "matched_by_detector_temporal"
                          and target_fit.get("detector_temporal_context_confirmed") is True
                          and fit_value is not None and fit_value >= 0.62))
    if has_area_target and not area_confirmed and not manual_area_approved:
        return -1.0  # unverified area stays review-only until the operator explicitly approves it
    if has_area_target and manual_area_approved:
        area_confirmed = True
    # For template-bound surveillance, absence of target evidence is not neutral.
    # It receives a strong ranking penalty so a sharp mountain/tree-only view cannot
    # win over road, vehicle, gate, parking, terminal, station or loading footage.
    area_uncertain_penalty = 0.0
    if has_area_target:
        if area_state == "matched_by_local_vision":
            area_match = max(area_match, fit_value or 0.70)
        elif fit_value is not None:
            area_match = max(area_match, fit_value)
            if fit_value >= 0.58 and target_fit_state == "matched_by_pretrained_scene":
                area_uncertain_penalty = 0.0  # pretrained ImageNet + target-object evidence crossed the template gate
            elif fit_value >= 0.62 and target_fit_state == "matched_by_detector_temporal" and area_confirmed:
                area_uncertain_penalty = 0.0  # repeated required object groups + temporal tracking crossed the stricter fallback gate
            elif fit_value >= 0.25:
                # Weak area evidence remains visible for review, but may not enter an
                # automatic final montage just because its sharpness score is high.
                area_uncertain_penalty = 0.45 if not c.get("verified") else 0.12
            else:
                area_uncertain_penalty = 0.45 if not c.get("verified") else 0.16
        else:
            # No MobileNet/YOLO scene evidence available: keep manual review possible,
            # but don't automatically promote generic scenery into the final output.
            area_match = max(area_match, 0.05)
            area_uncertain_penalty = 0.45 if not c.get("verified") else 0.16
    q = max(0.0, min(1.0, float(c.get("quality_score") or 0.0)))
    # Relevance score includes motion/activity and therefore remains low-weight.
    activity_relevance = max(0.0, min(1.0, float(c.get("relevance_score") or 0.0)))
    conf = max(0.0, min(1.0, float(c.get("confidence") or 0.3)))
    if not has_area_target:
        area_match = max(area_match, float(c.get("location_similarity_score") or 0.5))
    smooth = max(0.0, min(1.0, float(c.get("motion_smoothness_score") or 0.5)))
    continuity = max(0.0, min(1.0, float(c.get("temporal_continuity_score") or 0.5)))
    # Editorial priority: target-area fit, technical quality and temporal continuity
    # dominate. Vehicle/person activity remains deliberately minor.
    s = (0.32 * q + 0.35 * area_match + 0.15 * smooth + 0.10 * continuity
         + 0.06 * conf + 0.02 * activity_relevance)
    if c.get("verified"):
        s += 0.04
    blur = max(0.0, float(f.get("blur_fraction") or 0))
    obstruction = max(0.0, float(f.get("obstruction_fraction") or 0))
    stutter = max(0.0, float(f.get("stutter_fraction") or 0))
    takeoff = max(0.0, float(f.get("takeoff_fraction") or 0))
    raw_view_quality = (f.get("semantic_review") or {}).get("view_quality")
    try:
        view_quality = 1.0 if raw_view_quality is None else max(0.0, min(1.0, float(raw_view_quality)))
    except (TypeError, ValueError, OverflowError):
        view_quality = 1.0
    if blur > 0.0 or obstruction >= 0.18 or stutter > 0.10 or takeoff >= 0.20 or view_quality < 0.38:
        return -1.0
    trained_bonus = 0.0
    if trained_ready and trained.get("status") == "accepted":
        trained_bonus = 0.10 * max(0.0, min(1.0, float(trained.get("good_probability") or 0.0)))
    visual = f.get("pretrained_visual") or {}
    visual_bonus = 0.025 * max(0.0, min(1.0, float(visual.get("score") or 0.0))) if visual.get("model") else 0.0
    return (s + trained_bonus + visual_bonus - area_uncertain_penalty
            - 0.80 * blur - 1.55 * obstruction - 0.60 * stutter - 0.90 * takeoff)


def _hist(c: dict):
    h = (c.get("features") or {}).get("hist")
    if not h:
        return None
    v = np.asarray(h, float)
    n = np.linalg.norm(v)
    return v / n if n > 0 else None


def is_duplicate(a: dict, b: dict, sim_threshold: float = 0.985) -> bool:
    source_a, source_b = a.get("video_id"), b.get("video_id")
    same_source = (source_a is not None and source_b is not None
                   and str(source_a) == str(source_b))
    if same_source:
        overlap = min(float(a.get("end") or 0), float(b.get("end") or 0)) - max(
            float(a.get("start") or 0), float(b.get("start") or 0))
        if overlap > 0.001:
            return True
    same_direction = bool(a.get("direction") and b.get("direction")
                          and str(a.get("direction")) == str(b.get("direction")))
    same_slot = bool(a.get("point_code") and b.get("point_code")
                     and str(a.get("point_code")) == str(b.get("point_code"))
                     and a.get("direction") == b.get("direction"))
    # Fail closed for adjacent fragments from the same physical monitoring source.
    # Histogram extraction can be absent on CPU fallback; missing histograms must
    # not let a one-second boundary slip into the final timeline.
    if same_source and same_slot:
        try:
            a0, a1 = float(a.get("start") or 0), float(a.get("end") or 0)
            b0, b1 = float(b.get("start") or 0), float(b.get("end") or 0)
            gap = max(0.0, max(a0, b0) - min(a1, b1))
            if gap < 5.0:
                return True
        except (TypeError, ValueError):
            pass
    ha, hb = _hist(a), _hist(b)
    if ha is not None and hb is not None:
        similarity = float(ha @ hb)
        if same_slot and similarity > sim_threshold:
            return True
        # Consecutive fragments from the same source and camera direction are
        # one editorial shot when both the visual histogram and timing agree.
        # Do not require an identical template point code: the parser may split
        # one physical camera view across neighbouring point labels.
        try:
            left_end, right_start = float(a.get("end") or 0), float(b.get("start") or 0)
            right_end, left_start = float(b.get("end") or 0), float(a.get("start") or 0)
            gap = max(0.0, max(left_start, right_start) - min(left_end, right_end))
            same_camera_identity = same_slot or same_direction
            if same_source and same_camera_identity and gap < 5.0 and similarity >= 0.96:
                return True
        except (TypeError, ValueError):
            pass
    fa, fb = a.get("features") or {}, b.get("features") or {}
    va, vb = fa.get("pretrained_visual_signature"), fb.get("pretrained_visual_signature")
    if va and vb and same_slot:
        av, bv = np.asarray(va, dtype=float), np.asarray(vb, dtype=float)
        if av.shape == bv.shape and av.size:
            denom = float(np.linalg.norm(av) * np.linalg.norm(bv))
            if denom > 0 and float(av @ bv / denom) >= 0.997:
                return True
    return False


def source_gap_too_small(a: dict, b: dict, minimum_seconds: float = 5.0) -> bool:
    """True when two clips from the same source overlap or are too close in source time."""
    source_a, source_b = a.get("video_id"), b.get("video_id")
    if source_a is None or source_b is None or str(source_a) != str(source_b):
        return False
    try:
        a0, a1 = float(a.get("start") or 0), float(a.get("end") or 0)
        b0, b1 = float(b.get("start") or 0), float(b.get("end") or 0)
    except (TypeError, ValueError, OverflowError):
        # Invalid timing is unsafe for a final timeline.
        return True
    if a1 <= a0 or b1 <= b0:
        return True
    gap = max(0.0, max(a0, b0) - min(a1, b1))
    return gap < max(0.0, float(minimum_seconds))


def water_fill(budget: float, weights: list[float], mins: list[float], caps: list[float]) -> list[float]:
    """Bagi ``budget`` proporsional ``weights`` dengan batas bawah dan batas atas."""
    n = len(weights)
    alloc = [0.0] * n
    active = [i for i in range(n) if caps[i] > EPS]
    # pastikan batas minimum bila anggaran cukup
    need_min = sum(min(mins[i], caps[i]) for i in active)
    if need_min > budget + EPS:
        # anggaran tidak cukup untuk semua minimum: utamakan bobot tertinggi
        order = sorted(active, key=lambda i: -weights[i])
        rem = budget
        for i in order:
            a = min(mins[i], caps[i], rem)
            if a >= min(mins[i], caps[i]) - EPS:
                alloc[i] = a
                rem -= a
        return alloc
    for i in active:
        alloc[i] = min(mins[i], caps[i])
    rem = budget - sum(alloc)
    free = [i for i in active if alloc[i] < caps[i] - EPS]
    while rem > EPS and free:
        wsum = sum(weights[i] for i in free) or len(free)
        give = {i: rem * (weights[i] / wsum if wsum else 1 / len(free)) for i in free}
        rem = 0.0
        nxt = []
        for i in free:
            room = caps[i] - alloc[i]
            g = give[i]
            if g >= room - EPS:
                alloc[i] = caps[i]
                rem += g - room
            else:
                alloc[i] += g
                nxt.append(i)
        free = nxt
    return alloc


def _sub_window(c: dict, length: float) -> tuple[float, float]:
    span = c["end"] - c["start"]
    if length >= span - EPS:
        return c["start"], c["end"]
    mid = c["start"] + span / 2
    a = max(c["start"], mid - length / 2)
    return round(a, 3), round(a + length, 3)


def build_slots(template: dict, route: dict, trip_mode: str, include_home: bool) -> list[dict]:
    pmap = point_map(template)
    slots = []
    seqs = [("outbound", route["outbound"])]
    if trip_mode == "round_trip":
        seqs.append(("return", route["return"]))
    for direction, seq in seqs:
        seen = set()
        for code in seq:
            if code == "H" and not include_home:
                continue
            if code in seen:
                continue
            seen.add(code)
            p = pmap[code]
            slots.append({"key": f"{direction}:{code}", "direction": direction, "point_code": code,
                          "point_name": p["name"], "importance": p.get("importance", 1.0)})
    return slots


def select_segments(candidates: list[dict], template: dict, route: dict, trip_mode: str,
                    target: float, settings: dict, available_only: bool = False) -> dict:
    """Pilih dan alokasikan potongan. ``candidates`` wajib memuat ``video_id``.

    ``available_only``: hanya titik yang memiliki kandidat yang dijadikan slot (dipakai untuk
    video hasil per video sumber, karena satu rekaman belum tentu mencakup seluruh titik).
    """
    min_len = float(settings.get("min_segment_seconds", 3.0))
    max_len = float(settings.get("max_segment_seconds", 20.0))
    support_share = float(settings.get("support_share", 0.2))
    include_home = bool(settings.get("include_home_point", False))
    slots = build_slots(template, route, trip_mode, include_home)
    warnings: list[str] = []

    by_slot: dict[str, list[dict]] = {s["key"]: [] for s in slots}
    boundary_guard = 0.25
    blocked_intervals = []
    for rejected in candidates:
        features = rejected.get("features") or {}
        flags = {str(x).upper() for x in (features.get("quality_flags") or [])} - {"AREA_NOT_VERIFIED"}
        blocked = (features.get("eligible") is False or features.get("auto_select_eligible") is False
                   or features.get("requires_operator_review") is True or bool(flags))
        if blocked:
            a = max(0.0, float(rejected.get("start") or 0) - boundary_guard)
            b = float(rejected.get("end") or 0) + boundary_guard
            if b > a:
                blocked_intervals.append((a, b))

    for original in candidates:
        c = dict(original)
        features = c.get("features") or {}
        # Compatibility path for legacy/manual candidates that predate frame-level
        # feature extraction. Current AI-generated candidates always carry features
        # and therefore retain the stricter Rev. 15 score threshold.
        threshold = float(settings.get("min_candidate_score", 0.42))
        if not features and not c.get("target_cues"):
            threshold = min(threshold, 0.22)
        if c.get("deleted") or features.get("eligible") is False or candidate_score(c) < threshold:
            continue
        # Remove every part of this otherwise-good candidate that intersects a
        # rejected/review-only scene. A cut may use only one contiguous safe remnant.
        parts = [(float(c.get("start") or 0), float(c.get("end") or 0))]
        for bad_start, bad_end in sorted(blocked_intervals):
            next_parts = []
            for left, right in parts:
                if bad_end <= left or bad_start >= right:
                    next_parts.append((left, right))
                else:
                    if bad_start > left:
                        next_parts.append((left, min(right, bad_start)))
                    if bad_end < right:
                        next_parts.append((max(left, bad_end), right))
            parts = [(a, b) for a, b in next_parts if b - a >= min_len - EPS]
            if not parts:
                break
        if not parts:
            continue
        safe_start, safe_end = max(parts, key=lambda interval: (interval[1] - interval[0], -interval[0]))
        c["start"], c["end"] = round(safe_start, 3), round(safe_end, 3)
        c["quality_gate_boundary_guard_seconds"] = boundary_guard
        key = f"{c['direction']}:{c['point_code']}"
        if key in by_slot:
            by_slot[key].append(c)
    if blocked_intervals:
        warnings.append(f"{len(blocked_intervals)} rentang gagal quality gate/ditolak dikecualikan beserta buffer {boundary_guard:.2f} detik; kandidat baik dipersempit agar tidak bersinggungan.")
    for key in by_slot:
        by_slot[key].sort(key=candidate_score, reverse=True)
    if available_only:
        slots = [s for s in slots if by_slot[s["key"]]]

    # ---------------- footage utama per titik (satu terbaik, bebas duplikat)
    chosen: list[dict] = []
    primary: dict[str, dict] = {}
    for s in slots:
        for c in by_slot[s["key"]]:
            if not any(is_duplicate(c, o) or source_gap_too_small(c, o, 5.0) for o in chosen):
                primary[s["key"]] = c
                chosen.append(c)
                break
    missing = [s for s in slots if s["key"] not in primary]
    for s in missing:
        warnings.append(f"Titik {s['point_code']} ({'pergi' if s['direction'] == 'outbound' else 'kembali'}) "
                        "tidak memiliki footage yang memadai.")

    # ---------------- kandidat pendukung (cadangan, tidak duplikat)
    support_pool: list[tuple[dict, dict]] = []
    for s in slots:
        for c in by_slot[s["key"]]:
            if c is primary.get(s["key"]):
                continue
            support_pool.append((s, c))
    support_pool.sort(key=lambda sc: candidate_score(sc[1]), reverse=True)

    def length(c):
        """Durasi maksimum shot mengikuti rekomendasi AI, tanpa melampaui rentang sumber.

        Ambang minimum tetap menjadi hard constraint di tahap alokasi: rekomendasi AI
        yang terlalu pendek tidak dipakai sebagai flash cut.
        """
        span = max(0.0, float(c["end"]) - float(c["start"]))
        try:
            recommended = float(c.get("recommended_duration") or span)
        except (TypeError, ValueError):
            recommended = span
        if recommended <= 0:
            recommended = span
        return min(max_len, span, recommended)

    present = [s for s in slots if s["key"] in primary]
    weights = []
    for s in present:
        c = primary[s["key"]]
        f = c.get("features") or {}
        area = float(f.get("area_match_score") or c.get("location_similarity_score") or 0.6)
        q = float(c.get("quality_score") or 0.5)
        smooth = float(c.get("motion_smoothness_score") or 0.5)
        # Vehicle/person activity has no direct duration multiplier; the template
        # importance and confirmed target-area evidence decide the time allocation.
        weights.append(s["importance"] * (0.45 + 0.55 * area) *
                       (0.55 + 0.45 * q) * (0.70 + 0.30 * smooth))
    caps = [length(primary[s["key"]]) for s in present]
    mins = [min_len] * len(present)

    # Jangan mengecilkan shot di bawah ambang minimum hanya demi mengejar durasi target.
    # Bila semua titik tidak muat, prioritaskan gabungan kualitas + bobot kepentingan.
    if present and sum(min(min_len, cp) for cp in caps) > target + EPS:
        ranked = sorted(range(len(present)), key=lambda i: (weights[i] * candidate_score(primary[present[i]["key"]])), reverse=True)
        keep_idx, remaining_for_points = [], target
        for idx in ranked:
            if caps[idx] + EPS < min_len:
                continue
            if remaining_for_points + EPS >= min_len:
                keep_idx.append(idx)
                remaining_for_points -= min_len
        dropped = [present[i] for i in range(len(present)) if i not in keep_idx]
        present = [present[i] for i in keep_idx]
        weights = [weights[i] for i in keep_idx]
        caps = [caps[i] for i in keep_idx]
        mins = [min_len] * len(present)
        if dropped:
            dropped_names = ", ".join(f"{x['point_code']} ({'pergi' if x['direction']=='outbound' else 'kembali'})" for x in dropped)
            warnings.append(f"Durasi target {target:.0f} dtk tidak cukup untuk mempertahankan semua shot minimal {min_len:.1f} dtk. "
                            f"Shot berprioritas lebih rendah dilewati: {dropped_names}.")

    # Kandidat yang sendiri lebih pendek daripada ambang minimum tidak dimasukkan sebagai shot.
    too_short = [present[i] for i, cp in enumerate(caps) if cp + EPS < min_len]
    if too_short:
        too_short_keys = {x["key"] for x in too_short}
        kept = [(slot, weight, cap) for slot, weight, cap in zip(present, weights, caps)
                if slot["key"] not in too_short_keys]
        present = [x[0] for x in kept]
        weights = [x[1] for x in kept]
        caps = [x[2] for x in kept]
        mins = [min_len] * len(present)
        warnings.append(f"{len(too_short)} kandidat tidak dipakai karena durasinya di bawah minimum {min_len:.1f} dtk.")

    support_budget = target * support_share if support_pool else 0.0
    need = sum(min(m, cp) for m, cp in zip(mins, caps))
    if need > target - support_budget:
        support_budget = max(0.0, target - need)
        if support_budget < min_len:
            support_budget = 0.0
    main_budget = max(0.0, target - support_budget)
    alloc = water_fill(main_budget, weights, mins, caps)
    leftover = target - sum(alloc)

    # ---------------- isi momen pendukung
    support_sel: list[tuple[dict, dict, float]] = []
    for s, c in support_pool:
        if leftover < min_len - EPS:
            break
        if any(is_duplicate(c, o) or source_gap_too_small(c, o, 5.0) for o in chosen):
            continue
        a = min(length(c), leftover)
        if a < min_len - EPS:
            continue
        # jangan biarkan satu momen pendukung mengambil seluruh sisa
        a = min(a, max(min_len, target * support_share / 2 + min_len))
        support_sel.append((s, c, a))
        chosen.append(c)
        leftover -= a
    # sisa anggaran -> perpanjang footage utama sampai batas panjangnya
    if leftover > EPS and present:
        room = [caps[i] - alloc[i] for i in range(len(present))]
        extra = water_fill(leftover, weights, [0.0] * len(present), room)
        alloc = [a + e for a, e in zip(alloc, extra)]
        leftover = target - sum(alloc) - sum(a for _, _, a in support_sel)
    if leftover > EPS and support_sel:
        # perpanjang momen pendukung
        for i, (s, c, a) in enumerate(support_sel):
            g = min(length(c) - a, leftover)
            if g > EPS:
                support_sel[i] = (s, c, a + g)
                leftover -= g
    # Momen pendukung juga harus mematuhi durasi minimum; jangan membuat flash-cut pendek
    # hanya untuk mengejar target akhir.
    for s, c in support_pool:
        if leftover < min_len - EPS:
            break
        if any(is_duplicate(c, o) or source_gap_too_small(c, o, 5.0) for o in chosen):
            continue
        a = min(length(c), leftover)
        if a < min_len - EPS:
            continue
        support_sel.append((s, c, a))
        chosen.append(c)
        leftover -= a

    # ---------------- susun timeline berdasarkan urutan template
    slot_order = {s["key"]: i for i, s in enumerate(slots)}
    items = []
    for s, a in zip(present, alloc):
        if a < 0.5:
            continue
        c = primary[s["key"]]
        items.append((slot_order[s["key"]], 0, c["start"], s, c, a, "point"))
    for s, c, a in support_sel:
        items.append((slot_order[s["key"]], 1, c["start"], s, c, a, "support"))
    # Editorial order follows the configured monitoring route: outbound points,
    # then return points for a round trip. Within one point/direction, retain source
    # chronology so shots still feel like a coherent drone pass.
    items.sort(key=lambda x: (x[0], str(x[4].get("source_creation_time") or ""),
                              int(x[4].get("source_order_index") or 0), float(x[2]), x[1]))

    # pembulatan 0.1 dtk dan koreksi agar total tepat
    segs = []
    for _, _, _, s, c, a, role in items:
        segs.append({"slot": s, "cand": c, "alloc": math.floor(a * 10 + 1e-6) / 10, "role": role})
    total = sum(x["alloc"] for x in segs)
    diff = round(target - total, 3)
    if segs and abs(diff) > EPS:
        for x in sorted(segs, key=lambda x: -(length(x["cand"]) - x["alloc"])):
            room = length(x["cand"]) - x["alloc"]
            if diff > 0 and room >= diff - EPS:
                x["alloc"] = round(x["alloc"] + diff, 3)
                diff = 0
                break
    total = round(sum(x["alloc"] for x in segs), 3)

    out = []
    for i, x in enumerate(segs):
        c = x["cand"]
        a, b = _sub_window(c, x["alloc"])
        out.append({
            "order_index": i,
            "candidate_id": c.get("id"),
            "video_id": c["video_id"],
            "point_code": c["point_code"],
            "direction": c["direction"],
            "role": x["role"],
            "start": a,
            "end": b,
            "allocated": round(b - a, 3),
        })
    # Re-sort after allocation using the same template route order. Shortening a
    # selected shot must not change the route sequence of the finished monitoring edit.
    candidate_by_id = {c.get("id"): c for c in candidates}
    def timeline_key(seg):
        candidate = candidate_by_id.get(seg.get("candidate_id")) or {}
        key = f"{seg.get('direction')}:{seg.get('point_code')}"
        return (slot_order.get(key, len(slot_order)),
                str(candidate.get("source_creation_time") or ""),
                int(candidate.get("source_order_index") or 0), float(seg["start"]))
    out.sort(key=timeline_key)
    for idx, seg in enumerate(out):
        seg["order_index"] = idx
    meets = abs(total - target) < 0.05
    if not meets:
        warnings.append(f"Footage tidak cukup untuk mencapai {target:.0f} dtk tanpa adegan duplikat. "
                        f"Durasi aktual {total:.1f} dtk (tetap dapat diekspor).")
    report = {
        "target": target,
        "total": total,
        "candidate_count_received": len(candidates),
        "candidate_count_qualified": sum(len(rows) for rows in by_slot.values()),
        "selected_segment_count": len(out),
        "editorial_order": "template_route_then_source_chronology_within_point",
        "selection_policy": "dynamic_candidates_weighted_by_template_importance_area_quality_and_motion",
        "meets_target": meets,
        "slots": [{
            "key": s["key"], "point_code": s["point_code"], "direction": s["direction"],
            "point_name": s["point_name"], "candidates_available": len(by_slot[s["key"]]),
            "allocated": round(sum(o["allocated"] for o in out
                                   if o["point_code"] == s["point_code"] and o["direction"] == s["direction"]), 2),
            "missing": sum(o["allocated"] for o in out
                           if o["point_code"] == s["point_code"] and o["direction"] == s["direction"]) < min_len - EPS,
            "omitted_due_to_duration": s["key"] in primary and not any(
                o["point_code"] == s["point_code"] and o["direction"] == s["direction"] for o in out),
        } for s in slots],
        "warnings": warnings,
    }
    return {"segments": out, "report": report}


def _free_intervals(used: list[tuple[float, float]], duration: float) -> list[list[float]]:
    free, cur = [], 0.0
    for a, b in sorted(used):
        if a - cur > EPS:
            free.append([cur, a])
        cur = max(cur, b)
    if duration - cur > EPS:
        free.append([cur, duration])
    return free


def fill_from_source(segments: list[dict], video_id: int, duration: float, target: float,
                     settings: dict, exclude: list[tuple[float, float]] | None = None,
                     safe_intervals: list[list[float]] | None = None) -> tuple[list[dict], list[str]]:
    """Lengkapi potongan satu video sumber sampai durasi target.

    * Sisa durasi hanya diambil dari rentang ``safe_intervals`` yang telah lolos quality gate AI.
    * Pengisi menghindari rentang yang sudah dipakai dan rentang yang ditolak operator.
    * Setiap potongan tambahan harus memenuhi durasi minimum dan maksimum.
    * ``safe_intervals`` kosong/tidak tersedia berarti tidak ada pengisi otomatis; sistem
      melaporkan kekurangan durasi alih-alih memasukkan footage yang belum dinilai.
    Hasil diurutkan menurut waktu rekaman (kronologis = urutan terbang drone).
    """
    warnings: list[str] = []
    min_len = float(settings.get("min_segment_seconds", 3.0))
    max_len = float(settings.get("max_segment_seconds", 20.0))
    duration = float(duration or 0)
    segs = [dict(s) for s in segments]
    if duration <= 0:
        return segs, warnings
    if safe_intervals is None:
        safe_intervals = []
        warnings.append("Rentang aman AI tidak tersedia; sistem tidak mengambil bagian video secara acak.")
    total = sum(s["end"] - s["start"] for s in segs)
    remaining = round(target - total, 3)
    minimum_source_gap = 5.0
    used_ranges = [(max(0.0, float(s["start"]) - minimum_source_gap),
                    min(duration, float(s["end"]) + minimum_source_gap)) for s in segs]
    used_ranges += list(exclude or [])
    free = []
    for interval in safe_intervals:
        if not isinstance(interval, (list, tuple)) or len(interval) != 2: continue
        a0=max(0.0,float(interval[0])); b0=min(duration,float(interval[1]))
        if b0 > a0:
            free.append([a0, b0])
    # subtract used/rejected segments from the union of AI-approved safe intervals
    clean=[]
    for a0,b0 in free:
        parts=_free_intervals([(max(a0,ua),min(b0,ub)) for ua,ub in used_ranges if ub>a0 and ua<b0], b0)
        for pa,pb in parts:
            aa=max(a0,pa)
            if pb>aa+EPS: clean.append([aa,pb])
    free=clean
    added = 0
    while remaining > 0.05 and free:
        free.sort(key=lambda iv: iv[1] - iv[0], reverse=True)
        a, b = free.pop(0)
        span = b - a
        piece = min(remaining, max_len, span)
        if span < min_len - EPS or remaining < min_len - EPS or piece < min_len - EPS:
            continue
        mid = a + span / 2
        s0 = max(a, mid - piece / 2)
        s1 = min(b, s0 + piece)
        if s1 - s0 < min_len - EPS:
            continue
        segs.append({"candidate_id": None, "video_id": video_id, "point_code": None, "direction": None,
                     "role": "support", "start": round(s0, 3), "end": round(s1, 3),
                     "allocated": round(s1 - s0, 3)})
        remaining = round(remaining - (s1 - s0), 3)
        added += 1
        # Reserve a five-second source-time gap around every added cut too.
        if s0 - a > minimum_source_gap + EPS:
            free.append([a, s0 - minimum_source_gap])
        if b - s1 > minimum_source_gap + EPS:
            free.append([s1 + minimum_source_gap, b])
    if added:
        warnings.append(f"{added} potongan tambahan diambil hanya dari rentang yang lolos quality gate AI.")
    if remaining > 0.05:
        warnings.append(f"Durasi aman yang tersedia belum mencukupi; {remaining:.1f} dtk tidak dipaksakan dari footage blur/terhalang/patah atau belum dinilai.")
    segs.sort(key=lambda s: s["start"])
    for i, s in enumerate(segs):
        s["order_index"] = i
    return segs, warnings


def recommend_additional(candidates: list[dict], used: list[dict], remaining: float,
                         settings: dict, limit: int | None = None) -> list[dict]:
    """Recommend a content-adaptive number of alternatives, not a fixed five shots."""
    if remaining <= EPS:
        return []
    min_len = float(settings.get("min_segment_seconds", 3.0))
    pool = [c for c in candidates if not c.get("deleted")
            and not any(is_duplicate(c, u) or source_gap_too_small(c, u, 5.0) for u in used)
            and (c["end"] - c["start"]) >= min(min_len, remaining)]
    pool.sort(key=candidate_score, reverse=True)
    if limit is None:
        # Keep a useful alternative pool based on remaining duration and actual
        # eligible candidate supply. This is not a fixed candidate-count setting.
        alternatives_needed = max(1, int(math.ceil(remaining / max(min_len, 1.0))))
        limit = min(len(pool), max(3, alternatives_needed * 2))
    return pool[:max(0, int(limit))]
