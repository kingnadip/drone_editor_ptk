from app.api import routes_sources
from app.downloader.naming import build_base_name, standard_base_from_metadata
from app.services.media_library_service import _auto_node_day_key, _location_candidate_from_text, _resolve_node_name
from app.services.monitoring_intelligence import format_canonical_title, normalize_monitoring_title
from app.services.node_naming import identify_node_in_title, is_organization_label, normalize_transport_node_name


def test_node_identity_85_is_sufficient_for_download_without_traffic_analysis():
    source = {"node_keywords": ["Pelabuhan Ketapang"], "rights_confirmed": True,
              "auto_download_youtube": True}
    item = {"title": "Pel. Ketapang | 27 November 2026 | 08:30 WIB", "video_id": "sample-1"}
    fast = routes_sources._youtube_fast_keyword_screening(item, source)
    gate = routes_sources._title_gate_evidence(item, source)
    screening = routes_sources._youtube_metadata_screening(item, source)
    eligible, detail = routes_sources._youtube_pipeline_eligibility(
        {**item, "metadata_screening": screening}, source)

    assert fast["eligible"] is True
    assert fast["node_identity_accepted"] is True
    assert fast["node_identity_confidence"] >= 0.85
    assert fast["traffic_analysis_required"] is False
    assert gate["node_identity_accepted"] is True
    assert screening["pipeline_eligible"] is True
    assert eligible is True
    assert detail["accepted_by_node_identity"] is True
    assert detail["node_identity_threshold"] == 0.85


def test_node_name_can_be_accepted_when_event_time_or_traffic_is_missing():
    source = {"node_keywords": ["Pelabuhan Ketapang"]}
    item = {"title": "Pelab. Ketapang CCTV drone", "video_id": "sample-2"}
    routes_sources._apply_canonical_youtube_identity(item, source)
    assert item["node_identity_status"] == "identified"
    assert item["canonical_title_status"] == "identified"
    assert item["metadata_completeness_status"] == "incomplete"
    assert item["standard_filename"].startswith("TanggalBelumTeridentifikasi_WaktuBelumTeridentifikasi_Pelabuhan Ketapang_")
    assert "Tidak Teridentifikasi" in item["standard_filename"]


def test_video_title_identity_is_not_blocked_by_channel_or_source_location_master():
    source = {"node_keywords": ["Pelabuhan Ketapang"], "location_label": "BPTD Jatim",
              "label": "LST-BPTD-BALI", "channel_title": "LST-BPTD-BALI"}
    item = {"title": "Pelabuhan Merak | 27 November 2026 | 08:30 WIB",
            "channel_title": "LST-BPTD-BALI", "uploader": "BPTD Bali"}
    result = routes_sources._identify_youtube_node_from_title(item["title"], item, source)
    assert result["identified"] is True
    assert result["node_name"] == "Pelabuhan Merak"
    assert result["matched_alias"] is None
    assert routes_sources._youtube_node_match_accepted(result, item, source) is True
    fast = routes_sources._youtube_fast_keyword_screening(item, source)
    assert fast["node_identity_accepted"] is True
    assert fast["status"] == "node_identity_85_match"


def test_typo_score_is_not_inflated_to_100_percent_and_still_passes_85_percent():
    result = identify_node_in_title("Pelabuhan Ketapangg", node_keywords=["Pelabuhan Ketapang"])
    assert result["identified"] is True
    assert 0.85 <= result["confidence"] < 1.0


def test_alias_and_facility_abbreviations_resolve_to_canonical_node_names():
    cases = {
        "Pel. Ketapang": "Pelabuhan Ketapang",
        "Pelab. Gilimanuk": "Pelabuhan Gilimanuk",
        "Sta. Gambir": "Stasiun Gambir",
        "Jl. Tol Cipali": "Jalan Tol Cipali",
        "RA KM 57": "Rest Area KM 57",
        "RestArea KM57 CCTV": "Rest Area KM 57",
        "UPT Terminal Purabaya": "Terminal Purabaya",
    }
    for raw, expected in cases.items():
        assert normalize_transport_node_name(raw) == expected


