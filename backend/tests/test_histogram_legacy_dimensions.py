import numpy as np

from app.services.ai_service import Samples, _histogram_matrix, hist_similarity, scene_change_curve


def test_hist_similarity_handles_legacy_163_vs_76_feature_vectors():
    left = np.linspace(0.1, 1.0, 163, dtype=np.float32)
    right = np.linspace(0.1, 1.0, 76, dtype=np.float32)
    score = hist_similarity(left, right)
    assert np.isfinite(score)
    assert 0.0 <= score <= 1.0


def test_scene_change_curve_handles_mixed_legacy_histogram_sizes():
    samples = Samples(
        t=[0.0, 1.0, 2.0, 3.0],
        hist=[
            np.ones(163, dtype=np.float32),
            np.ones(76, dtype=np.float32),
            np.arange(163, dtype=np.float32) + 1,
            np.arange(76, dtype=np.float32) + 1,
        ],
    )
    curve = scene_change_curve(samples)
    assert curve.shape == (4,)
    assert np.isfinite(curve).all()


def test_histogram_matrix_resamples_before_stack_and_temporal_operations():
    matrix = _histogram_matrix([np.ones(163), np.ones(76)], expected_rows=3)
    assert matrix.shape == (3, 163)
    assert np.isfinite(matrix).all()
    assert np.allclose(matrix.sum(axis=1), 1.0)


def test_local_path_ingestion_auto_starts_trimmer_without_copying(tmp_path, monkeypatch):
    from app.services import batch_service

    source = tmp_path / "camera-original.mp4"
    source.write_bytes(b"source-video")
    calls = {"registered": [], "started": []}
    monkeypatch.setattr(batch_service, "_check_capacity", lambda _bid, _count: None)
    monkeypatch.setattr(batch_service, "_register_video", lambda bid, filename, path, uploaded, info=None: (
        calls["registered"].append({"bid": bid, "filename": filename, "path": path,
                                    "uploaded": uploaded, "info": info}) or {"id": 45, "path": path}))
    monkeypatch.setattr(batch_service, "_batch", lambda _bid: {"status": "draft"})
    monkeypatch.setattr(batch_service, "start_batch", lambda bid: calls["started"].append(bid) or {"status": "running"})

    result = batch_service.add_local_paths(9, [str(source)], [{"location": "Pelabuhan Merak"}])

    assert result[0]["path"] == str(source.resolve())
    assert calls["registered"][0]["uploaded"] is False
    assert calls["started"] == [9]
    assert source.is_file()  # The original path is referenced, not copied or moved.
