from app.services.metadata_normalization import (
    normalize_location_name, normalize_traffic_condition, enrich_monitoring_metadata,
)
from app.downloader.naming import build_base_name


def test_location_suffix_noise_is_removed_without_changing_node():
    assert normalize_location_name("Pelabuhan Merak Junat") == "Pelabuhan Merak"
    assert normalize_location_name("Pelabuhan Merak Tgl") == "Pelabuhan Merak"
    assert normalize_location_name("Pelabuhan Gilimanuk Tanggal") == "Pelabuhan Gilimanuk"
    assert normalize_location_name("Pelabuhan Ciwandan") == "Pelabuhan Ciwandan"


def test_traffic_labels_are_canonical_and_directional_prefix_is_removed():
    assert normalize_traffic_condition("normal") == "Normal"
    assert normalize_traffic_condition("normal lancar") == "Normal Lancar"
    assert normalize_traffic_condition("dari arah rest area normal lancar") == "Normal Lancar"
    assert normalize_traffic_condition("dari arah pelabuhan ramai lancar") == "Ramai Lancar"
    assert normalize_traffic_condition("lancar") == "Normal Lancar"
    assert normalize_traffic_condition("Menunggu Analisis AI") == "Tidak Teridentifikasi"


def test_download_filename_never_uses_waiting_for_ai_as_traffic_state():
    name = build_base_name("2025-03-28", "00:35", "Pelabuhan Merak Junat", "Menunggu Analisis AI")
    assert name == "28.03_00.35_Pelabuhan Merak_Tidak Teridentifikasi"
    assert "Menunggu Analisis AI" not in name


def test_enrichment_preserves_event_identity_and_normalizes_display(monkeypatch):
    monkeypatch.setattr(
        "app.services.metadata_normalization.resolve_traffic_from_database",
        lambda location, event_date, event_time: "Normal Lancar",
    )
    result = enrich_monitoring_metadata({
        "location": "Pelabuhan Merak Junat", "date": "2025-03-28", "time": "00.35",
        "traffic": "Menunggu Analisis AI",
    })
    assert result["location"] == "Pelabuhan Merak"
    assert result["event_date"] == "2025-03-28"
    assert result["event_time"] == "00:35"
    assert result["traffic_condition"] == "Normal Lancar"
    assert result["traffic_condition_source"] == "sqlite_exact_event_match"


def test_compiler_source_picker_is_not_qa_locked_by_default():
    import inspect
    from app.services.daily_monitoring import source_options
    assert inspect.signature(source_options).parameters["qa_only"].default is False
    from pathlib import Path
    studio = Path(__file__).parents[2] / "frontend" / "src" / "shared" / "BriefingStudio.jsx"
    source = studio.read_text(encoding="utf-8")
    assert "useState(false),[autoExport" in source


def test_trimmer_reads_traffic_from_existing_location_group(monkeypatch):
    from app.services import batch_service
    source = {
        "id": 7, "location_group_id": 4, "location_name": None,
        "traffic_condition": None, "event_date": None, "event_time": None,
        "proxy_path": None,
    }
    group = {
        "id": 4, "location_name": "Pelabuhan Merak Junat",
        "traffic_condition": "dari arah rest area normal lancar",
        "event_date": "2025-03-28", "event_time": "00:35",
    }
    monkeypatch.setattr(batch_service.db, "get", lambda table, ident: source if table == "source_videos" else group)
    monkeypatch.setattr(batch_service.db, "query_one", lambda sql, params: {"status": "waiting"} if "batch_items" in sql else None)
    monkeypatch.setattr(batch_service.db, "query", lambda sql, params=(): [])
    monkeypatch.setattr(batch_service.db, "scalar", lambda sql, params: 0)
    row = batch_service.get_video(7)
    assert row["location_name"] == "Pelabuhan Merak"
    assert row["event_date"] == "2025-03-28"
    assert row["event_time"] == "00:35"
    assert row["traffic_condition"] == "Normal Lancar"
    assert "Pelabuhan Merak" in row["filename"] and "Normal Lancar" in row["filename"]
    assert "Junat" not in row["filename"] and "Menunggu Analisis AI" not in row["filename"]


def test_trimmer_list_query_includes_location_group_fallback(monkeypatch):
    from app.services import batch_service
    monkeypatch.setattr(batch_service, "_batch", lambda bid: {"id": bid})
    calls = []
    def fake_query(sql, params):
        calls.append(sql)
        return [{
            "id": 9, "status": "waiting", "location_name": "Pelabuhan Gilimanuk Tanggal",
            "traffic_condition": "normal lancar", "event_date": "2025-03-28", "event_time": "13:00",
        }]
    monkeypatch.setattr(batch_service.db, "query", fake_query)
    rows = batch_service.list_items(3)
    assert "LEFT JOIN location_groups" in calls[0]
    assert rows[0]["location_name"] == "Pelabuhan Gilimanuk"
    assert rows[0]["traffic_condition"] == "Normal Lancar"
    assert "Pelabuhan Gilimanuk" in rows[0]["filename"] and "Normal Lancar" in rows[0]["filename"]


