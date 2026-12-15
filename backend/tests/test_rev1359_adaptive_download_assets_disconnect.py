from __future__ import annotations

import inspect
import threading
from pathlib import Path
from types import SimpleNamespace


def test_best_available_quality_is_default_and_explicit_cap_remains_available():
    from app.downloader.ytdlp import build_format_selector
    assert "height<=1080" in build_format_selector(0) and "bestvideo/best" not in build_format_selector(0)
    assert "height<=1080" in build_format_selector(1080)


def test_filename_event_metadata_extracts_indonesian_date_and_time_range():
    from app.compiler.media import _event_metadata
    meta = _event_metadata("H-6_19 Des 2025_13.00-13.10 WIB.mp4", {})
    assert meta["event_date"] == "2025-12-19"
    assert meta["event_time"] == "13:00–13:10"
    assert meta["timezone"] == "WIB"


def test_builtin_shape_assets_are_real_text_free_png_assets():
    from app.compiler import assets
    rows = assets.list_assets()
    shapes = [row for row in rows if row["category"] == "shape"]
    assert len(shapes) >= 8
    assert all(row["filename"].endswith(".png") for row in shapes)
    assert all("text" not in row["name"].casefold() for row in shapes)


def test_daily_bridge_allows_scene_templates_in_compiler_drafts():
    from app.compiler import daily_bridge
    source = inspect.getsource(daily_bridge.make_project)
    assert "Scene tambahan belum didukung" not in source
    assert "daily_layers(settings,node,day,hour,item,project=p)" in source


def test_telegram_disconnect_marker_overrides_environment_fallback(tmp_path, monkeypatch):
    from app.services import telegram_alerts as tg
    marker = tmp_path / "telegram.disconnected.json"
    marker.write_text('{"disconnected":true}', encoding="utf-8")
    monkeypatch.setattr(tg, "_disconnect_marker", lambda: marker)
    monkeypatch.setenv("DVP_TELEGRAM_TOKEN", "123456:SECRET")
    monkeypatch.setenv("DVP_TELEGRAM_CHAT_ID", "-100123")
    monkeypatch.setenv("DVP_TELEGRAM_ENABLED", "1")
    assert tg._credentials() == ("", "", False)


def test_telegram_disconnect_erases_dpapi_and_keeps_alert_history(tmp_path, monkeypatch):
    from app.services import telegram_alerts as tg
    monkeypatch.setattr(tg, "resolve_storage_layout", lambda: SimpleNamespace(secrets=tmp_path))
    monkeypatch.setattr(tg, "_disconnect_marker", lambda: tmp_path / "telegram.disconnected.json")
    (tmp_path / "telegram.dpapi.json").write_text('{"token":"secret","chat":"-1"}', encoding="utf-8")
    result = tg.disconnect()
    assert result["disconnected"] is True
    assert result["local_alert_history_preserved"] is True
    assert not (tmp_path / "telegram.dpapi.json").exists()
    assert (tmp_path / "telegram.disconnected.json").is_file()


def test_strategy_disconnect_removes_only_connection_file_and_preserves_local_state(tmp_path, monkeypatch):
    from app.services import strategy_postgres as strategy
    secret = tmp_path / "strategy.dpapi.json"
    secret.write_text('{"encrypted_password":"opaque"}', encoding="utf-8")
    monkeypatch.setattr(strategy, "_file", lambda: secret)
    monkeypatch.setattr(strategy, "_THREAD", None)
    monkeypatch.setattr(strategy, "_STOP", threading.Event())
    monkeypatch.setattr(strategy, "_WAKE", threading.Event())
    result = strategy.disconnect()
    assert result["disconnected"] is True
    assert result["local_history_preserved"] is True
    assert result["queued_jobs_preserved"] is True
    assert not secret.exists()


def test_template_export_import_routes_remain_registered():
    from app.compiler import router
    assert callable(router.export_scene)
    assert callable(router.import_scene)
    assert callable(router.capture_layout)