def test_upt_and_institution_names_never_become_node_or_file_location():
    for value in ("BPTD Jatim", "UPT BPTD Jatim", "Balai Pengelola Transportasi Darat Jawa Timur"):
        assert normalize_transport_node_name(value) == ""
        assert is_organization_label(value) is True
    assert build_base_name(None, None, "BPTD Jatim", None).endswith("_SimpulBelumTeridentifikasi_Tidak Teridentifikasi")
    assert standard_base_from_metadata({"location_label": "UPT BPTD Jatim"}).endswith(
        "_SimpulBelumTeridentifikasi_Tidak Teridentifikasi")
    assert _auto_node_day_key({"location": "UPT BPTD Jatim", "node_name": "UPT BPTD Jatim"})[0] == "Simpul Belum Teridentifikasi"


def test_real_node_suffix_survives_publisher_prefix_and_media_library_uses_canonical_spelling():
    assert normalize_transport_node_name("BPTD Kelas II Jawa Timur Pelabuhan Ketapang") == "Pelabuhan Ketapang"
    assert _location_candidate_from_text("21.03_19.00_Pel Ketapang_Lancar.mp4") == "Pelabuhan Ketapang"
    assert _location_candidate_from_text("BPTD Jatim - laporan Pelabuhan Ketapang.mp4") == "Pelabuhan Ketapang"
    assert _location_candidate_from_text("UPT BPTD Jatim") is None
    assert _location_candidate_from_text("RA KM 57 CCTV.mp4") == "Rest Area KM 57"
    assert _resolve_node_name({"source_filename": "BPTD Jatim - laporan.mp4",
                               "location": "Pel. Ketapang"}) == "Pelabuhan Ketapang"


def test_previous_pending_queue_is_reactivated_after_85_percent_identity_match():
    queue_item = {"queue_status": "pending_identity_review", "next_attempt_at": None,
                  "identity_review_deferred": True, "last_error": "old no-match"}
    item = {"node_identity": {"status": "identified"},
            "analysis_eligibility": {"accepted_by_node_identity": True,
                                     "node_identity_confidence": 0.91}}
    assert routes_sources._reactivate_accepted_youtube_queue_item(queue_item, item) is True
    assert queue_item["queue_status"] == "queued"
    assert queue_item["next_attempt_at"]
    assert "identity_review_deferred" not in queue_item
    assert "last_error" not in queue_item
    assert queue_item["queue_reactivated_by_identity"]["confidence"] == 0.91


def test_identity_and_event_metadata_completeness_are_separate_in_canonical_formatter():
    title = format_canonical_title("Simpul Belum Teridentifikasi", None, None, None)
    assert title.startswith("Simpul Belum Teridentifikasi | ")
    parsed = normalize_monitoring_title("Pel. Ketapang CCTV")
    assert parsed["node_name"] == "Pelabuhan Ketapang"
    assert parsed["node_identity_accepted"] is True
    assert parsed["canonical_title_complete"] is False


def test_new_discovery_row_is_queued_immediately_at_85_without_waiting_for_traffic_analysis():
    source = {"node_keywords": ["Pelabuhan Ketapang"], "rights_confirmed": True,
              "auto_download_youtube": True}
    item = {"title": "Pel. Ketapang CCTV", "source_title_raw": "Pel. Ketapang CCTV",
            "video_id": "fresh-queue-85"}
    routes_sources._apply_canonical_youtube_identity(item, source)
    item["metadata_screening"] = routes_sources._youtube_metadata_screening(item, source)
    eligibility = routes_sources._prepare_youtube_intake_eligibility(item, source)
    assert eligibility["eligible"] is True
    assert eligibility["accepted_by_node_identity"] is True
    assert eligibility["node_identity_confidence"] >= 0.85
    assert eligibility["traffic_analysis_required_before_download"] is False
    assert item["fast_keyword_screening"]["traffic_analysis_required"] is False


def test_old_pending_identity_queue_is_rechecked_without_source_rediscovery():
    source = {"node_keywords": ["Pelabuhan Ketapang"]}
    queue = {("src-1", "old-pending"): {
        "video_id": "old-pending", "title": "Pel. Ketapang CCTV",
        "source_title_raw": "Pel. Ketapang CCTV",
        "queue_status": "pending_identity_review", "next_attempt_at": None,
        "identity_review_deferred": True,
    }}
    count = routes_sources._reactivate_pending_youtube_identity_queue(queue, "src-1", source)
    row = queue[("src-1", "old-pending")]
    assert count == 1
    assert row["queue_status"] == "queued"
    assert row["analysis_eligibility"]["accepted_by_node_identity"] is True
    assert row["analysis_eligibility"]["traffic_analysis_required_before_download"] is False
    assert row["queue_reactivated_by_identity"]["confidence"] >= 0.85


