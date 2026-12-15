from app.services.hourly_slot import event_slot_key, parse_event_date, parse_event_hour


def test_event_slot_uses_recording_hour_not_worker_finish_time():
    assert event_slot_key("pelabuhan merak", "25-03-2026", "15:42") == (
        "pelabuhan merak", "2026-03-25", 15
    )
    assert event_slot_key("pelabuhan merak", "2026-03-25", "16.03") == (
        "pelabuhan merak", "2026-03-25", 16
    )


def test_legacy_incomplete_event_time_does_not_create_a_false_slot():
    assert event_slot_key("stasiun bekasi", "2026-03-25", None) is None
    assert event_slot_key("stasiun bekasi", None, "15:42") is None


def test_event_date_parser_accepts_legacy_indonesian_folder_date():
    assert parse_event_date("25-03-2026") == "2026-03-25"
    assert parse_event_date("25.03.2026") == "2026-03-25"
    assert parse_event_hour("15:59 WIB") == 15  # Indonesian timezone suffix is accepted
    assert parse_event_hour("15:59") == 15


def test_shared_artifact_folder_tree_is_node_then_day(tmp_path):
    from app.services.artifact_layout import node_day_dir

    folder = node_day_dir(tmp_path, "Pelabuhan Merak Ramai Lancar 02", "2026-03-25")
    assert folder.is_dir()
    assert folder.parts[-2:] == ("Pelabuhan Merak", "25-03-2026")


def test_artifact_folder_uses_registered_node_aliases(tmp_path, monkeypatch):
    from app.services import artifact_layout

    # Registry lookup is exercised against the packaged master (GT Cikatama alias).
    folder = artifact_layout.canonical_node_folder("Gerbang Tol Cikatama I Sel 24 Mar")
    assert folder in {"Gerbang Tol Cikatama", "Gerbang Tol Cikatama I"}
    generic = artifact_layout.canonical_node_folder("Pelabuhan Domestik Dan Internasional")
    assert generic == "Pelabuhan Domestik Dan Internasional"
    assert artifact_layout.canonical_node_folder("") == "SimpulBelumTeridentifikasi"


def test_editorial_duration_options_use_saved_evidence_only_and_cover_15_to_60(monkeypatch):
    from app.services import editorial_pipeline

    # The helper imports daily references from this module at call time.
    from app.services import duration_scoring
    monkeypatch.setattr(duration_scoring, "daily_hour_reference", lambda _video_id: {
        "available": True, "observed_other_hours": 4, "reference_median_score": 0.78,
        "hours": [{"hour": 7, "reference_score": 0.76}],
        "method": "persisted_candidate_scores_only", "visual_reanalysis_performed": False,
    })
    def candidate(candidate_id, point, start):
        return {
            "candidate_id": candidate_id, "point_code": point, "direction": "outbound",
            "start": start, "end": start + 15, "recommended_duration": 15,
            "quality_score": 0.90, "relevance_score": 0.80, "stability_score": 0.90,
            "sharpness_score": 0.90, "confidence": 0.90,
            "target_cues": [point],
            "features": {
                "eligible": True, "auto_select_eligible": True,
                "area_validation": "matched_by_local_vision",
                "frame_quality_audit": {"auto_cut_passed": True},
                "quality_flags": [], "rejection_reasons": [],
            },
            "editorial": {"score": 0.90, "auto_select_eligible": True, "review_flags": []},
        }
    result = editorial_pipeline._evaluate_editorial_duration_options(
        [candidate(1, "A", 0), candidate(2, "B", 25)], 101
    )
    assert [row["duration_seconds"] for row in result["options"]] == list(range(15, 61, 5))
    assert result["visual_reanalysis_performed"] is False
    assert result["daily_comparison"]["method"] == "persisted_candidate_scores_only"
    assert result["recommended_duration_seconds"] >= 20


def test_downloader_publishes_to_node_day_child_folder(tmp_path):
    from pathlib import Path
    from app.downloader.jobs import Batch, Job, _job_output_folder

    root = tmp_path / "Downloader"
    root.mkdir()
    batch = Batch("b", "now", 720, 1, str(root), "rename", [], report_date="2026-03-25")
    job = Job("j", "b", 1, "https://youtube.com/watch?v=abc", "video", {
        "location": "Pelabuhan Merak", "date": "2026-03-25", "time": "09:15"
    })
    output = _job_output_folder(batch, job)
    assert output.is_dir()
    assert output.parent.name == "Pelabuhan Merak"
    assert output.name == "25-03-2026"
    assert Path(job.metadata["standard_output_dir"]) == output
    assert batch.output_dir == str(root)


