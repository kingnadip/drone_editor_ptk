from __future__ import annotations

import io
import sys

from app.core.console_progress import ConsoleDownloadProgress, _safe_url, format_bytes, format_duration


def test_progress_formats_bytes_duration_and_redacts_signed_query_values():
    assert format_bytes(175 * 1024**2) == "175M"
    assert format_bytes(2.32 * 1024**3) == "2.32G"
    assert format_duration(183) == "03:03"
    safe = _safe_url("https://files.example/model.bin?token=secret&confirm=t")
    assert "secret" not in safe
    assert "REDACTED" in safe
    assert "confirm=t" in safe


def test_cmd_progress_prints_redirected_source_target_and_live_tqdm_line(monkeypatch):
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    progress = ConsoleDownloadProgress(
        "https://drive.google.com/uc?id=public-id&confirm=t",
        r"D:\DVP\.dvp\data\models\model.bin",
        int(2.32 * 1024**3),
        enabled=True,
    )
    progress.start()
    progress.update(175 * 1024**2, int(2.32 * 1024**3), force=True)
    progress.finish()
    rendered = output.getvalue()
    assert "From (redirected): https://drive.google.com/uc?id=public-id&confirm=t" in rendered
    assert "To: D:\\DVP\\.dvp\\data\\models\\model.bin" in rendered
    assert "175M/2.32G" in rendered
    assert "MB/s" in rendered
    assert "<" in rendered
    assert "█" in rendered


def test_disabled_progress_is_silent(monkeypatch):
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    progress = ConsoleDownloadProgress("https://example.com/file", "file.bin", 10, enabled=False)
    progress.start()
    progress.update(5, 10, force=True)
    progress.finish()
    assert output.getvalue() == ""


def test_uaip_resumable_artifact_download_uses_cmd_progress(tmp_path, monkeypatch):
    from app.core.uaip import provisioning

    payload = b"model-weights"

    class FakeResponse:
        status = 200
        headers = {"Content-Length": str(len(payload)), "ETag": '"fixture-etag"'}

        def __init__(self):
            self.sent = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _size=-1):
            if self.sent:
                return b""
            self.sent = True
            return payload

        def geturl(self):
            return "https://cdn.example.test/model.bin?confirm=t"

        def getcode(self):
            return 200

        def close(self):
            pass

    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setenv("DVP_CLI_PROGRESS", "1")
    monkeypatch.setattr(provisioning.urllib.request, "urlopen", lambda *_a, **_k: FakeResponse())
    monkeypatch.setattr(provisioning, "_disk_free", lambda _path: 20 * 1024**3)
    monkeypatch.setattr(provisioning, "_update_item", lambda *_a, **_k: None)

    target = tmp_path / "model.bin"
    result = provisioning._download_file(
        "https://origin.example.test/model.bin", target, "fixture-model",
        minimum_bytes=1, maximum_bytes=1024,
    )
    assert result["size_bytes"] == len(payload)
    assert target.read_bytes() == payload
    rendered = output.getvalue()
    assert "From (redirected): https://cdn.example.test/model.bin?confirm=t" in rendered
    assert f"To: {target}" in rendered
    assert "100%" in rendered


def test_startup_launcher_tees_raw_progress_to_cmd_and_startup_log(tmp_path, monkeypatch):
    import os
    from scripts.ops.startup import Launcher

    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    env = os.environ.copy()
    env["DVP_CLI_PROGRESS"] = "1"
    log_path = tmp_path / "startup.log"
    launcher = Launcher(env, log_path)
    command = [
        sys.executable,
        "-c",
        "import sys; sys.stdout.write('  8%|###| 175M/2.32G [00:16<03:03, 11.7MB/s]\\r'); sys.stdout.flush()",
    ]
    assert launcher.run("test download progress", command, timeout=10, env=env)
    assert "8%|###| 175M/2.32G" in output.getvalue()
    assert "\r" in output.getvalue()
    logged = log_path.read_text(encoding="utf-8")
    assert "8%|###| 175M/2.32G" in logged
