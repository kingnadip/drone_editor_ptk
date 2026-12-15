from app.services.visual_evidence_contract import (
    VISUAL_EVIDENCE_CONTRACT,
    matches_current_file,
)


def test_shared_visual_evidence_contract_matches_current_file_signature():
    report = {
        "evidence_contract": VISUAL_EVIDENCE_CONTRACT,
        "size_bytes": 1234,
        "mtime_ns": 987654321,
    }
    assert matches_current_file(report, size_bytes=1234, mtime_ns=987654321)


def test_shared_visual_evidence_contract_rejects_stale_or_unsupported_reports():
    report = {
        "evidence_contract": "dvp.visual-evidence.v0",
        "size_bytes": 1234,
        "mtime_ns": 987654321,
    }
    assert not matches_current_file(report, size_bytes=1234, mtime_ns=987654321)
    report["evidence_contract"] = VISUAL_EVIDENCE_CONTRACT
    assert not matches_current_file(report, size_bytes=1235, mtime_ns=987654321)
    assert not matches_current_file(report, size_bytes=1234, mtime_ns=987654322)


def test_shared_visual_evidence_contract_rejects_malformed_signatures():
    assert not matches_current_file(None, size_bytes=1, mtime_ns=1)
    assert not matches_current_file({"evidence_contract": VISUAL_EVIDENCE_CONTRACT}, size_bytes=1, mtime_ns=1)