def test_source_location_label_normalizer_rejects_upt_channel_but_keeps_node():
    assert routes_sources._canonical_transport_location_label(
        "BPTD Kelas II Jawa Timur Pelabuhan Ketapang") == "Pelabuhan Ketapang"
    assert routes_sources._canonical_transport_location_label("UPT BPTD Jatim") == ""
    assert routes_sources._canonical_transport_location_label("Channel Pantauan Merak") == ""
    assert routes_sources._canonical_transport_location_label("Merak", allow_unmarked=True) == "Merak"


def test_source_identity_references_do_not_promote_upt_or_channel_label_to_node():
    refs = routes_sources._source_identity_references({
        "location_label": "UPT BPTD Jatim", "node_name": "BPTD Jatim",
        "label": "Channel Pantauan Merak", "node_keywords": ["BPTD Jatim", "MERAK"],
        "report_metadata": {"location": "BPTD Kelas II Jawa Timur Pelabuhan Ketapang"},
    })
    assert "UPT BPTD Jatim" not in refs
    assert "BPTD Jatim" not in refs
    assert "Pelabuhan Ketapang" in refs
    assert "MERAK" in refs


def test_report_source_match_ignores_organization_only_location_label():
    result = routes_sources._report_source_name_match(
        {"title": "Video kondisi jalan hari ini", "channel_title": "Channel Pantauan Merak"},
        {"location_label": "UPT BPTD Jatim", "label": "UPT BPTD Jatim"},
    )
    assert result["matched"] is False
    assert result["reference_name"] is None


def test_downloader_metadata_normalizes_publisher_prefix_but_rejects_upt_only():
    from app.services.batch_service import info_from_download
    assert info_from_download({"location": "BPTD Kelas II Jawa Timur Pelabuhan Ketapang"})[
        "location_name"] == "Pelabuhan Ketapang"
    assert info_from_download({"location": "UPT BPTD Jatim"}) == {}


def test_node_registry_normalizer_keeps_aliases_but_rejects_publisher_and_channel_labels():
    assert routes_sources._canonical_node_alias_value("pel. ketapang") == "Pelabuhan Ketapang"
    assert routes_sources._canonical_node_alias_value("merak") == "Merak"
    assert routes_sources._canonical_node_alias_value("UPT BPTD Jatim") == ""
    assert routes_sources._canonical_node_alias_value("Channel Pantauan Merak") == ""


def test_first_discovery_classification_puts_85_percent_node_match_in_download_queue():
    source = {"node_keywords": ["Pelabuhan Ketapang"]}
    item = {"title": "Pel. Ketapangg CCTV", "video_id": "fresh-route-decision"}
    routes_sources._apply_canonical_youtube_identity(item, source)
    decision, eligibility = routes_sources._youtube_initial_intake_decision(item, source)
    assert decision == "accepted_for_download_queue"
    assert eligibility["accepted_by_node_identity"] is True
    assert eligibility["node_identity_confidence"] >= 0.85
    assert eligibility["traffic_analysis_required_before_download"] is False


