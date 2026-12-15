from pathlib import Path

from app.core.storage_layout import resolve_storage_layout


def test_windows_prefers_d_volume_when_available():
    layout = resolve_storage_layout(
        {"LOCALAPPDATA": r"C:\Users\operator\AppData\Local", "USERDOMAIN": "WORKGROUP", "USERNAME": "operator"},
        platform_name="nt", d_drive_exists=True, app_root=Path("/app"),
    )
    assert str(layout.home).replace("\\", "/").endswith("D:/DVP/Users/WORKGROUP_operator")
    assert str(layout.data).replace("\\", "/").endswith("D:/DVP/Users/WORKGROUP_operator/data")
    assert str(layout.python_env).replace("\\", "/").endswith("D:/DVP/Users/WORKGROUP_operator/runtime/backend-venv")
    assert str(layout.ai_runtime).replace("\\", "/").endswith("D:/DVP/Users/WORKGROUP_operator/ai/environments")
    assert str(layout.backups).replace("\\", "/").endswith("D:/DVP/Users/WORKGROUP_operator/backups")


def test_explicit_home_and_data_overrides_are_preserved():
    layout = resolve_storage_layout({
        "DVP_HOME": "E:/DVP-Store",
        "DVP_DATA_DIR": "E:/DVP-Store/operational-data",
        "DVP_PYTHON_ENV": "E:/DVP-Store/pyenv/backend",
        "DVP_BACKUP_DIR": "F:/DVP-Backups",
    }, platform_name="nt", d_drive_exists=True)
    assert str(layout.home).replace("\\", "/").endswith("E:/DVP-Store")
    assert str(layout.data).replace("\\", "/").endswith("E:/DVP-Store/operational-data")
    assert str(layout.python_env).replace("\\", "/").endswith("E:/DVP-Store/pyenv/backend")
    assert str(layout.backups).replace("\\", "/").endswith("F:/DVP-Backups")


def test_legacy_data_dir_keeps_legacy_log_and_backup_scopes():
    layout = resolve_storage_layout({"ADT_DATA_DIR": "/tmp/dvp-test/data"}, platform_name="posix")
    assert layout.data == Path("/tmp/dvp-test/data")
    assert layout.logs == layout.data / "logs"
    assert layout.backups == layout.data / "maintenance" / "backups"


def test_environment_exports_one_consistent_layout():
    layout = resolve_storage_layout({"DVP_HOME": "/tmp/dvp-home"}, platform_name="posix")
    env = layout.environment()
    assert env["DVP_DATA_DIR"] == env["ADT_DATA_DIR"] == str(layout.data)
    assert env["DVP_PYTHON_ENV"] == str(layout.python_env)
    assert env["DVP_AI_RUNTIME_ROOT"] == str(layout.ai_runtime)
    assert env["DVP_TORCH_SITE"] == str(layout.torch_site)
    assert env["DVP_LOG_DIR"] == str(layout.logs)
    assert env["DVP_BACKUP_DIR"] == str(layout.backups)
    assert env["DVP_OLLAMA_MODELS"] == str(layout.ollama_models)


def test_downloader_output_and_logs_follow_shared_storage_root(monkeypatch):
    import importlib
    import app.downloader.config as downloader_config

    monkeypatch.setenv("DVP_HOME", "/tmp/dvp-rev1358-path-contract")
    for name in ("DVP_DATA_DIR", "ADT_DATA_DIR", "DVP_LOG_DIR", "DVP_BACKUP_DIR"):
        monkeypatch.delenv(name, raising=False)
    importlib.reload(downloader_config)
    layout = resolve_storage_layout({"DVP_HOME": "/tmp/dvp-rev1358-path-contract"}, platform_name="posix")
    assert downloader_config.DEFAULT_DATA_DIR == layout.data / "downloader"
    assert downloader_config.DEFAULT_OUTPUT_DIR == layout.data / "downloader" / "downloads"
    assert downloader_config.DEFAULT_LOG_DIR == layout.logs / "downloader"
    monkeypatch.undo()
    importlib.reload(downloader_config)
