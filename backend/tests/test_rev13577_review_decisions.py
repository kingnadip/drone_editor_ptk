from __future__ import annotations

from app.services import timeline_service
from app.services import selection_service
from app.services import editorial_pipeline as ep
from app.workers.batch_worker import _normalize_candidate


def _area_review_candidate(*, verified=0):
    return {
        "id": 17, "candidate_id": 17, "video_id": 77,
        "start": 20.0, "end": 35.0, "point_code": "3", "direction": "outbound",
        "verified": verified, "deleted": 0, "target_cues": ["gerbang tol", "jalan"],
        "features": {
            "eligible": False,
            "auto_select_eligible": False,
            "requires_operator_review": True,
            "area_gate_blocked": True,
            "area_validation": "needs_operator_review",
            "technical_eligible_before_area_gate": True,
            "technical_auto_select_before_area_gate": True,
            "quality_flags": ["AREA_NOT_VERIFIED"],
            "frame_quality_audit": {
                "status": "pass", "auto_cut_passed": True,
                "frames_reviewed": 30, "frames_expected": 30,
                "blurred_frame_count": 0, "glitch_frame_count": 0,
                "timestamp_gap_count": 0, "freeze_detected": False,
            },
        },
        "quality_score": .88, "relevance_score": .55, "confidence": .8,
        "stability_score": .8, "sharpness_score": .9,
    }


def test_operator_can_approve_uncertain_area_only_after_frame_audit_passes():
    candidate = _area_review_candidate()
    allowed, reason = timeline_service.operator_approval_status(candidate)
    assert allowed is True
    assert "audit teknis lulus" in reason.lower()


def test_operator_cannot_approve_failed_or_wrong_area_candidates():
    failed = _area_review_candidate()
    failed["features"]["frame_quality_audit"]["auto_cut_passed"] = False
    assert timeline_service.operator_approval_status(failed)[0] is False

    wrong_area = _area_review_candidate()
    wrong_area["features"]["area_validation"] = "rejected_wrong_area"
    assert timeline_service.operator_approval_status(wrong_area)[0] is False

    non_area_failure = _area_review_candidate()
    non_area_failure["features"]["area_validation"] = "matched_by_local_vision"
    non_area_failure["features"]["area_gate_blocked"] = False
    assert timeline_service.operator_approval_status(non_area_failure)[0] is False

    stationary = _area_review_candidate()
    stationary["features"]["frame_quality_audit"]["drone_motion_audit"] = {"stationary_detected": True}
    assert timeline_service.operator_approval_status(stationary)[0] is False


def test_sqlite_integer_verified_enables_manual_area_approval_in_trimmer_selection():
    candidate = _area_review_candidate(verified=1)
    score = selection_service.candidate_score(candidate)
    assert score >= 0

    not_approved = _area_review_candidate(verified=0)
    assert selection_service.candidate_score(not_approved) < 0


def test_editorial_manual_area_approval_requires_verified_technical_pass():
    candidate = _area_review_candidate(verified=1)
    assert ep._candidate_blocks_auto_cut(candidate) is False

    candidate["verified"] = 0
    assert ep._candidate_blocks_auto_cut(candidate) is True

    candidate["verified"] = 1
    candidate["features"]["frame_quality_audit"]["auto_cut_passed"] = False
    assert ep._candidate_blocks_auto_cut(candidate) is True


def test_template_area_cues_survive_candidate_storage_normalization():
    normalized = _normalize_candidate({
        "start": 10, "end": 20, "point_code": "2", "direction": "outbound",
        "target_cues": ["gerbang tol", "kendaraan"], "exclude_cues": ["pegunungan"],
        "template_area_required": True, "candidate_status": "review_only_area_unverified",
        "features": {"eligible": False, "area_gate_blocked": True,
            "area_validation": "needs_operator_review", "technical_eligible_before_area_gate": True,
            "frame_quality_audit": {"auto_cut_passed": True, "status": "pass"}},
    }, 30)
    assert normalized is not None
    features = normalized["features"]
    assert features["target_cues"] == ["gerbang tol", "kendaraan"]
    assert features["exclude_cues"] == ["pegunungan"]
    assert features["template_area_required"] is True
    assert features["candidate_status"] == "review_only_area_unverified"
    editorial_candidate = {**normalized, "candidate_id": 19, "verified": 1}
    assert ep._candidate_blocks_auto_cut(editorial_candidate) is False


