#!/usr/bin/env python3
"""Generate a deterministic, dependency-light architecture inventory for DVP.

Usage: python scripts/architecture/audit_codebase.py
Outputs: docs/architecture/INVENTORY.md and INVENTORY.json
The scanner is read-only with respect to application/runtime data.
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "dist", "build", "__pycache__", ".pytest_cache", ".mypy_cache", ".dvp"}
SOURCE_SUFFIXES = {".py", ".js", ".jsx", ".ts", ".tsx", ".css", ".html", ".mjs", ".bat", ".ps1", ".cs"}
MIRRORS = [
    ("frontend/src/shared/design-system.css", "frontend/public/sources-static/design-system.css"),
    ("frontend/src/shared/platform-shell.css", "frontend/public/sources-static/platform-shell.css"),
    ("frontend/src/shared/platform-visual-contract.css", "frontend/public/sources-static/platform-visual-contract.css"),
    ("frontend/src/shared/enterprise-clay-contract.css", "frontend/public/sources-static/enterprise-clay-contract.css"),
    ("frontend/src/shared/platform-motion.css", "frontend/public/sources-static/platform-motion.css"),
]


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def python_summary(path: Path) -> dict[str, Any]:
    source = path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(source, filename=str(path))
        imports: list[str] = []
        symbols: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.append("." * node.level + (node.module or ""))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                symbols.append(node.name)
        parse_error = None
    except SyntaxError as exc:
        imports, symbols, parse_error = [], [], f"{exc.msg} at line {exc.lineno}"
    return {
        "path": path.relative_to(ROOT).as_posix(),
        "language": "python",
        "lines": len(source.splitlines()),
        "bytes": path.stat().st_size,
        "imports": sorted(set(imports)),
        "symbols": sorted(set(symbols)),
        "parse_error": parse_error,
    }


def generic_summary(path: Path) -> dict[str, Any]:
    source = path.read_text(encoding="utf-8", errors="replace")
    imports: list[str] = []
    if path.suffix in {".js", ".jsx", ".ts", ".tsx", ".mjs"}:
        imports = re.findall(r"(?:import|export)\s+(?:[^;]*?\s+from\s+)?['\"]([^'\"]+)['\"]", source)
    return {
        "path": path.relative_to(ROOT).as_posix(),
        "language": path.suffix.lstrip(".").lower(),
        "lines": len(source.splitlines()),
        "bytes": path.stat().st_size,
        "imports": sorted(set(imports)),
    }


def inventory() -> dict[str, Any]:
    files: list[dict[str, Any]] = []
    extension_counts: Counter[str] = Counter()
    for path in ROOT.rglob("*"):
        if not path.is_file() or any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.suffix.lower() not in SOURCE_SUFFIXES:
            continue
        extension_counts[path.suffix.lower() or "[none]"] += 1
        files.append(python_summary(path) if path.suffix == ".py" else generic_summary(path))

    runtime_root = ROOT / "data"
    runtime_files = []
    if runtime_root.exists():
        for path in runtime_root.rglob("*"):
            if path.is_file() and path.name != ".gitkeep":
                runtime_files.append({"path": path.relative_to(ROOT).as_posix(), "bytes": path.stat().st_size})
    runtime_bytes = sum(item["bytes"] for item in runtime_files)

    mirrors = []
    for source_name, copy_name in MIRRORS:
        source, copy = ROOT / source_name, ROOT / copy_name
        exists = source.is_file() and copy.is_file()
        mirrors.append({
            "source": source_name,
            "copy": copy_name,
            "both_exist": exists,
            "identical": bool(exists and sha256(source) == sha256(copy)),
            "source_sha256": sha256(source) if source.is_file() else None,
            "copy_sha256": sha256(copy) if copy.is_file() else None,
        })

    py_files = [item for item in files if item["language"] == "python"]
    oversized = sorted((item for item in files if item["lines"] >= 1000), key=lambda x: x["lines"], reverse=True)
    parse_errors = [item for item in py_files if item.get("parse_error")]
    model_manifest_path = ROOT / "config/ai_model_manifest.json"
    model_manifest = json.loads(model_manifest_path.read_text(encoding="utf-8")) if model_manifest_path.exists() else {}
    model_components = model_manifest.get("components", [])
    return {
        "schema_version": 1,
        "project": "Drone Video Platform",
        "app_version": _app_version(),
        "file_count": len(files),
        "python_file_count": len(py_files),
        "extension_counts": dict(sorted(extension_counts.items())),
        "files": sorted(files, key=lambda item: item["path"]),
        "oversized_source_files": oversized,
        "python_parse_errors": parse_errors,
        "frontend_mirror_checks": mirrors,
        "runtime_data": {
            "file_count": len(runtime_files),
            "total_bytes": runtime_bytes,
            "total_mib": round(runtime_bytes / (1024 * 1024), 3),
            # Runtime inventory may describe user databases, previews or media.
            # Keep aggregate diagnostics but do not serialize per-file names.
            "files": [],
            "file_listing_omitted_for_privacy": True,
            "included_in_release_archive": False,
        },
        "model_manifest": {
            "version": model_manifest.get("manifest_version"),
            "updated_for": model_manifest.get("updated_for"),
            "components": [
                {key: component.get(key) for key in ("id", "role", "status", "code_license", "checkpoint_license", "dataset_license", "approved_for_commercial_use") if key in component}
                for component in model_components
            ],
        },
    }


def _app_version() -> str | None:
    path = ROOT / "backend/app/core/config.py"
    match = re.search(r'^APP_VERSION\s*=\s*["\']([^"\']+)', path.read_text(encoding="utf-8"), re.M) if path.exists() else None
    return match.group(1) if match else None


def render_markdown(data: dict[str, Any]) -> str:
    lines = [
        "# Generated Codebase Inventory",
        "",
        f"- Application version: `{data['app_version']}`",
        f"- Scanned source files: **{data['file_count']}** ({data['python_file_count']} Python files)",
        f"- Runtime data currently present: **{data['runtime_data']['file_count']} files / {data['runtime_data']['total_mib']} MiB**",
        "",
        "> Generated by `scripts/architecture/audit_codebase.py`. Runtime data inventory is diagnostic only; this report does not copy or delete data.",
        "",
        "## File types",
        "",
        "| Extension | Files |",
        "|---|---:|",
    ]
    for ext, count in data["extension_counts"].items():
        lines.append(f"| `{ext}` | {count} |")
    lines += ["", "## Large source files", "", "| File | Lines | Bytes |", "|---|---:|---:|"]
    for item in data["oversized_source_files"]:
        lines.append(f"| `{item['path']}` | {item['lines']:,} | {item['bytes']:,} |")
    lines += ["", "## Frontend mirrored asset checks", "", "| Canonical source | Static copy | Status |", "|---|---|---|"]
    for item in data["frontend_mirror_checks"]:
        status = "identical" if item["identical"] else "MISSING" if not item["both_exist"] else "DIFFERENT"
        lines.append(f"| `{item['source']}` | `{item['copy']}` | **{status}** |")
    lines += ["", "## Runtime data footprint", "",
              f"- Detected locally: **{data['runtime_data']['file_count']} files / {data['runtime_data']['total_mib']} MiB**.",
              "- Per-file names are intentionally omitted from this inventory; runtime data is excluded from release archives."]
    lines += ["", "## Model manifest snapshot", "", "| Component | Role | Status | Commercial approval |", "|---|---|---|---|"]
    for item in data["model_manifest"]["components"]:
        lines.append(f"| `{item.get('id')}` | {item.get('role', '')} | `{item.get('status', '')}` | {item.get('approved_for_commercial_use', 'not stated')} |")
    lines += ["", "## Static validation", "", f"- Python syntax parse errors: **{len(data['python_parse_errors'])}**"]
    for item in data["python_parse_errors"]:
        lines.append(f"  - `{item['path']}`: {item['parse_error']}")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    data = inventory()
    output_dir = ROOT / "docs/architecture"
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "INVENTORY.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (output_dir / "INVENTORY.md").write_text(render_markdown(data), encoding="utf-8")
    print(f"Inventory: {data['file_count']} source files; {len(data['oversized_source_files'])} files >= 1,000 lines")
    print(f"Runtime data: {data['runtime_data']['file_count']} files / {data['runtime_data']['total_mib']} MiB")
    print(f"Python syntax parse errors: {len(data['python_parse_errors'])}")
    for item in data["frontend_mirror_checks"]:
        print(f"Mirror {'OK' if item['identical'] else 'FAIL'}: {item['source']} -> {item['copy']}")
    return 1 if data["python_parse_errors"] or any(not item["identical"] for item in data["frontend_mirror_checks"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