def test_legacy_source_config_is_migrated_to_canonical_physical_nodes(monkeypatch):
    config = {
        "youtube": {
            "enabled": True,
            "node_keywords": ["pel. ketapang", "UPT BPTD Jatim", "Channel Pantauan Merak"],
            "sources": [{
                "source_id": "legacy-source", "scope": "streams", "source_url": "",
                "label": "Channel Pantauan Merak", "location_label": "UPT BPTD Jatim",
                "node_keywords": ["BPTD Kelas II Jawa Timur Pelabuhan Ketapang", "UPT BPTD Jatim", "merak"],
                "download_preferences_rev20": True, "download_delay_seconds": 8,
                "max_downloads_per_run": 25, "max_channel_playlists": 1000,
                "poll_interval_minutes": 5, "max_scan": 0,
            }],
            "videos": [], "channels": [], "max_downloads_per_hour": 30,
        },
        "institution": {}, "folder": {},
    }
    saved = []
    monkeypatch.setattr(routes_sources, "_read_json", lambda name, default: config if name == "config.json" else default)
    monkeypatch.setattr(routes_sources, "_write_json", lambda name, value: saved.append((name, value)))

    migrated = routes_sources._config()
    source = migrated["youtube"]["sources"][0]
    assert migrated["youtube"]["node_keywords"] == ["Pelabuhan Ketapang"]
    assert source["node_keywords"] == ["Pelabuhan Ketapang", "Merak"]
    assert source["location_label"] == ""
    assert source["label"] == "Channel Pantauan Merak"
    assert saved and saved[-1][0] == "config.json"


def test_central_normalizer_rejects_publisher_context_but_extracts_node_after_it():
    assert normalize_transport_node_name("Channel Pantauan Merak") == ""
    assert normalize_transport_node_name("CCTV Drone Pelabuhan Ketapang") == "Pelabuhan Ketapang"
    assert normalize_transport_node_name("Channel Pantauan Rest Area KM57") == "Rest Area KM 57"
    assert normalize_transport_node_name("RestAreaKM57") == "Rest Area KM 57"
    assert normalize_transport_node_name("Antrean di Pelabuhan Merak") == "Pelabuhan Merak"
    assert normalize_transport_node_name("Kondisi lalu lintas di Terminal Purabaya") == "Terminal Purabaya"
    assert normalize_transport_node_name("Pelabuhan Ketapang kondisi lalu lintas padat") == "Pelabuhan Ketapang"
    assert normalize_transport_node_name("Pelabuhan Ketapang lalu lintas") == "Pelabuhan Ketapang"
    assert normalize_transport_node_name("RA Kartini") == "RA Kartini"


def test_youtube_identity_inputs_exclude_publisher_only_fields_and_keep_physical_suffix():
    aliases, alias_map, canonical = routes_sources._youtube_node_identity_inputs(
        {"report_metadata": {"location": "UPT BPTD Jatim"}},
        {"location_label": "BPTD Kelas II Jawa Timur Pelabuhan Ketapang",
         "label": "Channel Pantauan Merak", "node_keywords": ["UPT BPTD Jatim", "pel. ketapang"]},
    )
    assert "UPT BPTD Jatim" not in aliases
    assert "Pelabuhan Ketapang" in aliases
    assert all("Channel Pantauan" not in value for value in aliases)
    assert canonical is None


def test_title_preamble_does_not_block_matching_against_source_node_master():
    from app.api.routes_sources import _identify_youtube_node_from_title, _youtube_node_match_accepted, _youtube_initial_intake_decision
    item = {"title": "Antrean di Pelabuhan Merak | Jumat, 27 November 2026 | 08.30 WIB"}
    source = {"node_keywords": ["MERAK"], "location_label": "Pelabuhan Penyeberangan Merak"}
    identity = _identify_youtube_node_from_title(item["title"], item, source)
    assert identity["identified"] is True
    assert identity["node_name"] == "Pelabuhan Penyeberangan Merak"
    assert identity["confidence"] >= 0.85
    assert _youtube_node_match_accepted(identity, item, source) is True
    decision, eligibility = _youtube_initial_intake_decision(item, source)
    assert decision == "accepted_for_download_queue"
    assert eligibility["traffic_analysis_required_before_download"] is False


def test_user_transport_abbreviations_expand_to_full_canonical_names():
    cases = {
        "JA Pantura": "Jalan Arteri Pantura",
        "JT Cipali": "Jalan Tol Cipali",
        "GT Cikampek Utama": "Gerbang Tol Cikampek Utama",
        "RA KM 57": "Rest Area KM 57",
        "TTA Pulogebang": "Terminal Tipe A Pulogebang",
        "TTB Mengwi": "Terminal Tipe B Mengwi",
        "TTC Cibinong": "Terminal Tipe C Cibinong",
    }
    for raw, expected in cases.items():
        assert normalize_transport_node_name(raw) == expected