def test_final_timeline_cannot_accept_soft_rejected_or_failed_ai_candidate(monkeypatch):
    monkeypatch.setattr(timeline_service, "_final", lambda _final_id: {"id": 1})

    rejected = _area_review_candidate(verified=0)
    rejected["deleted"] = 1
    monkeypatch.setattr(timeline_service, "get_candidate", lambda _candidate_id: rejected)
    try:
        timeline_service.add_segment(1, candidate_id=17)
        assert False, "soft-rejected candidate must not enter a final"
    except timeline_service.ValidationError as exc:
        assert "ditolak operator" in str(exc).lower()

    failed = _area_review_candidate(verified=0)
    failed["features"]["frame_quality_audit"]["auto_cut_passed"] = False
    monkeypatch.setattr(timeline_service, "get_candidate", lambda _candidate_id: failed)
    try:
        timeline_service.add_segment(1, candidate_id=17)
        assert False, "failed audit candidate must not enter a final"
    except timeline_service.ValidationError as exc:
        assert "quality gate" in str(exc).lower()


def test_soft_reject_and_restore_controls_are_exposed_in_service_contract():
    source = open(timeline_service.__file__, encoding="utf-8").read()
    assert "def restore_candidate(" in source
    assert "def approve_candidate(" in source
    assert 'COALESCE(deleted,0) = 0' in source


def test_rejected_candidate_is_visible_restorable_and_approvable_in_temp_sqlite(monkeypatch, tmp_path):
    from app.core.config import paths
    from app.database import db

    db.close_thread_conn()
    monkeypatch.setattr(paths, "database", tmp_path / "review.sqlite3")
    monkeypatch.setattr(paths, "database_dir", tmp_path)
    monkeypatch.setattr(paths, "ensure", lambda: tmp_path.mkdir(parents=True, exist_ok=True))
    try:
        db.init_db()
        now = db.now_iso()
        project_id = db.insert("projects", {"name": "review-test", "template_code": "gerbang_tol",
            "created_at": now, "updated_at": now})
        batch_id = db.insert("batch_jobs", {"project_id": project_id, "name": "review-test",
            "template_code": "gerbang_tol", "final_duration": 15, "trip_mode": "both",
            "concurrency": 1, "created_at": now})
        video_id = db.insert("source_videos", {"project_id": project_id, "batch_id": batch_id,
            "filename": "source.mp4", "path": str(tmp_path / "source.mp4"), "duration": 120,
            "fps": 30, "uploaded_at": now, "template_code": "gerbang_tol"})
        item_id = db.insert("batch_items", {"batch_id": batch_id, "video_id": video_id,
            "status": "review", "candidate_count": 0})
        job_id = db.insert("analysis_jobs", {"video_id": video_id, "batch_item_id": item_id,
            "status": "done", "started_at": now})
        candidate_id = db.insert("candidate_segments", {"video_id": video_id, "analysis_job_id": job_id,
            "point_code": "2", "direction": "outbound", "t_start": 10.0, "t_end": 20.0,
            "ai_start": 10.0, "ai_end": 20.0, "ai_point_code": "2", "ai_direction": "outbound",
            "quality_score": .88, "relevance_score": .6, "confidence": .8,
            "features_json": _area_review_candidate()["features"], "origin": "ai",
            "verified": 1, "needs_verification": 0, "deleted": 1, "created_at": now})

        assert timeline_service.list_candidates(video_id) == []
        all_rows = timeline_service.list_candidates(video_id, include_deleted=True)
        assert len(all_rows) == 1 and all_rows[0]["deleted"] == 1

        restored = timeline_service.restore_candidate(candidate_id)
        assert restored["deleted"] == 0 and restored["verified"] == 0
        assert restored["operator_decision"] == "pending"
        assert db.scalar("SELECT candidate_count FROM batch_items WHERE id=?", (item_id,)) == 1

        approved = timeline_service.approve_candidate(candidate_id)
        assert approved["verified"] == 1
        assert approved["operator_decision"] == "approved"
        assert db.scalar("SELECT COUNT(*) FROM operator_feedback WHERE candidate_id=?", (candidate_id,)) >= 2
    finally:
        db.close_thread_conn()
