"""Regression gates ensuring the Rev118 feature and HTTP surface stays intact."""
from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = PROJECT_ROOT / "docs" / "architecture" / "REV118_COMPATIBILITY_MANIFEST.json"


def _manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def test_all_rev118_distributable_files_are_preserved_or_archived():
    """Legacy revision notes may be consolidated only when their archive entry exists."""
    manifest = _manifest()
    missing = [
        relative_path
        for relative_path in manifest["baseline_files"]
        if not (PROJECT_ROOT / relative_path).is_file()
    ]
    archive_path = PROJECT_ROOT / "docs" / "history" / "REVISION_ARCHIVE.md"
    archive_text = archive_path.read_text(encoding="utf-8") if archive_path.is_file() else ""
    not_preserved = []
    retired_files = manifest.get("retired_files", {})
    for relative_path in missing:
        if relative_path in retired_files:
            assert retired_files[relative_path].strip()
            continue
        path = Path(relative_path)
        # Source/architecture/config paths remain strict. Only historical per-revision
        # Markdown note files are allowed to move into the single canonical archive.
        if path.suffix.lower() == ".md" and path.name.startswith("REV"):
            anchor = (
                "archive-"
                + relative_path.replace("\\", "/").lower()
                .replace("/", "-")
                .replace("_", "-")
                .replace(".", "-")
            )
            marker = f'<a id="{anchor}"></a>'
            if marker not in archive_text:
                not_preserved.append(relative_path)
                continue
            start = archive_text.index(marker) + len(marker)
            next_anchor = archive_text.find('<a id="archive-', start)
            section = archive_text[start: next_anchor if next_anchor >= 0 else None].strip()
            if len(section) < 120:
                not_preserved.append(relative_path)
        else:
            not_preserved.append(relative_path)
    assert not not_preserved, (
        "Rev118 files removed without a complete archive entry: " + ", ".join(not_preserved)
    )
    assert len(manifest["baseline_files"]) == manifest["baseline_file_count"]


def test_fastapi_route_and_method_surface_matches_rev118():
    backend_path = str(PROJECT_ROOT / "backend")
    if backend_path not in sys.path:
        sys.path.insert(0, backend_path)

    from app.main import app

    actual: set[tuple[str, str]] = set()
    for route in app.routes:
        path = getattr(route, "path", None)
        if not path:
            continue
        for method in getattr(route, "methods", None) or ():
            actual.add((path, method))

    manifest = _manifest()
    retired_routes = manifest.get("retired_api_routes", {})
    expected = {
        (item["path"], item["method"])
        for item in manifest["baseline_api_routes"]
        if f"{item['path']}:{item['method']}" not in retired_routes
    }
    assert expected <= actual, (
        f"Rev118 API compatibility mismatch: missing={sorted(expected - actual)}"
    )
    # New revision APIs must be additive; they are not a violation of Rev118 compatibility.
    rev133 = {("/api/v2/uaip/status", "GET"), ("/api/v2/workflows", "GET"),
              ("/api/v2/jobs", "GET"), ("/api/v2/resources", "GET"),
              ("/api/v2/models", "GET"), ("/api/v2/datasets", "GET"),
              ("/api/v2/ontology/transport", "GET")}
    assert rev133 <= actual
    for route_key in retired_routes:
        path, method = route_key.rsplit(":", 1)
        assert (path, method) not in actual, f"Retired route unexpectedly reactivated: {route_key}"


def test_public_symbols_in_changed_core_modules_are_preserved():
    import ast

    for relative_path, expected_symbols in _manifest().get("baseline_python_symbols", {}).items():
        source = (PROJECT_ROOT / relative_path).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=relative_path)
        actual_symbols = {
            node.name
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        missing = set(expected_symbols) - actual_symbols
        assert not missing, f"Public symbols removed from {relative_path}: {sorted(missing)}"