def test_sqlite_resolved_traffic_remains_stable_on_second_normalization(monkeypatch):
    from app.services import metadata_normalization as normalizer
    monkeypatch.setattr(normalizer, "resolve_traffic_from_database", lambda *args: "Normal Lancar")
    first = normalizer.enrich_monitoring_metadata({
        "location": "Pelabuhan Merak", "date": "2025-03-28", "time": "00:35",
        "traffic": "Menunggu Analisis AI",
    })
    monkeypatch.setattr(normalizer, "resolve_traffic_from_database", lambda *args: None)
    second = normalizer.enrich_monitoring_metadata(first)
    assert second["traffic_condition"] == "Normal Lancar"
    assert second["traffic_condition_source"] == "sqlite_exact_event_match"


def test_media_library_list_uses_existing_trimmer_group_traffic_and_canonical_name(monkeypatch, tmp_path):
    from app.services import media_library_service
    media_file = tmp_path / "28.03_00.35_Pelabuhan Merak Junat_Menunggu Analisis AI.mp4"
    media_file.write_bytes(b"video")
    media_row = {
        "id": 2, "path": str(media_file), "filename": media_file.name,
        "metadata": {"location": "Pelabuhan Merak Junat", "date": "2025-03-28", "time": "00:35",
                     "traffic": "Menunggu Analisis AI"},
        "status": "available", "created_at": "2026-12-01T00:00:00",
    }
    source_row = {
        "id": 7, "path": str(media_file), "filename": media_file.name, "location_name": "Pelabuhan Merak",
        "event_date": "2025-03-28", "event_time": "00:35", "traffic_condition": "Normal Lancar",
        "group_location_name": "Pelabuhan Merak", "group_event_date": "2025-03-28",
        "group_event_time": "00:35", "group_traffic_condition": "Normal Lancar",
    }
    def fake_query(sql, params=()):
        if "FROM source_videos v" in sql:
            return [dict(source_row)]
        if "FROM media_library ORDER BY" in sql:
            return [dict(media_row)]
        if "SELECT filename FROM source_videos" in sql:
            return []
        return []
    monkeypatch.setattr(media_library_service.db, "query", fake_query)
    monkeypatch.setattr(media_library_service.db, "query_one", lambda sql, params=(): None)
    result = media_library_service.list_media()[0]
    assert result["fields"]["location_name"] == "Pelabuhan Merak"
    assert result["fields"]["event_date"] == "2025-03-28"
    assert result["fields"]["event_time"] == "00:35"
    assert result["fields"]["traffic_condition"] == "Normal Lancar"
    assert "Menunggu Analisis AI" not in result["filename"]


def test_media_display_name_is_not_rewritten_without_event_identity(monkeypatch, tmp_path):
    from app.services import media_library_service
    path = tmp_path / "legacy_unparsed_video.mp4"
    monkeypatch.setattr(media_library_service.batch_service, "info_from_download", lambda info: {})
    assert media_library_service._standard_display_filename(path, {}) == path.name


def test_sqlite_traffic_lookup_accepts_unambiguous_daily_condition(monkeypatch):
    from app.services import metadata_normalization as normalizer
    from app.database import db
    def fake_query(sql, params=()):
        if "FROM source_videos" in sql:
            return [{"traffic": "dari arah rest area normal lancar", "location": "Pelabuhan Merak",
                     "event_date": "2025-03-28", "event_time": "06:00"}]
        return []
    monkeypatch.setattr(db, "query", fake_query)
    assert normalizer.resolve_daily_traffic_from_database("Pelabuhan Merak", "2025-03-28") == "Normal Lancar"


def test_sqlite_traffic_lookup_does_not_guess_when_daily_conditions_conflict(monkeypatch):
    from app.services import metadata_normalization as normalizer
    from app.database import db
    def fake_query(sql, params=()):
        if "FROM source_videos" in sql:
            return [
                {"traffic": "Normal Lancar", "location": "Pelabuhan Merak", "event_date": "2025-03-28", "event_time": "06:00"},
                {"traffic": "Padat", "location": "Pelabuhan Merak", "event_date": "2025-03-28", "event_time": "18:00"},
            ]
        return []
    monkeypatch.setattr(db, "query", fake_query)
    assert normalizer.resolve_daily_traffic_from_database("Pelabuhan Merak", "2025-03-28") is None


def test_sqlite_exact_event_condition_wins_over_other_times_same_day(monkeypatch):
    from app.services import metadata_normalization as normalizer
    from app.database import db
    def fake_query(sql, params=()):
        if "FROM source_videos" in sql:
            return [
                {"traffic": "Normal Lancar", "location": "Pelabuhan Merak", "event_date": "2025-03-28", "event_time": "00:35"},
                {"traffic": "Padat", "location": "Pelabuhan Merak", "event_date": "2025-03-28", "event_time": "18:00"},
            ]
        return []
    monkeypatch.setattr(db, "query", fake_query)
    assert normalizer.resolve_traffic_from_database("Pelabuhan Merak", "2025-03-28", "00:35") == "Normal Lancar"


def test_enrichment_marks_unambiguous_daily_traffic_source(monkeypatch):
    from app.services import metadata_normalization as normalizer
    monkeypatch.setattr(normalizer, "resolve_traffic_from_database", lambda *args: None)
    monkeypatch.setattr(normalizer, "resolve_daily_traffic_from_database", lambda *args: "Normal Lancar")
    result = normalizer.enrich_monitoring_metadata({
        "location": "Pelabuhan Merak", "date": "2025-03-28", "time": "00:35",
        "traffic": "Menunggu Analisis AI",
    })
    assert result["traffic_condition"] == "Normal Lancar"
    assert result["traffic_condition_source"] == "sqlite_unambiguous_day_match"
