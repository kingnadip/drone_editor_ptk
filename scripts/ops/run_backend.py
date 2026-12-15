"""Uvicorn runner with portable cooperative stop, including hidden Windows jobs."""
from pathlib import Path
import argparse
import os
import sys
import json
import traceback
from datetime import datetime

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'backend'))
import uvicorn

class StopAwareServer(uvicorn.Server):
    def __init__(self, config):
        super().__init__(config)
        self.exit_signal = None

    def handle_exit(self, sig, frame):
        self.exit_signal = int(sig) if sig is not None else None
        try:
            import signal
            signal_name = signal.Signals(sig).name if sig is not None else "unknown"
        except Exception:
            signal_name = str(sig)
        print(f"[BACKEND_SIGNAL] received={signal_name} value={self.exit_signal} stop_marker={stop_marker().exists()}", flush=True)
        return super().handle_exit(sig, frame)

    async def on_tick(self, counter: int) -> bool:
        if counter % 10 == 0 and stop_marker().exists():
            self.should_exit = True
        return await super().on_tick(counter)

def stop_marker() -> Path:
    data = Path(os.environ.get('ADT_DATA_DIR') or os.environ.get('DVP_DATA_DIR') or ROOT / 'data')
    return data.parent / 'logs' / 'stop.request'

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, required=True)
    args = parser.parse_args()
    if stop_marker().exists():
        return 0
    server = StopAwareServer(uvicorn.Config('app.main:app', host='127.0.0.1', port=args.port,
                                           access_log=False, timeout_graceful_shutdown=15))
    exception_summary = None
    try:
        print(f"[BACKEND_RUNNER_START] pid={os.getpid()} port={args.port} root={ROOT}", flush=True)
        server.run()
    except BaseException as exc:
        # Preserve the full cause in the same launcher log. Uvicorn normally logs
        # application exceptions, but an outer guard makes runner-level failures
        # explicit and prevents an opaque exit code 1.
        exception_summary = f"{type(exc).__name__}: {exc}"
        print(f"[BACKEND_RUNNER_FATAL] {exception_summary}", flush=True)
        traceback.print_exc()
        _write_exit_diagnostic(args.port, server, exception_summary)
        return 70
    _write_exit_diagnostic(args.port, server, exception_summary)
    if stop_marker().exists():
        print("[BACKEND_RUNNER_EXIT] cooperative operator stop marker detected.", flush=True)
        return 0
    if not server.started:
        print("[BACKEND_RUNNER_EXIT] ASGI server never reached started=True; inspect lifespan/import traceback above.", flush=True)
        return 71
    print("[BACKEND_RUNNER_EXIT] Uvicorn server loop ended after successful startup without stop marker.", flush=True)
    return 72


def _write_exit_diagnostic(port: int, server, exception_summary: str | None = None) -> None:
    try:
        import signal
        signal_name = signal.Signals(server.exit_signal).name if server.exit_signal is not None else None
    except Exception:
        signal_name = str(server.exit_signal) if server.exit_signal is not None else None
    payload = {
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
        "pid": os.getpid(), "port": int(port), "started": bool(server.started),
        "should_exit": bool(server.should_exit), "force_exit": bool(server.force_exit),
        "signal": signal_name, "signal_number": server.exit_signal,
        "stop_marker_present": stop_marker().exists(),
        "exception": exception_summary,
        "interpretation": ("operator_stop" if stop_marker().exists() else
                           "external_signal" if server.exit_signal is not None else
                           "runner_exception" if exception_summary else
                           "unexpected_server_loop_end"),
    }
    target = stop_marker().parent / "backend-runner-exit.json"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, target)
    except OSError as exc:
        print(f"[BACKEND_DIAGNOSTIC_WRITE_FAILED] {type(exc).__name__}: {exc}", flush=True)
    print("[BACKEND_RUNNER_EXIT_DIAGNOSTIC] " + json.dumps(payload, ensure_ascii=False), flush=True)

if __name__ == '__main__':
    raise SystemExit(main())
