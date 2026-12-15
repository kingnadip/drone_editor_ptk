from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_rejection_overlay_is_painted_above_video():
    css = (ROOT / "frontend/src/trimmer/styles/app.css").read_text(encoding="utf-8")
    video = css.split(".player-stage > video", 1)[1].split("}", 1)[0]
    overlay = css.split(".player-quality-tag {", 1)[1].split("}", 1)[0]
    assert "z-index: 1" in video
    assert "z-index: 8" in overlay


def test_rejection_overlay_renders_reason_bullets_and_clear_status():
    player = (ROOT / "frontend/src/trimmer/components/VideoPlayer.jsx").read_text(encoding="utf-8")
    assert "SEGMEN DITOLAK QUALITY GATE · TIDAK MASUK AUTO-CUT" in player
    assert "SEGMEN DITOLAK OPERATOR · DAPAT DIPULIHKAN" in player
    assert "Alasan quality gate:" in player
    assert "activeWarningText.map" in player
    assert "KANDIDAT REVIEW · PERLU VERIFIKASI" in player


def test_candidate_evidence_supports_pass5_audit_and_is_memoized():
    review = (ROOT / "frontend/src/trimmer/pages/Review.jsx").read_text(encoding="utf-8")
    assert "candidate?.adaptive_rescan?.frame_quality_audit" in review
    assert "blurred_frame_count" in review
    assert "glitch_frame_count" in review
    assert "freeze_detected" in review
    assert "timestamp_gap_count" in review
    assert "severely_underexposed_frame_count" in review
    assert "severely_overexposed_frame_count" in review
    assert "semantic.reason" in review
    assert "const candidateMarkers = useMemo" in review
