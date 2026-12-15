"""Classify observed startup evidence without guessing who killed a process."""
import json, os, time
from pathlib import Path


def classify(previous, stop_requested=False, verified_stop=False):
    if stop_requested:
        return "intentional_stop"
    if verified_stop:
        return "resume_after_verified_stop"
    if not previous:
        return "first_start_or_no_history"
    if previous.get("reason") == "user_stop":
        return "resume_after_user_stop"
    if previous.get("state") == "watchdog_disabled":
        return "resume_after_watchdog_disabled"
    return "unexpected_or_unverified_exit"


def record_startup(log_dir: Path, root: str, log=print):
    def read(name):
        try:
            value = json.loads((log_dir / name).read_text(encoding="utf-8-sig"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}
    try:
        old = read("startup-state.json")
        verified = read("stop-verified.json")
        # A verified stop is evidence only until consumed by the next startup.
        verified_stop = verified.get("state") == "stopped"
        marker = log_dir / "stop.request"
        state = {"reason": classify(old, marker.exists(), verified_stop), "previous_state": old.get("state"),
                 "previous_updated_at": old.get("updated_at"), "root": root, "recorded_at": time.time(),
                 "note": "Unmarked exits cannot reliably distinguish power loss, crash, Task Manager or console close."}
        target = log_dir / "last-recovery.json"
        log_dir.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, target)
        if verified_stop and not marker.exists():
            (log_dir / "stop-verified.json").unlink(missing_ok=True)
        log("[RECOVERY] " + state["reason"])
        return state
    except OSError as exc:
        log(f"[WARN] Recovery diagnosis unavailable: {exc}")
        return None