def test_downloader_unknown_event_metadata_uses_explicit_unknown_folders(tmp_path):
    from app.downloader.jobs import Batch, Job, _job_output_folder

    root = tmp_path / "Downloader"
    root.mkdir()
    batch = Batch("b", "now", 720, 1, str(root), "rename", [])
    job = Job("j", "b", 1, "https://youtube.com/watch?v=abc", "video", {})
    output = _job_output_folder(batch, job)
    assert output.parts[-2:] == ("SimpulBelumTeridentifikasi", "TanggalBelumTeridentifikasi")


def test_hourly_compiler_new_root_uses_canonical_node_day_layout(tmp_path, monkeypatch):
    from app.services import hourly_production
    from app.core.config import paths
    monkeypatch.setattr(paths, "compiler_results", tmp_path / "Compiler")
    output = hourly_production._root("Pelabuhan Merak", "2026-03-25")
    assert output.parts[-3:] == ("Pelabuhan Merak", "25-03-2026", "HourlyProduction")
    assert output.is_dir()


def test_user_project_name_variants_resolve_to_canonical_transport_nodes():
    from app.services.artifact_layout import canonical_node_folder
    from app.services.batch_service import _canonical_project_name
    from app.services.node_naming import normalize_transport_node_name

    samples = {
        "Sta Bekasi": "Stasiun Bekasi",
        "Pelabuhan Giimanuk": "Pelabuhan Gilimanuk",
        "Gerbang Tol Cikatama I Sel 24 Mar": "Gerbang Tol Cikatama",
        "Pelabuhan Ciwandan & Anyer Normal Lancar 02": "Pelabuhan Ciwandan & Anyer",
        "Pelabuhan Pototano (ekor Antrian": "Pelabuhan Pototano Ekor Antrian",
        "Pelabuhan Lembar (buffer Zone": "Pelabuhan Lembar Buffer Zone",
    }
    for source, expected in samples.items():
        assert normalize_transport_node_name(source) == expected
        assert canonical_node_folder(source) == expected
        assert _canonical_project_name(source, normalize_transport_node_name(source)) == expected


def test_cnn_gru_training_resource_gate_defers_when_ram_headroom_is_low():
    from app.api.routes_training import _shot_quality_training_resource_gate

    allowed, reason = _shot_quality_training_resource_gate({
        "summary": {"available_ram_gb": 3.5, "cpu_load_percent": 12},
        "storage": {"free_bytes": 100 * 1024**3},
    })
    assert allowed is False
    assert "RAM bebas 3.5 GB" in reason


def test_cnn_gru_training_resource_gate_requires_idle_cpu_and_disk_headroom():
    from app.api.routes_training import _shot_quality_training_resource_gate

    snapshot = {
        "summary": {"available_ram_gb": 8.0, "cpu_load_percent": 92},
        "storage": {"free_bytes": 100 * 1024**3},
    }
    allowed, reason = _shot_quality_training_resource_gate(snapshot)
    assert allowed is False and "CPU 92%" in reason
    snapshot["summary"]["cpu_load_percent"] = 30
    snapshot["storage"]["free_bytes"] = 2 * 1024**3
    allowed, reason = _shot_quality_training_resource_gate(snapshot)
    assert allowed is False and "disk bebas kurang dari 4 GB" in reason


def test_cnn_gru_training_resource_gate_accepts_safe_headroom():
    from app.api.routes_training import _shot_quality_training_resource_gate

    allowed, reason = _shot_quality_training_resource_gate({
        "summary": {"available_ram_gb": 8.0, "cpu_load_percent": 30},
        "storage": {"free_bytes": 100 * 1024**3},
    })
    assert allowed is True
    assert "Headroom training aman" in reason


def test_project_names_are_canonicalized_even_when_legacy_location_column_is_empty():
    from app.services.batch_service import _canonical_project_name

    samples = {
        "Pelabuhan Gilimanuk I": "Pelabuhan Gilimanuk",
        "Pelabuhan Gilimanuk Tgl 24 Mar": "Pelabuhan Gilimanuk",
        "Pelabuhan Gilimanuk Rabu": "Pelabuhan Gilimanuk",
        "Pelabuhan Gilimanuk Normal Lancar": "Pelabuhan Gilimanuk",
        "Rest Area KM 57 Cikampek Ramai Lancar 02": "Rest Area KM 57 Tol Jakarta-Cikampek",
    }
    for raw, expected in samples.items():
        assert _canonical_project_name(raw, None) == expected
