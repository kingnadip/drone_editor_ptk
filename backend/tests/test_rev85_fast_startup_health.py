from __future__ import annotations

from pathlib import Path


def test_health_route_does_not_run_hardware_probe():
    source = (Path(__file__).resolve().parents[1] / "app" / "api" / "routes_core.py").read_text(encoding="utf-8")
    health = source.split('@router.get("/health")', 1)[1].split('@router.get("/meta")', 1)[0]
    assert "hardware_service.detect(" not in health
    assert "startup_status()" in health


def test_optional_startup_work_is_outside_asgi_lifespan():
    source = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(encoding="utf-8")
    lifespan = source.split("async def _owned_lifespan", 1)[1].split("async def lifespan", 1)[0]
    assert "post_startup_thread.start()" in lifespan
    assert "media_library_service.mirror_all_downloads()" not in lifespan
    assert "resume_pending_exports()" not in lifespan
    assert "start_detector_bootstrap()" not in lifespan
    assert "start_auto_install()" not in lifespan


def test_launcher_health_wait_is_configurable_and_longer_than_old_90s():
    source = (Path(__file__).resolve().parents[2] / "scripts" / "ops" / "startup.py").read_text(encoding="utf-8")
    assert 'DVP_STARTUP_HEALTH_TIMEOUT' in source
    assert '"180"' in source
    health_wait = source.split("def wait_for_health(", 1)[1].split("def set_state(", 1)[0]
    assert "timeout=90" not in health_wait




def test_health_contract_rejects_a_200_response_from_an_old_backend():
    from scripts.ops.startup import health_contract_error

    error = health_contract_error({
        "status": "ok", "app": "Drone Video Platform", "version": "2.71.0",
    }, "2.74.0")
    assert error is not None
    assert "2.74.0" in error
    assert "2.71.0" in error


def test_wait_for_health_fails_fast_and_reports_version_mismatch(monkeypatch):
    import json
    from scripts.ops import startup

    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def read(self, _limit):
            return json.dumps({
                "status": "ok", "app": "Drone Video Platform", "version": "2.71.0",
            }).encode("utf-8")

    calls = []
    reports = []
    monkeypatch.setattr(startup, "expected_app_version", lambda: "2.74.0")
    monkeypatch.setattr(startup.urllib.request, "urlopen", lambda *a, **k: calls.append(1) or Response())

    assert startup.wait_for_health(8000, timeout=180, report=reports.append) is False
    assert len(calls) == 1
    assert any("versi backend tidak cocok" in line and "2.71.0" in line and "2.74.0" in line
               for line in reports)


def test_wait_for_health_accepts_matching_dvp_health_contract(monkeypatch):
    import json
    from scripts.ops import startup

    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def read(self, _limit):
            return json.dumps({
                "status": "ok", "app": "Drone Video Platform", "version": "2.74.0",
                "installation_id": "install-fixture",
                "frontend_source_fingerprint": "frontend-fixture",
            }).encode("utf-8")

    monkeypatch.setattr(startup, "expected_app_version", lambda: "2.74.0")
    monkeypatch.setattr(startup, "expected_installation_id", lambda: "install-fixture")
    monkeypatch.setattr(startup, "expected_frontend_source_fingerprint", lambda: "frontend-fixture")
    monkeypatch.setattr(startup.urllib.request, "urlopen", lambda *a, **k: Response())
    assert startup.wait_for_health(8000, timeout=3) is True


def test_health_contract_rejects_same_version_from_different_installation_or_frontend():
    from scripts.ops.startup import health_contract_error

    base = {
        "status": "ok", "app": "Drone Video Platform", "version": "2.74.0",
        "installation_id": "install-a", "frontend_source_fingerprint": "source-a",
    }
    assert health_contract_error(base, "2.74.0", "install-b", "source-a") is not None
    assert health_contract_error(base, "2.74.0", "install-a", "source-b") is not None
    assert health_contract_error(base, "2.74.0", "install-a", "source-a") is None
