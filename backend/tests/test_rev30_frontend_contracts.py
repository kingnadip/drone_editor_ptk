from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"


def read(rel: str) -> str:
    return (FRONTEND / rel).read_text(encoding="utf-8")


def test_trimmer_hash_router_ignores_plain_section_fragments():
    source = read("src/trimmer/hooks/useApi.js")
    assert 'raw.startsWith("/")' in source
    assert "if (next) { setRoute(next); return; }" in source
    assert "document.getElementById(id)?.scrollIntoView" in source


def test_ai_studio_quick_navigation_targets_existing_sections():
    source = read("src/trimmer/pages/Models.jsx")
    ids = set(re.findall(r'Card id="(ai-[a-z-]+)"', source))
    nav = set(re.findall(r'\["(ai-[a-z-]+)"\s*,\s*"', source))
    assert nav
    assert nav <= ids
    assert "target.focus({ preventScroll: true })" in source


def test_sources_tabs_have_one_to_one_accessible_panels_and_keyboard_controls():
    source = read("public/sources-static/sources-dashboard.js")
    tab_ids = set(re.findall(r'<button id="(src-tab-[a-z-]+)"[^>]+aria-controls="(tab-[a-z-]+)"', source))
    panel_ids = set(re.findall(r'<section id="(tab-[a-z-]+)"[^>]+aria-labelledby="(src-tab-[a-z-]+)"', source))
    assert {("src-tab-youtube", "tab-youtube"), ("src-tab-institution", "tab-institution"), ("src-tab-folders", "tab-folders")} <= tab_ids
    assert {("tab-youtube", "src-tab-youtube"), ("tab-institution", "src-tab-institution"), ("tab-folders", "src-tab-folders")} <= panel_ids
    assert 'e.key==="Home"' in source and 'e.key==="End"' in source
    assert "function srcConfirm(" in source
    assert "window.confirm(" not in source and "confirm(" not in source.replace("srcConfirm(", "")


def test_compiler_uses_shared_dialog_for_project_and_media_actions():
    source = read("src/compiler/App.jsx")
    assert 'import PlatformDialog from "../shared/PlatformDialog"' in source
    assert source.count("<PlatformDialog") >= 2
    assert "window.confirm(" not in source and "window.prompt(" not in source
    assert 'kind: "prompt"' in source and 'kind: "confirm"' in source


def test_downloader_history_uses_branded_confirmation_dialog():
    source = read("src/downloader/components/DownloadHistory.tsx")
    assert "PlatformDialog" in source
    assert "confirmDeleteOpen" in source
    assert "window.confirm(" not in source
    assert 'confirmation !== "HAPUS PERMANEN"' in source


def test_all_major_modals_share_focus_trap_and_render_cannot_be_closed_mid_job():
    hook = read("src/shared/useAccessibleDialog.js")
    export = read("src/compiler/components/ExportDialog.jsx")
    trimmer = read("src/trimmer/components/ui.jsx")
    settings = read("src/downloader/components/SettingsPanel.tsx")
    assert 'event.key === "Escape"' in hook
    assert 'event.key !== "Tab"' in hook
    assert "previouslyFocused.focus({ preventScroll: true })" in hook
    modal = read("src/shared/Modal.tsx")
    assert 'from "../../shared/Modal.tsx"' in trimmer
    assert 'from "../../shared/Modal"' in settings
    assert "useAccessibleDialog(open, onClose" in modal
    assert "<Modal open" in export
    assert "canClose={!running}" in export


def test_sources_uses_same_shared_stylesheet_as_react_modules():
    source = read("public/sources-static/design-system.css")
    shared = read("src/shared/design-system.css")
    assert source == shared
    assert ".modal-backdrop > .modal" in source
    assert ".modal-head h3" in source
    assert "prefers-reduced-motion: reduce" in source


def test_platform_dialog_uses_typed_tsx_module_for_typescript_and_vite():
    assert (FRONTEND / "src/shared/PlatformDialog.tsx").is_file()
    assert not (FRONTEND / "src/shared/PlatformDialog.jsx").exists()
    assert not (FRONTEND / "src/shared/PlatformDialog.jsx.d.ts").exists()
    dialog = read("src/shared/PlatformDialog.tsx")
    assert "export interface PlatformDialogProps" in dialog
    downloader = read("src/downloader/components/DownloadHistory.tsx")
    compiler = read("src/compiler/App.jsx")
    assert 'from "../../shared/PlatformDialog"' in downloader
    assert 'from "../shared/PlatformDialog"' in compiler


def test_accessible_dialog_ref_type_matches_react_18_ref_contract():
    declaration = read("src/shared/useAccessibleDialog.d.ts")
    assert "RefObject<HTMLElement>" in declaration
    assert "RefObject<HTMLElement | null>" not in declaration


def test_startup_initializes_database_before_backend_and_does_not_block_on_ai_installs():
    start = (ROOT / "scripts" / "ops" / "startup.py").read_text(encoding="utf-8")
    main = start.split("def main() -> int:", 1)[1]
    assert "prepare_data(launcher" in main and "run_server(launcher" in main
    assert "initialize_database(launcher" not in main
    assert "CHECK_AI_LOCAL.bat" not in main
    assert "INSTALL_AI_PIPELINE_AUTO.bat" not in main
