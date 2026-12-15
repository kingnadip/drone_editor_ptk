from __future__ import annotations

from pathlib import Path


def test_mobilenet_start_auto_install_failed_state_returns_error_not_unboundlocal(monkeypatch):
    from app.services import pretrained_visual_suite as visual

    with visual._LOCK, visual._INSTALL_LOCK:
        old = (visual._MODEL, visual._INSTALL_STATE, visual._INSTALL_ERROR,
               visual._INSTALL_THREAD)
        visual._MODEL = None
        visual._INSTALL_STATE = "failed"
        visual._INSTALL_ERROR = "mock installer failure"
        visual._INSTALL_THREAD = None
    class DeferredThread:
        def __init__(self, target, name=None, daemon=None): self.target = target; self.name = name; self.daemon = daemon
        def start(self): pass
        def is_alive(self): return True
    monkeypatch.setenv("DRONE_AI_AUTO_INSTALL_TORCH", "0")
    monkeypatch.setattr(visual.threading, "Thread", DeferredThread)
    monkeypatch.setattr(visual, "_runtime_diagnostics", lambda **_kwargs: {"ok": False, "error": "missing"})
    try:
        result = visual.start_auto_install()
        assert result["state"] == "queued"
        assert "sedang disiapkan di background" in result["message"]
    finally:
        with visual._LOCK, visual._INSTALL_LOCK:
            visual._MODEL, visual._INSTALL_STATE, visual._INSTALL_ERROR, visual._INSTALL_THREAD = old


def test_runtime_diagnostics_exposes_torchvision_import_exception_from_isolated_probe(monkeypatch):
    import json
    from types import SimpleNamespace
    from app.services import pretrained_visual_suite as visual

    payload = {"ok": False, "error": "RuntimeError: operator torchvision::nms does not exist",
               "torch_version": "2.x", "torchvision_version": None,
               "cuda_available": False, "cuda_version": None, "device": None,
               "weight_cache_present": False, "self_test": "not_requested"}
    monkeypatch.setattr(visual.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
        stdout=json.dumps(payload) + "\n", stderr="", returncode=1))
    diagnostic = visual._runtime_diagnostics(force=True)
    assert diagnostic["ok"] is False
    assert "torchvision" in diagnostic["error"].lower() or "operator" in diagnostic["error"].lower()


def test_temporal_model_registry_is_inference_first_and_never_auto_cuts():
    from app.services.video_temporal_suite import status

    value = status()
    model_ids = {item["id"] for item in value["models"]}
    assert "s3d_kinetics400" in model_ids
    assert "swin3d_t_kinetics400" in model_ids
    assert value["training_required"] is False
    assert value["auto_cut_enabled"] is False
    assert value["unsupported_pretrained_heads"]


def test_temporal_candidate_failure_is_safe_fallback(monkeypatch):
    from app.services import video_temporal_suite as temporal

    monkeypatch.setattr(temporal, "_load_model", lambda *args, **kwargs: (None, None, None, [], None, "mock weights absent"))
    result = temporal.analyze_candidates("not-used.mp4", [{"start": 0, "end": 5}])
    assert result["available"] is False
    assert result["status"] == "runtime_missing"
    assert result["scored"] == 0


def test_ai_studio_section_nav_uses_scroll_not_router_hash():
    source = Path(__file__).resolve().parents[2] / "frontend" / "src" / "trimmer" / "pages" / "Models.jsx"
    content = source.read_text(encoding="utf-8")
    assert 'href="#ai-capabilities"' not in content
    assert "target.scrollIntoView({ behavior:" in content
    assert "prefers-reduced-motion: reduce" in content
    for section in ("ai-overview", "ai-capabilities", "ai-temporal", "ai-models", "ai-vision", "ai-references", "ai-feedback"):
        assert f'Card id="{section}"' in content


def test_downloader_history_anchor_has_matching_target():
    root = Path(__file__).resolve().parents[2] / "frontend" / "src" / "downloader"
    app = (root / "App.tsx").read_text(encoding="utf-8")
    history = (root / "components" / "DownloadHistory.tsx").read_text(encoding="utf-8")
    assert 'href="#download-history"' in app
    assert 'id="download-history"' in history


def test_optional_torch_runtime_uses_short_external_cpu_target():
    from app.services import pretrained_visual_suite as visual

    site = visual._torch_site_dir()
    assert site.name == "torch"
    assert site.parent.name == "ai"
    assert not site.is_relative_to(visual.ROOT_DIR)
    source = Path(visual.__file__).read_text(encoding="utf-8")
    assert "https://download.pytorch.org/whl/cpu" in source


def test_temporal_video_api_routes_are_registered():
    from app.main import app

    routes = {(route.path, method) for route in app.routes
              for method in (getattr(route, "methods", None) or set())}
    assert ("/api/models/temporal-video", "GET") in routes
    assert ("/api/models/temporal-video/retry", "POST") in routes
    assert not any(path.startswith("/api/ai/connectors/aerial-suite") for path, _ in routes)


def test_package_version_and_lockfile_root_version_match():
    import json
    root = Path(__file__).resolve().parents[2] / "frontend"
    package = json.loads((root / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((root / "package-lock.json").read_text(encoding="utf-8"))
    from app.core.config import APP_VERSION
    assert package["version"] == lock["version"] == lock["packages"][""]["version"] == APP_VERSION


def test_compiler_dialogs_share_keyboard_focus_and_accessibility_contract():
    root = Path(__file__).resolve().parents[2] / "frontend" / "src"
    hook = (root / "shared" / "useAccessibleDialog.js").read_text(encoding="utf-8")
    export = (root / "compiler" / "components" / "ExportDialog.jsx").read_text(encoding="utf-8")
    missing = (root / "compiler" / "components" / "MissingMedia.jsx").read_text(encoding="utf-8")
    assert 'event.key === "Escape"' in hook
    assert 'event.key !== "Tab"' in hook
    assert "previouslyFocused.focus({ preventScroll: true })" in hook
    modal = (root / "shared" / "Modal.tsx").read_text(encoding="utf-8")
    for content in (export, missing):
        assert 'from "../../shared/Modal.tsx"' in content
    assert "useAccessibleDialog(open, onClose" in modal
    assert 'role={role}' in modal and 'aria-modal="true"' in modal
    assert "aria-labelledby={titleId}" in modal


def test_temporal_auto_selects_swin_only_with_sufficient_gpu_memory(monkeypatch):
    from app.services import video_temporal_suite as temporal

    monkeypatch.setenv("DRONE_TEMPORAL_MODEL", "auto")
    monkeypatch.setattr(temporal, "_device_info", lambda: (True, "test"))
    monkeypatch.setattr(temporal, "_cuda_memory_info", lambda: (2 * 1024**3, 4 * 1024**3))
    assert temporal._selected_model_id() == "s3d_kinetics400"
    monkeypatch.setattr(temporal, "_cuda_memory_info", lambda: (4 * 1024**3, 8 * 1024**3))
    assert temporal._selected_model_id() == "swin3d_t_kinetics400"