def test_explicit_video_node_overrides_unrelated_source_master():
    item = {"title": "Pelabuhan Gilimanuk - Bali | Selasa, 7 April 2026 | 12.45 WITA | Menunggu Analisis AI"}
    source = {"canonical_node_name": "Pelabuhan Ketapang", "node_keywords": ["Pelabuhan Ketapang"]}
    fields = routes_sources._youtube_event_fields(item, source)
    assert fields["location"] == "Pelabuhan Gilimanuk - Bali"
    assert fields["date"] == "2026-04-07"
    assert fields["time"] == "12:45"
    assert fields["timezone"] == "WITA"


def test_playlist_container_does_not_wait_for_channel_or_location_matching():
    result = routes_sources._playlist_relevance(
        {"title": "Drone Aerial Compilation", "url": "https://www.youtube.com/playlist?list=PL123"},
        {"location_label": "UPT BPTD Jatim", "node_keywords": ["Pelabuhan Ketapang"]})
    assert result["relevant"] is True
    assert result["stage"] == "container_registered"
    assert result["sampled_items"] == 0


def test_rev116_gilimanuk_title_is_download_eligible_without_channel_or_node_registry_match():
    source = {
        "label": "LST-BPTD-BALI", "channel_title": "LST-BPTD-BALI",
        "location_label": "BPTD Bali", "node_keywords": [],
        "auto_download_youtube": True, "rights_confirmed": True,
    }
    item = {
        "title": "Pelabuhan Gilimanuk - Bali | Selasa, 7 April 2026 | 12.45 WITA | Menunggu Analisis AI",
        "source_title_raw": "Pelabuhan Gilimanuk - Bali | Selasa, 7 April 2026 | 12.45 WITA | Menunggu Analisis AI",
        "video_id": "yN64VNE6hGM", "channel_title": "LST-BPTD-BALI",
    }
    routes_sources._apply_canonical_youtube_identity(item, source)
    item["metadata_screening"] = routes_sources._youtube_metadata_screening(item, source)
    decision, eligibility = routes_sources._youtube_initial_intake_decision(item, source)
    assert item["node_identity_status"] == "identified"
    assert item["node_identity"]["node_name"].startswith("Pelabuhan Gilimanuk")
    assert decision == "accepted_for_download_queue"
    assert eligibility["accepted_by_node_identity"] is True
    assert eligibility["traffic_analysis_required_before_download"] is False


def test_rev116_pending_title_gate_uses_canonical_identity_even_if_legacy_gate_is_empty():
    item = {
        "title": "Pelabuhan Ketapang | Jumat, 3 April 2026 | 14.30 WIB",
        "node_identity": {"status": "identified", "node_name": "Pelabuhan Ketapang", "confidence": 0.90},
        "metadata_screening": {"title_gate": {}, "name_match": {}, "metadata_match": False},
    }
    ok, details = routes_sources._youtube_pipeline_eligibility(item, {})
    assert ok is True
    assert details["accepted_by_title"] is True
    assert details["basis"] == "title_node_name_match"


def test_rev117_reconciles_legacy_pending_title_identity_before_ui_queue_projection(monkeypatch):
    title = "Pelabuhan Gilimanuk - Bali | Selasa, 7 April 2026 | 12.45 WITA | Menunggu Analisis AI"
    video = {"video_id": "yN64VNE6hGM", "source_id": "source-1", "title": title,
             "source_title_raw": title, "download_status": "pending_identity_review"}
    queue = [{"video_id": "yN64VNE6hGM", "source_id": "source-1",
              "title": title, "queue_status": "pending_identity_review"}]
    writes = {}
    monkeypatch.setattr(routes_sources, "_read_json",
                        lambda name, default=None: queue if name == "youtube_download_queue.json" else (default if default is not None else []))
    monkeypatch.setattr(routes_sources, "_write_json", lambda name, value: writes.__setitem__(name, value))
    monkeypatch.setattr(routes_sources.db, "query", lambda *args, **kwargs: [])
    monkeypatch.setattr(routes_sources.db, "scalar", lambda *args, **kwargs: 0)
    cfg = {"youtube": {"sources": [{"source_id": "source-1", "rights_confirmed": True,
                                      "auto_download_youtube": True}], "videos": [video]}}

    routes_sources._reconcile_youtube_inventory_download_state(cfg)

    assert video["node_identity_status"] == "identified"
    assert video["download_status"] == "queued_for_download"
    assert queue[0]["queue_status"] == "queued"
    assert "tanpa menunggu" in queue[0]["download_message"] or "antrean unduhan" in queue[0]["download_message"].lower()
    assert writes["youtube_download_queue.json"] == queue


