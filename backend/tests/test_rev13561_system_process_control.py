from pathlib import Path


def test_pause_resume_is_persistent_and_does_not_touch_user_data(tmp_path, monkeypatch):
    from app.services import process_control

    data = tmp_path / "data"
    logs = tmp_path / "logs"
    projects = data / "projects"
    projects.mkdir(parents=True)
    keep = projects / "keep-project.json"
    keep.write_text('{"project_id":"keep"}', encoding="utf-8")
    monkeypatch.setattr(process_control.paths, "data", data)
    monkeypatch.setattr(process_control.paths, "logs", logs)

    paused = process_control.pause_all()
    assert paused["state"] == "paused"
    assert process_control.is_paused() is True
    assert keep.read_text(encoding="utf-8") == '{"project_id":"keep"}'
    assert not (logs / "stop.request").exists()

    resumed = process_control.resume_all()
    assert resumed["state"] == "running"
    assert process_control.is_paused() is False
    assert keep.exists()


def test_stop_is_always_accepted_and_only_writes_control_markers(tmp_path, monkeypatch):
    from app.services import process_control

    data = tmp_path / "data"
    logs = tmp_path / "logs"
    media = data / "uploads" / "existing.mp4"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"user-media")
    monkeypatch.setattr(process_control.paths, "data", data)
    monkeypatch.setattr(process_control.paths, "logs", logs)
    monkeypatch.setattr(process_control, "_launch_windows_stop_helper", lambda: {"started": False, "reason": "test"})

    # An active/paused state does not block the explicit STOP command.
    process_control.pause_all()
    result = process_control.stop_all()

    assert result["accepted"] is True
    assert result["state"] == "stopping"
    assert result["stop_marker_present"] is True
    assert result["data_retained"] is True
    assert (logs / "stop.request").read_text(encoding="utf-8").startswith("USER_STOP ")
    assert media.read_bytes() == b"user-media"
    assert (data / "maintenance" / "system-process-control.json").is_file()
    try:
        process_control.resume_all()
    except RuntimeError as exc:
        assert "start.bat" in str(exc)
    else:
        raise AssertionError("Resume must not clear an explicit STOP marker")


def test_in_app_stop_helper_is_nonblocking_and_preserves_scheduler_registration():
    root = Path(__file__).resolve().parents[2]
    script = (root / "scripts/ops/stop_24_7.ps1").read_text(encoding="utf-8-sig")
    assert "if ($Detach)" in script
    detach = script.split("if ($Detach)", 1)[1].split("function Test-Released", 1)[0]
    assert "stop.request" in detach
    assert "Disable-ScheduledTask" in detach
    assert "Unregister-ScheduledTask" not in detach
    assert "Start-Sleep" not in detach
    assert "exit 0" in detach


def test_operations_ui_exposes_all_three_global_controls():
    root = Path(__file__).resolve().parents[2]
    ui = (root / "frontend/src/trimmer/pages/Operations.jsx").read_text(encoding="utf-8")
    api = (root / "frontend/src/trimmer/services/api.js").read_text(encoding="utf-8")
    assert "Jeda Semua Proses" in ui
    assert "Lanjutkan Semua Proses" in ui
    assert "Stop Semua Proses" in ui
    assert 'systemProcessControl: () => get("/system/process-control")' in api
    assert "systemProcessAction" in api
    # Stop must not be tied to active-work counters or the unrelated dashboard action busy flag.
    stop_button = next(line for line in ui.splitlines() if 'runProcessControl("stop")' in line)
    assert "controlBusy" in stop_button
    assert "active_work" not in stop_button


def test_shared_admission_holds_new_ai_work_during_pause(monkeypatch):
    from app.core.uaip import admission

    monkeypatch.setattr(admission, "_system_paused", lambda: True)
    monkeypatch.setattr(admission, "_system_stopping", lambda: False)
    monkeypatch.setattr(admission, "capacity", lambda: 1)
    try:
        with admission.slot(priority="production", role="test_pause_gate", wait_seconds=0.05):
            raise AssertionError("A paused admission gate must not dispatch work")
    except admission.AdmissionDeferred as exc:
        assert "dijeda oleh operator" in str(exc)


def test_stop_api_route_has_no_active_job_guard(monkeypatch):
    from app.api import routes_system

    monkeypatch.setattr(routes_system.process_control, "stop_all", lambda: {"accepted": True, "state": "stopping"})
    result = routes_system.process_control_action("stop")
    assert result == {"accepted": True, "state": "stopping"}
