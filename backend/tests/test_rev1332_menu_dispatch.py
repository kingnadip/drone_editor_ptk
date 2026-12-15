"""Static BAT dispatch regression; native CMD is not emulated on Linux."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MENU = (ROOT / 'start.bat').read_text()
LABELS = re.findall(r'^:([\w]+)\s*$', MENU, re.M)


def section(label):
    return re.search(rf'^:{label}\n(.*?)(?=^:|\Z)', MENU, re.M | re.S).group(1)


def test_labels_are_unique_and_all_gotos_resolve():
    assert len(LABELS) == len(set(x.lower() for x in LABELS))
    for label in re.findall(r'\bgoto\s+:([\w]+)', MENU, re.I):
        assert label in LABELS


def test_choice_dispatch_is_exact_and_complete():
    menu = section('menu')
    assert "Read-Host 'Pilih menu" in menu and 'choice /C' not in menu
    dispatch = dict(re.findall(r'^if "%MENU_RC%"=="(\d+)" goto :(\w+)$', menu, re.M))
    assert dispatch == {
        '1': 'menu_run', '2': 'menu_ai', '3': 'menu_models', '4': 'menu_diagnose',
        '5': 'menu_data', '6': 'menu_cleanup', '7': 'menu_stop', '8': 'menu_telegram',
        '9': 'menu_install_247', '10': 'menu_pause', '11': 'menu_resume',
        '12': 'menu_maintenance', '13': 'menu_exit', '99': 'menu',
    }
    assert 'set "MENU_RC=%ERRORLEVEL%"' in menu
    assert 'if "%MENU_RC%"=="99" goto :menu' in menu
    assert 'powershell.exe' not in menu and 'resolve_storage.bat' not in menu


def test_operations_are_isolated_and_return_to_menu():
    for label, target in {
        'menu_ai': 'start.bat', 'menu_models': 'SETUP_AI_STACK.bat', 'menu_install_247': 'start.bat', 'menu_maintenance': 'start.bat',
        'menu_diagnose': 'start.bat', 'menu_cleanup': 'CLEANUP_PERMANENT.bat',
        'menu_telegram': 'configure_telegram.ps1', 'menu_pause': 'start.bat', 'menu_resume': 'start.bat',
    }.items():
        body = section(label)
        assert target in body
        assert body.rstrip().endswith('goto :menu')
    assert 'goto :start_app' in section('menu_run')
    assert 'Folder data belum ada' in section('menu_data') and 'mkdir' not in section('menu_data').casefold()
    assert 'stop.bat' in section('menu_stop')
    assert 'goto :menu' in section('menu_stop') and 'goto :menu_exit' in section('menu_stop')
    assert 'exit /b 0' in section('menu_exit')
    assert MENU.count('configure_telegram.ps1') == 1


def test_check_and_prepare_use_distinct_backend_operations():
    check = (ROOT / 'start.bat').read_text(encoding='utf-8')
    prepare = (ROOT / 'SETUP_AI_STACK.bat').read_text(encoding='utf-8')
    assert 'ai_setup_menu.ps1' in check and '-StatusOnly' in check and '/ai-status' in check
    assert 'ai_setup_menu.ps1' in prepare and '-StatusOnly' not in prepare
    script = (ROOT / 'scripts/ops/ai_setup_menu.ps1').read_text(encoding='utf-8')
    assert "--status-only" in script and "--profile" in script
    assert 'if ($StatusOnly)' in script
    assert 'Get-AIManagerPython' in script and 'ai_control_probe.py' in script
    assert 'backend-venv tidak pernah disentuh' in script
