from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from scripts.ops import startup


def test_patch17_release_manifest_has_canonical_application_version():
    root = Path(__file__).resolve().parents[2]
    package = json.loads((root / "frontend/package.json").read_text(encoding="utf-8"))
    manifest = (root / "RELEASE_MANIFEST.md").read_text(encoding="utf-8")
    import re
    declarations = re.findall(r'^\s*(?:[-*]\s*)?Application version:\s*`?([0-9]+\.[0-9]+\.[0-9]+)`?(?:\s*\([^)]*\))?\s*\.?\s*$', manifest, re.M | re.I)
    assert declarations == [package['version']]


def test_configure_environment_uses_persistent_package_caches(monkeypatch, tmp_path):
    home = tmp_path / "home"
    runtime = home / "runtime"
    temp = home / "tmp"
    ai_cache = home / "ai-cache"
    logs = home / "logs"
    data = home / "data"

    class Layout:
        def __init__(self):
            self.home, self.runtime, self.temp = home, runtime, temp
            self.ai_cache, self.logs, self.data = ai_cache, logs, data

        def environment(self):
            return {"DVP_HOME": str(home), "DVP_RUNTIME_ROOT": str(runtime),
                    "DVP_TEMP_DIR": str(temp), "DVP_AI_CACHE_ROOT": str(ai_cache),
                    "DVP_LOG_DIR": str(logs), "DVP_DATA_DIR": str(data)}

        def ensure(self):
            for path in (home, runtime, temp, ai_cache, logs, data):
                path.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(startup, "resolve_storage_layout", lambda *_args, **_kwargs: Layout())
    env = startup.configure_environment()
    assert Path(env["NPM_CONFIG_CACHE"]).is_dir()
    assert Path(env["PIP_CACHE_DIR"]).is_dir()
    assert Path(env["NPM_CONFIG_CACHE"]).is_relative_to(runtime)
    assert Path(env["PIP_CACHE_DIR"]).is_relative_to(runtime)
    assert env["NPM_CONFIG_FETCH_RETRIES"] == "5"
    assert env["NPM_CONFIG_FETCH_TIMEOUT"] == "300000"
    assert env["NPM_CONFIG_PREFER_OFFLINE"] == "true"
    assert env["PIP_RETRIES"] == "5"
    assert env["PIP_DEFAULT_TIMEOUT"] == "120"


def test_frontend_dependency_install_uses_bounded_registry_retries(monkeypatch, tmp_path):
    class FakeLauncher:
        def __init__(self):
            self.env = {"DVP_FRONTEND_REPAIR_STATE": str(tmp_path / "frontend-repair-status.json"),
                        "NPM_CONFIG_CACHE": str(tmp_path / "npm-cache")}
            self.calls = []
            self.last_command_output = "npm ERR! code EAI_AGAIN\nnpm ERR! registry DNS lookup failed"
            self.last_command = "npm ci --no-audit --no-fund"
            self.last_exit_code = 1
            self.last_command_title = "Memasang dependency frontend dari package-lock.json (npm ci)"
            self.log_path = tmp_path / "startup.log"

        def log(self, message):
            self.calls.append(("log", message))

        def run(self, title, command, **kwargs):
            self.calls.append((title, command, kwargs))
            return False

    fake = FakeLauncher()
    monkeypatch.setattr(startup, "frontend_fresh", lambda: False)
    monkeypatch.setattr(startup, "ensure_node_tools", lambda _launcher: ("node", "npm"))
    monkeypatch.setattr(startup, "_npm_command", lambda npm, node, args: [npm, *args])
    monkeypatch.setattr(startup, "missing_frontend_packages", lambda: ["vite"])

    def fake_subprocess_run(command, *args, **kwargs):
        if "--version" in command:
            return __import__("subprocess").CompletedProcess(command, 0, "v22.0.0", "")
        return __import__("subprocess").CompletedProcess(command, 1, "missing", "")

    monkeypatch.setattr(startup.subprocess, "run", fake_subprocess_run)
    assert startup.repair_frontend(fake, max_attempts=4) is False
    install = next(call for call in fake.calls if call[0] == "Memasang dependency frontend dari package-lock.json (npm ci)")
    command = install[1]
    assert "--prefer-offline" in command
    assert "--fetch-retries=5" in command
    assert "--fetch-timeout=300000" in command
    assert "--fetch-retry-mintimeout=10000" in command
    assert "--fetch-retry-maxtimeout=120000" in command
    assert install[2]["timeout"] == 1800
    state = json.loads((tmp_path / "frontend-repair-status.json").read_text(encoding="utf-8"))
    assert state["reason_code"] == "npm_registry_unreachable"
    assert "Cache npm persisten" in state["message"]


def test_tls_registry_errors_are_not_misreported_as_source_or_vite_failures():
    class FakeLauncher:
        last_command_title = "Memasang dependency frontend dari package-lock.json (npm ci)"
        last_command_output = "npm ERR! code SELF_SIGNED_CERT_IN_CHAIN"

    reason, _diagnostic = startup._frontend_failure_details(FakeLauncher(), "install gagal")
    assert reason == "npm_registry_tls_error"


def test_frontend_network_retry_waits_for_connectivity_recovery(monkeypatch, tmp_path):
    data_root = tmp_path / "data"
    health = data_root / "health"
    health.mkdir(parents=True)
    status = health / "network-status.json"
    status.write_text(json.dumps({"online": False, "checked_at": startup.time.time()}), encoding="utf-8")

    class FakeLauncher:
        env = {"DVP_DATA_DIR": str(data_root)}
        def __init__(self):
            self.messages = []
        def log(self, message):
            self.messages.append(message)

    fake = FakeLauncher()
    monkeypatch.setattr(startup, "stop_requested", lambda: False)

    def recover_network(_seconds):
        status.write_text(json.dumps({"online": True, "checked_at": startup.time.time()}), encoding="utf-8")

    monkeypatch.setattr(startup.time, "sleep", recover_network)
    assert startup._wait_for_frontend_network_retry(fake, 0) is True
    assert any("masih offline" in message for message in fake.messages)


def test_frontend_retry_uses_npm_registry_probe_not_generic_wan_status(monkeypatch, tmp_path):
    data_root = tmp_path / "data"
    health = data_root / "health"
    health.mkdir(parents=True)
    status = health / "network-status.json"
    status.write_text(json.dumps({"online": True, "npm_registry_online": False,
                                  "checked_at": startup.time.time()}), encoding="utf-8")
    class FakeLauncher:
        env = {"DVP_DATA_DIR": str(data_root)}
        def log(self, _message):
            pass
    assert startup._frontend_network_online(FakeLauncher.env) is False
