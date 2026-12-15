from types import SimpleNamespace

from app.services import ai_analysis_queue as queue
from app.services import strategy_postgres as strategy


def test_trimmer_pending_prevents_duplicate_full_video_inference(monkeypatch):
    monkeypatch.setattr(queue.db, "query_one", lambda *a, **k: {"item_status": "analyzing", "batch_status": "running"})
    assert queue._trimmer_analysis_pending([{"type": "source_videos", "id": 17}]) is True


def test_trimmer_completed_is_not_a_pending_barrier(monkeypatch):
    monkeypatch.setattr(queue.db, "query_one", lambda *a, **k: {"item_status": "review", "batch_status": "completed"})
    assert queue._trimmer_analysis_pending([{"type": "source_videos", "id": 17}]) is False


def test_trimmer_evidence_reuse_is_signature_bound(monkeypatch):
    expected = {"process_id": "shared_visual_evidence_reuse", "size_bytes": 100, "mtime_ns": 200}
    monkeypatch.setattr(queue, "_trimmer_preview_report", lambda path, refs, sig: expected if sig == (100, 200) else None)
    assert queue._trimmer_reuse_report("video.mp4", [{"type": "source_videos", "id": 1}], (100, 200)) is expected
    assert queue._trimmer_reuse_report("video.mp4", [{"type": "source_videos", "id": 1}], (101, 200)) is None


def test_strategy_status_projects_download_path_to_trimmer_and_export():
    class Cursor:
        def __init__(self, row): self.row = row
        def fetchone(self): return self.row
    class Conn:
        def __init__(self): self.calls = 0
        def execute(self, sql, args):
            self.calls += 1
            if self.calls == 1:
                assert args == ("C:/DVP/source.mp4",)
                return Cursor({"source_video_id": 4, "path": args[0], "batch_item_id": 8,
                               "trimmer_status": "review", "trimmer_stage": "Analisis selesai",
                               "trimmer_progress": 1.0, "batch_id": 2, "batch_status": "completed"})
            return Cursor({"export_status": "done", "output_path": "C:/DVP/exports/result.mp4", "export_job_id": 9})
    result = strategy._local_pipeline_status(Conn(), "C:/DVP/source.mp4")
    assert result["trimmer_status"] == "review"
    assert result["export_status"] == "done"
    assert result["output_path"].endswith("result.mp4")
