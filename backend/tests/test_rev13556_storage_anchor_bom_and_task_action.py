from pathlib import Path
import json


def test_utf8_bom_storage_anchor_is_read_and_preserved(tmp_path):
    from app.core.storage_layout import resolve_storage_layout, persist_storage_anchor

    local = tmp_path / "local"
    anchor = local / "DroneVideoPlatform" / "storage-location.json"
    anchor.parent.mkdir(parents=True)
    payload = {
        "schema": 1,
        "home": str((tmp_path / "persisted-home").absolute()),
        "data": str((tmp_path / "persisted-data").absolute()),
    }
    original = b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8")
    anchor.write_bytes(original)
    env = {"LOCALAPPDATA": str(local)}

    layout = resolve_storage_layout(env=env, platform_name="nt", d_drive_exists=False,
                                    app_root=tmp_path / "app")
    assert layout.home == Path(payload["home"])
    assert layout.data == Path(payload["data"])

    # Re-persisting an existing anchor must validate it and leave its bytes alone.
    persist_storage_anchor(layout, env=env)
    assert anchor.read_bytes() == original


def test_storage_anchor_without_bom_remains_supported(tmp_path):
    from app.core.storage_layout import resolve_storage_layout

    local = tmp_path / "local"
    anchor = local / "DroneVideoPlatform" / "storage-location.json"
    anchor.parent.mkdir(parents=True)
    payload = {"schema": 1, "home": str((tmp_path / "home").absolute()),
               "data": str((tmp_path / "data").absolute())}
    anchor.write_text(json.dumps(payload), encoding="utf-8")
    layout = resolve_storage_layout(env={"LOCALAPPDATA": str(local)}, platform_name="nt",
                                    d_drive_exists=False, app_root=tmp_path / "app")
    assert layout.home == Path(payload["home"])
    assert layout.data == Path(payload["data"])


def test_24_7_installer_and_stopper_use_literal_wake_action_helper():
    root = Path(__file__).resolve().parents[2]
    helper = (root / "scripts/ops/task_action_helpers.ps1").read_text(encoding="utf-8-sig")
    install = (root / "scripts/ops/install_24_7.ps1").read_text(encoding="utf-8-sig")
    stop = (root / "scripts/ops/stop_24_7.ps1").read_text(encoding="utf-8-sig")

    assert "function Test-DvpWakeRecoveryAction" in helper
    assert "$normalized = $Arguments.Replace('/', '\\')" in helper
    assert "IndexOf('\\scripts\\ops\\wake_recovery.ps1'" in helper
    assert "Test-DvpWakeRecoveryAction $wakeSummary.FirstArguments" in install
    assert "Test-DvpOwnedTask $wakeTaskName @('wake_recovery.ps1')" in stop
    assert "Disable-DvpOwnedTask $dashboardTaskName @('run_managed.ps1','dashboard_login.ps1')" in stop
    assert "dashboard.stop.request" in stop
    assert "wakeRecoveryScriptPattern" not in install + stop
    assert r"(?i)\scripts\ops\wake_recovery" not in install + stop

    # Mirror the literal normalization for both Windows and slash-normalized XML paths.
    for action in (
        '-File "D:\\DVP\\scripts\\ops\\wake_recovery.ps1"',
        '-File "D:/DVP/scripts/ops/wake_recovery.ps1"',
    ):
        normalized = action.replace("/", "\\")
        assert "\\scripts\\ops\\wake_recovery.ps1".casefold() in normalized.casefold()


def test_root_and_hidden_launcher_share_one_release_build_identity():
    root = Path(__file__).resolve().parents[2]
    start = (root / "start.bat").read_text(encoding="utf-8-sig")
    launcher = (root / "scripts/ops/launch_application.ps1").read_text(encoding="utf-8-sig")
    version = (root / "VERSION.txt").read_text(encoding="utf-8")
    identity = (root / "backend/app/core/release_identity.py").read_text(encoding="utf-8")
    marker = next(line.split(":", 1)[1].strip() for line in version.splitlines() if line.startswith("Build identity:"))
    recovery = next(line.split(":", 1)[1].strip() for line in version.splitlines() if line.startswith("Recovery revision:"))
    assert marker in start and marker in launcher and marker in version
    assert f'RECOVERY_REVISION = "{recovery}"' in identity
    assert f"Recovery revision: {recovery}" in version
