"""Collect a no-install diagnostic report for Windows startup failures."""
from __future__ import annotations
import json, os, platform, shutil, socket, subprocess, sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / 'backend'
FRONTEND = ROOT / 'frontend'
sys.path.insert(0, str(BACKEND))
from app.core.storage_layout import resolve_storage_layout
_LAYOUT = resolve_storage_layout(app_root=ROOT)
VENV_PY = _LAYOUT.python_env / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')

def probe(cmd: list[str], timeout: int = 12, *, cwd: Path | None = None, env: dict | None = None) -> dict:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False,
                           cwd=str(cwd) if cwd else None, env=env)
        return {'ok': p.returncode == 0, 'code': p.returncode, 'stdout': (p.stdout or '').strip()[-1200:],
                'stderr': (p.stderr or '').strip()[-1200:]}
    except Exception as exc:
        return {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}

def port_state(port: int) -> str:
    s = socket.socket()
    try:
        s.settimeout(.4)
        return 'open/listening' if s.connect_ex(('127.0.0.1', port)) == 0 else 'free'
    finally: s.close()

def main() -> int:
    log_dir = _LAYOUT.logs
    log_dir.mkdir(parents=True, exist_ok=True)
    npm = shutil.which('npm')
    node = shutil.which('node')
    bundle = FRONTEND / 'dist' / 'index.html'
    backend_env = os.environ.copy()
    backend_env['PYTHONPATH'] = str(BACKEND) + os.pathsep + backend_env.get('PYTHONPATH', '')
    import_code = 'import fastapi,uvicorn,numpy,cv2,psutil,yt_dlp,supervision,imageio_ffmpeg; from app.downloader.ytdlp import find_ffmpeg; from app.main import app; assert find_ffmpeg(); print("imports OK")'
    venv_result = probe([str(VENV_PY), '-c', import_code], cwd=BACKEND, env=backend_env) if VENV_PY.exists() else {'ok': False, 'error': 'virtual environment not found'}
    system_result = probe([sys.executable, '-c', import_code], cwd=BACKEND, env=backend_env)
    report = {
        'created_at': datetime.now().astimezone().isoformat(),
        'project_root': str(ROOT),
        'platform': platform.platform(),
        'system_python': {'executable': sys.executable, 'version': sys.version, 'bits': 64 if sys.maxsize > 2**32 else 32, 'import_smoke': system_result},
        'venv_python': str(VENV_PY),
        'venv_import_smoke': venv_result,
        'node': probe([node, '--version']) if node else {'ok': False, 'error': 'node not found'},
        'npm': probe([npm, '--version']) if npm else {'ok': False, 'error': 'npm not found'},
        'frontend': {'index_exists': (FRONTEND / 'index.html').is_file(), 'dist_exists': bundle.is_file(),
                     'dist_bytes': bundle.stat().st_size if bundle.is_file() else 0,
                     'node_modules_exists': (FRONTEND / 'node_modules').is_dir(),
                     'offline_recovery_exists': (FRONTEND / 'offline' / 'index.html').is_file()},
        'ffmpeg': shutil.which('ffmpeg'), 'ffprobe': shutil.which('ffprobe'),
        'ports': {str(p): port_state(p) for p in range(8000, 8011)},
        'data_dir': os.environ.get('ADT_DATA_DIR') or os.environ.get('DVP_DATA_DIR'),
    }
    out = log_dir / f'diagnose-{datetime.now():%Y%m%d-%H%M%S}.json'
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
    print('=' * 68)
    print('DRONE VIDEO PLATFORM — DIAGNOSIS')
    print('=' * 68)
    print('Folder aplikasi :', ROOT)
    print('Python          :', sys.version.split()[0], '(64-bit)' if sys.maxsize > 2**32 else '(32-bit)')
    print('Backend venv    :', 'OK' if report['venv_import_smoke'].get('ok') else 'GAGAL / BELUM ADA')
    print('Node.js         :', report['node'].get('stdout') or report['node'].get('error'))
    print('npm             :', report['npm'].get('stdout') or report['npm'].get('error'))
    print('Frontend dist   :', 'ADA' if report['frontend']['dist_exists'] else 'BELUM ADA')
    print('Recovery page   :', 'ADA' if report['frontend']['offline_recovery_exists'] else 'TIDAK ADA')
    print('Port            :', report['ports'])
    print('Laporan JSON    :', out)
    print('Log startup     :', log_dir)
    return 0 if (report['venv_import_smoke'].get('ok') or system_result.get('ok')) else 1

if __name__ == '__main__': raise SystemExit(main())