def test_scene_template_captures_and_reinstantiates_saved_image_assets(tmp_path, monkeypatch):
    from app.compiler import assets, store, template_studio as ts, media
    monkeypatch.setattr(ts, "_root", lambda: tmp_path)
    asset = next(x for x in assets.list_assets() if x["id"] == "shape_panel_dark")
    registered = assets.import_asset(asset["id"])
    source = store.blank_project("Source")
    source["media"] = [media.public(registered)]
    source["clips"] = [{"id":"assetclip01","track":"I1","media_id":registered["id"],"start":0,"duration":8,"in":0,"x":.25,"y":.2,"scale":.4,"opacity":1}]
    template = ts.capture(source,"Template dengan aset",0)
    assert template["clips"][0]["track"] == "I1"
    assert template["clips"][0]["asset_id"] == asset["id"]
    target = store.blank_project("Target")
    clips = ts.instantiate(template,0,6,{},project=target)
    assert clips[0]["media_id"] == registered["id"]
    assert target["media"] and target["media"][0]["asset_id"] == asset["id"]


def test_legacy_hourly_download_ceiling_migrates_to_adaptive_target(monkeypatch):
    from app.api import routes_sources
    legacy={"youtube":{"max_downloads_per_hour":30,"sources":[]},"source_manager":{},"folder":{},"monitoring":{},"backup":{},"ai":{}}
    writes=[]
    monkeypatch.setattr(routes_sources,"_read_json",lambda name,default:legacy if name=="config.json" else default)
    monkeypatch.setattr(routes_sources,"_write_json",lambda name,data:writes.append((name,data)))
    cfg=routes_sources._config()
    assert cfg["youtube"]["max_downloads_per_hour"] == 0
    assert cfg["youtube"]["target_downloads_per_hour"] == 25
    assert any(name=="config.json" for name,_ in writes)


def test_global_download_admission_prioritizes_current_day_then_ages_history(monkeypatch):
    import time
    from app.core.uaip import download_admission as gate
    monkeypatch.setattr(gate, "resource_snapshot", lambda: {
        "summary":{"available_ram_gb":8.0,"cpu_load_percent":15.0},
        "storage":{"free_bytes":80*1024**3},
        "recommendations":{"max_concurrent_downloads":1},
    })
    gate.reset_shutdown(); order=[]; threads=[]
    def worker(role,priority):
        with gate.slot(role=role,priority=priority): order.append(role)
    with gate.slot(role="holder",priority=50):
        low=threading.Thread(target=worker,args=("history",35));low.start();threads.append(low)
        deadline=time.monotonic()+2
        while gate.status()["waiting_roles"].get("history")!=1 and time.monotonic()<deadline:time.sleep(.01)
        high=threading.Thread(target=worker,args=("current_day",90));high.start();threads.append(high)
        deadline=time.monotonic()+2
        while gate.status()["waiting_roles"].get("current_day")!=1 and time.monotonic()<deadline:time.sleep(.01)
    for thread in threads:thread.join(3)
    assert order==["current_day","history"]
    assert gate.status()["waiting"]==0 and gate.status()["active"]==0


def test_download_capacity_uses_one_slot_when_telemetry_is_missing(monkeypatch):
    from app.core.uaip import download_admission as gate
    monkeypatch.setattr(gate,"resource_snapshot",lambda:{"summary":{},"storage":{},"recommendations":{}})
    assert gate.capacity()==1
    monkeypatch.setattr(gate,"resource_snapshot",lambda:{"summary":{"available_ram_gb":1.0},"storage":{"free_bytes":100*1024**3},"recommendations":{"max_concurrent_downloads":2}})
    assert gate.capacity()==0


def test_briefing_panel_mapping_scales_shapes_and_preserves_transformed_keyframes():
    from app.compiler.briefing import _map_scene_layer, _map_media_keyframes
    shape={"track":"T1","shape":{"kind":"rectangle","width":.3,"height":.2,"fill":"#123456"},
           "offset_x":-.2,"offset_y":.1,"keyframes":{"offset_x":[{"time":0,"value":-.2,"ease":"linear"}]}}
    mapped=_map_scene_layer(shape,.25,.5,.5)
    assert mapped["shape"]["width"]==.15
    assert mapped["offset_x"]==-.35
    assert mapped["keyframes"]["offset_x"][0]["value"]==-.35
    keys=_map_media_keyframes({"x":[{"time":0,"value":.75,"ease":"linear"}],"opacity":[{"time":0,"value":1,"ease":"linear"}]},.25,.5,.5)
    assert keys["x"][0]["value"]==.375
    assert keys["opacity"][0]["value"]==1
