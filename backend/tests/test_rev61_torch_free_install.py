from pathlib import Path
import json

def test_torch_install_is_not_blocked_and_uses_public_official_cpu_index():
    root = Path(__file__).resolve().parents[2]
    visual = (root / "backend/app/services/pretrained_visual_suite.py").read_text(encoding="utf-8")
    temporal = (root / "backend/app/services/video_temporal_suite.py").read_text(encoding="utf-8")
    assert "DRONE_AI_AUTO_INSTALL_TORCH" not in visual
    assert "DRONE_AI_AUTO_INSTALL_TORCH" not in temporal
    assert "https://download.pytorch.org/whl/cpu" in visual
    assert "--no-deps" not in visual
    assert "--no-input" in visual
    assert "--only-binary=:all:" in visual

def test_torch_and_torchvision_are_declared_free_public_runtime():
    root = Path(__file__).resolve().parents[2]
    manifest = json.loads((root / "config/ai_model_manifest.json").read_text(encoding="utf-8"))
    policy = manifest["policy"]
    assert policy["pretrained_runtime_auto_install_on_backend_start"] is False
    assert policy["pretrained_runtime_requires_login"] is False
    assert policy["pretrained_runtime_paid"] is False
    requirements = (root / "backend/requirements.txt").read_text(encoding="utf-8")
    assert "optree>=0.13.0" in requirements

def test_torch_cache_path_is_short_and_outside_project_venv():
    root = Path(__file__).resolve().parents[2]
    source = (root / "backend/app/services/pretrained_visual_suite.py").read_text(encoding="utf-8")
    assert "resolve_storage_layout().torch_site" in source
    assert "resolve_storage_layout().ai_cache / \"torch\"" in source
    assert "torch-install-" in source