def test_rev117_identity_reconciliation_keeps_rights_as_separate_gate(monkeypatch):
    title = "Pelabuhan Ketapang | Jumat, 3 April 2026 | 14.30 WIB | Menunggu Analisis AI"
    video = {"video_id": "rRoqRoae-hk", "source_id": "source-2", "title": title,
             "source_title_raw": title, "download_status": "pending_identity_review"}
    queue = [{"video_id": "rRoqRoae-hk", "source_id": "source-2",
              "title": title, "queue_status": "pending_identity_review"}]
    monkeypatch.setattr(routes_sources, "_read_json",
                        lambda name, default=None: queue if name == "youtube_download_queue.json" else (default if default is not None else []))
    monkeypatch.setattr(routes_sources, "_write_json", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes_sources.db, "query", lambda *args, **kwargs: [])
    monkeypatch.setattr(routes_sources.db, "scalar", lambda *args, **kwargs: 0)
    cfg = {"youtube": {"sources": [{"source_id": "source-2", "rights_confirmed": False,
                                      "auto_download_youtube": False}], "videos": [video]}}

    routes_sources._reconcile_youtube_inventory_download_state(cfg)

    assert video["node_identity_status"] == "identified"
    assert video["download_status"] == "awaiting_rights_confirmation"
    assert queue[0]["queue_status"] == "awaiting_rights_confirmation"
    assert "bukan menunggu bukti identitas" in queue[0]["download_message"]


def test_rev117_source_manager_url_list_sends_single_video_to_shared_one_shot_worker(monkeypatch):
    import asyncio
    import io
    from fastapi import UploadFile

    jobs = {}
    writes = {}
    monkeypatch.setattr(routes_sources, "_config", lambda: {"youtube": {"sources": [], "node_keywords": []}})
    monkeypatch.setattr(routes_sources, "_write_json", lambda name, value: writes.__setitem__(name, value))
    monkeypatch.setattr(routes_sources, "_report_video_jobs", lambda: jobs)
    monkeypatch.setattr(routes_sources, "_persist_report_video_job", lambda job_id, row: True)
    monkeypatch.setattr(routes_sources, "_schedule_report_video_job", lambda job_id: True)

    upload = UploadFile(filename="sources.txt", file=io.BytesIO(
        b"https://www.youtube.com/live/yN64VNE6hGM?si=example\n"))
    result = asyncio.run(routes_sources.import_youtube_source_list(
        file=upload, date_from="", date_to="", scope="auto", poll_interval_minutes=10,
        enabled=True, rights_confirmed=True, auto_download_youtube=True,
        resolve_channel_names=False))

    assert result["one_shot_video_urls"] == 1
    assert result["one_shot_jobs_queued"] == 1
    assert result["one_shot_waiting_rights"] == 0
    assert len(result["one_shot_job_ids"]) == 1
    job = next(iter(jobs.values()))
    assert job["video_id"] == "yN64VNE6hGM"
    assert job["rights_confirmed"] is True
    assert "url" not in job and "watch_url" not in job
    assert job["source"] == "source_manager_import_list"


def test_rev117_whatsapp_parser_preview_autofills_node_date_weekday_time_and_timezone():
    from app.downloader.parser import parse_report

    parsed = parse_report(
        "Pelabuhan Gilimanuk - Bali | Selasa, 7 April 2026 | 12.45 WITA | Menunggu Analisis AI\n"
        "https://www.youtube.com/live/yN64VNE6hGM?si=example"
    )
    entry = parsed.entries[0]
    assert entry.location == "Pelabuhan Gilimanuk - Bali"
    assert entry.date == "2026-04-07"
    assert entry.time == "12:45"
    assert entry.timezone == "WITA"
    assert entry.recognition_status == "identified"
    assert entry.canonical_title_complete is True
    assert entry.video_id == "yN64VNE6hGM"
