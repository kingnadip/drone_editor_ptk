from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo


def _dashboard(monkeypatch, tmp_path, *, now, rows=(), youtube_videos=(), report_jobs=(), strategy_rows=()):
    from app.services import monitoring_dashboard as md
    from app.api import routes_sources
    from app.downloader import config as downloader_config

    names = ["Node A", "Node B", "Node C"]
    aliases = {md.key(name): name for name in names}
    cfg = {
        "timezone": "Asia/Jakarta",
        "stale_hours": 3,
        "grace_minutes": 20,
        "hourly_grace_minutes": 20,
        "hourly_monitor_all_nodes": True,
        "nodes": names,
        "priority": [],
        "critical": [],
        "aliases": {},
    }
    monkeypatch.setattr(md, "config", lambda: cfg)
    monkeypatch.setattr(md, "lookup", lambda _cfg: (names, aliases))
    strategy_query = {}
    def query(sql, *args, **_kwargs):
        if "uaip_strategy_source_records" in str(sql):
            strategy_query["sql"] = str(sql)
            strategy_query["args"] = args[0] if args else None
            return list(strategy_rows)
        return list(rows)
    monkeypatch.setattr(md.db, "query", query)
    monkeypatch.setattr(md, "_test_strategy_query_capture", strategy_query, raising=False)
    monkeypatch.setattr(downloader_config, "load_settings",
                        lambda: SimpleNamespace(history_dir=tmp_path))
    monkeypatch.setattr(routes_sources, "_config", lambda: {
        "youtube": {"videos": list(youtube_videos), "sources": []}
    })
    monkeypatch.setattr(routes_sources, "_report_video_jobs",
                        lambda: {str(i): job for i, job in enumerate(report_jobs)})
    return md.dashboard(now=now)


def test_hourly_missing_alert_waits_until_twenty_minute_grace(monkeypatch, tmp_path):
    zone = ZoneInfo("Asia/Jakarta")
    before = _dashboard(monkeypatch, tmp_path,
                        now=datetime(2026, 12, 5, 12, 19, tzinfo=zone))
    assert before["hourly_monitoring"]["enabled"] is False
    assert not any(a["type"] == "hourly_missing_video" for a in before["alerts"])

    after = _dashboard(monkeypatch, tmp_path,
                       now=datetime(2026, 12, 5, 12, 20, tzinfo=zone))
    missing = [a for a in after["alerts"] if a["type"] == "hourly_missing_video"]
    assert {a["node"] for a in missing} == {"Node A", "Node B", "Node C"}
    assert all(a["event_date"] == "2026-12-05" and a["hour"] == 11 for a in missing)
    assert after["hourly_monitoring"]["checked_hour"] == "2026-12-05 11:00"


def test_hourly_monitoring_counts_database_event_and_live_stream_as_reports(monkeypatch, tmp_path):
    zone = ZoneInfo("Asia/Jakarta")
    row = {
        "id": 1, "path": str(tmp_path / "node-a.mp4"), "location_name": "Node A",
        "event_date": "2026-12-05", "event_time": "11:30",
        "source_meta_json": "{}", "metadata_json": "{}",
        "exported": 0, "failed": 0, "export_failed": 0,
    }
    live = {
        "video_id": "abcdefghijk", "is_live_now": True,
        "published_at": "2026-12-05T11:10:00+07:00",
        "monitoring_metadata": {},
        "node_identity": {
            "status": "identified", "confidence": 0.95, "threshold": 0.85,
            "node_name": "Node B", "ambiguous": False,
        },
    }
    report = _dashboard(
        monkeypatch, tmp_path, now=datetime(2026, 12, 5, 12, 20, tzinfo=zone),
        rows=[row], youtube_videos=[live],
    )
    missing = {a["node"] for a in report["alerts"] if a["type"] == "hourly_missing_video"}
    assert missing == {"Node C"}


def test_postgresql_strategy_mirror_contributes_reported_hour_without_local_video(monkeypatch, tmp_path):
    zone = ZoneInfo("Asia/Jakarta")
    strategy = {
        "source_id": "pg-source-1", "video_id": "abcdefghijk",
        "event_date": "2026-12-05", "event_time": "11:35", "timezone": "WIB",
        "location_normalized": "Node B", "location_raw": "Node B",
        "title": "Laporan live Node B", "link_live": "https://youtu.be/abcdefghijk",
        "deleted": 0,
    }
    report = _dashboard(
        monkeypatch, tmp_path, now=datetime(2026, 12, 5, 12, 20, tzinfo=zone),
        strategy_rows=[strategy],
    )
    from app.services import monitoring_dashboard as md
    by_name = {row["name"]: row for row in report["rows"]}
    assert "event_date>=? AND event_date<?" in md._test_strategy_query_capture["sql"]
    assert md._test_strategy_query_capture["args"] == ("2026-12-05", "2026-12-06")
    assert by_name["Node B"]["reported_hours"][11] == 1
    assert by_name["Node B"]["hours"][11] == 0
    assert by_name["Node B"]["links_by_hour"][11][0]["url"] == "https://youtu.be/abcdefghijk"
    missing = {a["node"] for a in report["alerts"] if a["type"] == "hourly_missing_video"}
    assert missing == {"Node A", "Node C"}


