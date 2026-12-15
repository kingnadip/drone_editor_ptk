from __future__ import annotations

from pathlib import Path


def test_trimmer_pass_three_reconnects_mobilenet_and_s3d_as_advisory_models():
    source = (Path(__file__).resolve().parents[1] / "app" / "services" / "ai_service.py").read_text(encoding="utf-8")
    assert "pretrained_visual_suite.analyze_candidates(" in source
    assert "video_temporal_suite.analyze_candidates(" in source
    assert "disabled_by_policy" not in source[source.index("# Optional pretrained models enrich the candidate evidence"):
                                                source.index("# Opsional pemeriksaan semantik memakai Ollama Vision lokal")]
    assert "auto_cut" in source[source.index("# Optional pretrained models enrich the candidate evidence"):
                                 source.index("# Opsional pemeriksaan semantik memakai Ollama Vision lokal")]


def test_pretrained_visual_sampling_keeps_review_only_candidates():
    source = (Path(__file__).resolve().parents[1] / "app" / "services" / "pretrained_visual_suite.py").read_text(encoding="utf-8")
    section = source[source.index("def _rank_candidate_windows"):source.index("def analyze_candidates")]
    assert '"eligible"' not in section
    assert "wrong_area" not in section


def test_temporal_suite_auto_installs_torch_and_keeps_review_candidates():
    from app.services import video_temporal_suite as temporal
    source_runtime = Path(temporal.__file__).read_text(encoding="utf-8")
    assert "DRONE_AI_AUTO_INSTALL_TORCH" not in source_runtime
    assert "disabled_by_user" not in source_runtime
    source = (Path(__file__).resolve().parents[1] / "app" / "services" / "video_temporal_suite.py").read_text(encoding="utf-8")
    section = source[source.index("def analyze_candidates"): ]
    assert '"eligible"' not in section


def test_runtime_installer_uses_short_path_and_binary_cpu_wheels():
    source = (Path(__file__).resolve().parents[1] / "app" / "services" / "pretrained_visual_suite.py").read_text(encoding="utf-8")
    assert "%LOCALAPPDATA%" in source
    assert "--only-binary=:all:" in source
    assert "--no-deps" not in source
    assert "--no-input" in source
    assert '"--retries", "8"' in source
    assert "https://download.pytorch.org/whl/cpu" in source
    assert 'TORCH_CPU_VERSION = "2.14.1"' in source
    assert 'TORCHVISION_CPU_VERSION = "0.29.1"' in source
    assert 'f"torch=={TORCH_CPU_VERSION}"' in source
    assert 'f"torchvision=={TORCHVISION_CPU_VERSION}"' in source
    assert 'base / "DVP-AI" / "torch"' in source
    assert "torch-install-" in source


def test_ollama_installed_vision_model_is_discovered_on_startup():
    main_source = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(encoding="utf-8")
    connector_source = (Path(__file__).resolve().parents[1] / "app" / "services" / "ai_connectors.py").read_text(encoding="utf-8")
    assert "ollama-local-discovery" in main_source
    assert "repair_ollama_config(enable=True)" in connector_source
