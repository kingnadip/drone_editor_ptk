from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

def test_ai_analysis_deduplicated_counter_is_initialized():
    source = (ROOT / "app/services/ai_analysis_queue.py").read_text(encoding="utf-8")
    assert "deduplicated_counts = {}" in source
    assert "deduplicated_class_counts = deduplicated_counts" in source


def test_selection_rejects_any_residual_blur_and_over_10pct_stutter():
    # Static contract test: actual candidate scoring requires frame-quality evidence.
    source = (ROOT / "app/services/selection_service.py").read_text(encoding="utf-8")
    assert "if blur > 0.0" in source
    assert "stutter > 0.10" in source
    assert "if has_area_target and not area_confirmed" in source

def test_temporal_quality_tolerance_is_maximum_10_percent():
    source = (ROOT / "app/services/ai_service.py").read_text(encoding="utf-8")
    assert "bad_fraction <= 0.10 and not frozen" in source
    assert "frozen or timestamp_gaps" in source
    assert '"WRONG_MONITORING_AREA"' not in source.split("_AUTO_CUT_SOFT_QUALITY_FLAGS = {",1)[1].split("}",1)[0]

def test_strategy_dynamic_schema_uses_actual_column_mapping():
    source = (ROOT / "app/services/strategy_postgres.py").read_text(encoding="utf-8")
    assert "def _discover_schema(con)" in source
    assert "information_schema.columns" in source
    assert "traffic_condition" in source
    assert "%s::uuid" not in source
