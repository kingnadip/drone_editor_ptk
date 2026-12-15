from app.downloader.config import Settings
from app.downloader.ytdlp import build_format_selector
from app.downloader.router import BatchCreate


def test_downloader_defaults_to_1080p_ceiling():
    assert Settings().default_quality == 1080
    assert BatchCreate.model_fields["quality"].default == 1080


def test_1080p_selector_falls_back_to_best_available_under_ceiling():
    selector = build_format_selector(1080)
    assert "height<=1080" in selector
    assert "bv*" in selector
    # The explicit unrestricted mode remains available to an operator.
    assert "height<=1080" in build_format_selector(0) and "bestvideo/best" not in build_format_selector(0)


def test_existing_explicit_quality_values_are_supported():
    assert [build_format_selector(h) for h in (480, 720, 1080)]