def test_telegram_hourly_alert_dedupe_is_per_node_and_hour(monkeypatch, tmp_path):
    from app.services import telegram_alerts

    monkeypatch.setenv("DVP_UAIP_DB", str(tmp_path / "telegram-hourly.sqlite3"))
    monkeypatch.setattr(telegram_alerts, "status",
                        lambda: {"enabled": True, "configured": True})
    queued = []
    monkeypatch.setattr(telegram_alerts, "enqueue_message",
                        lambda text, **kwargs: queued.append((text, kwargs)))
    report = {
        "date": "2026-12-05", "timezone": "Asia/Jakarta",
        "alerts": [
            {"node": "Node A", "type": "hourly_missing_video", "event_date": "2026-12-05",
             "hour": 11, "grace_minutes": 20},
            {"node": "Node A", "type": "hourly_missing_video", "event_date": "2026-12-05",
             "hour": 12, "grace_minutes": 20},
        ],
    }
    telegram_alerts.reconcile(report)
    assert len(queued) == 1
    text, kwargs = queued[0]
    assert "11:00–12:00" in text and "12:00–13:00" in text
    assert "toleransi 20 menit" in text
    assert len(kwargs["delivery_keys"]) == 2



def test_live_stream_without_start_timestamp_does_not_mask_missing_previous_hour(monkeypatch, tmp_path):
    zone = ZoneInfo("Asia/Jakarta")
    live_without_start = {
        "video_id": "lmnopqrstuv", "is_live_now": True,
        "monitoring_metadata": {},
        "node_identity": {
            "status": "identified", "confidence": 0.95, "threshold": 0.85,
            "node_name": "Node B", "ambiguous": False,
        },
    }
    report = _dashboard(
        monkeypatch, tmp_path, now=datetime(2026, 12, 5, 12, 20, tzinfo=zone),
        youtube_videos=[live_without_start],
    )
    missing = {a["node"] for a in report["alerts"] if a["type"] == "hourly_missing_video"}
    assert "Node B" in missing



def test_whatsapp_parser_report_job_satisfies_the_hourly_report_check(monkeypatch, tmp_path):
    zone = ZoneInfo("Asia/Jakarta")
    report_job = {
        "job_id": "wa-report-1", "status": "queued_source_discovery",
        "report_metadata": {
            "location": "Node C", "date": "2026-12-05",
            "time": "11:40", "timezone": "WIB",
        },
    }
    report = _dashboard(
        monkeypatch, tmp_path, now=datetime(2026, 12, 5, 12, 20, tzinfo=zone),
        report_jobs=[report_job],
    )
    missing = {a["node"] for a in report["alerts"] if a["type"] == "hourly_missing_video"}
    assert missing == {"Node A", "Node B"}



def test_live_stream_spanning_previous_hour_satisfies_that_hour(monkeypatch, tmp_path):
    zone = ZoneInfo("Asia/Jakarta")
    live = {
        "video_id": "live-spanning-hours", "is_live_now": True,
        "published_at": "2026-12-05T11:10:00+07:00",
        "monitoring_metadata": {},
        "node_identity": {
            "status": "identified", "confidence": 0.95, "threshold": 0.85,
            "node_name": "Node B", "ambiguous": False,
        },
    }
    report = _dashboard(
        monkeypatch, tmp_path, now=datetime(2026, 12, 5, 13, 20, tzinfo=zone),
        youtube_videos=[live],
    )
    missing = {a["node"] for a in report["alerts"] if a["type"] == "hourly_missing_video"}
    assert missing == {"Node A", "Node C"}


def test_live_started_after_completed_hour_does_not_satisfy_that_hour(monkeypatch, tmp_path):
    zone = ZoneInfo("Asia/Jakarta")
    live = {
        "video_id": "live-started-after-window", "is_live_now": True,
        "published_at": "2026-12-05T12:05:00+07:00",
        "monitoring_metadata": {},
        "node_identity": {
            "status": "identified", "confidence": 0.95, "threshold": 0.85,
            "node_name": "Node B", "ambiguous": False,
        },
    }
    report = _dashboard(
        monkeypatch, tmp_path, now=datetime(2026, 12, 5, 12, 20, tzinfo=zone),
        youtube_videos=[live],
    )
    missing = {a["node"] for a in report["alerts"] if a["type"] == "hourly_missing_video"}
    assert missing == {"Node A", "Node B", "Node C"}



def test_whatsapp_parser_failure_becomes_an_operator_alert(monkeypatch, tmp_path):
    zone = ZoneInfo("Asia/Jakarta")
    failed_job = {
        "job_id": "wa-report-failed", "status": "failed",
        "report_metadata": {
            "location": "Node C", "date": "2026-12-05",
            "time": "11:40", "timezone": "WIB",
        },
    }
    report = _dashboard(
        monkeypatch, tmp_path, now=datetime(2026, 12, 5, 12, 20, tzinfo=zone),
        report_jobs=[failed_job],
    )
    assert any(a["node"] == "Node C" and a["type"] == "report_intake_failure"
               for a in report["alerts"])



def test_telegram_reports_whatsapp_parser_failure_explicitly(monkeypatch, tmp_path):
    from app.services import telegram_alerts

    monkeypatch.setenv("DVP_UAIP_DB", str(tmp_path / "telegram-wa.sqlite3"))
    monkeypatch.setattr(telegram_alerts, "status",
                        lambda: {"enabled": True, "configured": True})
    queued = []
    monkeypatch.setattr(telegram_alerts, "enqueue_message",
                        lambda text, **kwargs: queued.append((text, kwargs)))
    telegram_alerts.reconcile({
        "date": "2026-12-05", "timezone": "Asia/Jakarta",
        "alerts": [{"node": "Node C", "type": "report_intake_failure",
                    "stage": "whatsapp_report_intake"}],
    })
    assert len(queued) == 1
    assert "parser/laporan WhatsApp gagal diproses" in queued[0][0]
