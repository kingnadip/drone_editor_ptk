from __future__ import annotations

"""Run UAIP provisioning directly from the AI Manager BAT, without a live API server."""
import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))


def _profile_ids(profile: str, specs: dict[str, dict]) -> set[str]:
    from app.core.uaip import provisioning
    if profile == "resume":
        return set(provisioning.operator_enabled_item_ids())
    return provisioning.operator_profile_item_ids(profile, specs)


def _ordered(ids: set[str], specs: dict[str, dict]) -> list[str]:
    output: list[str] = []
    visiting: set[str] = set()
    visited: set[str] = set()
    def visit(item_id: str):
        if item_id in visited:
            return
        if item_id in visiting:
            raise ValueError(f"Siklus dependensi provisioning: {item_id}")
        if item_id not in specs:
            raise ValueError(f"Komponen tidak ada di manifest: {item_id}")
        visiting.add(item_id)
        spec = specs[item_id]
        dependencies = spec.get("requires_items") or ([spec["requires_item"]] if spec.get("requires_item") else [])
        for dependency in dependencies:
            if dependency in ids:
                visit(str(dependency))
        visiting.remove(item_id)
        visited.add(item_id)
        output.append(item_id)
    for item_id in sorted(ids, key=lambda value: (int(specs.get(value, {}).get("priority", 50)), value)):
        visit(item_id)
    return output


def _group_label(item_id: str) -> str:
    groups = (
        ({"yolox_s_baseline", "onnx_runtime_cpu", "rtdetrv4_s_primary", "openvino_cpu_runtime"},
         "BAGIAN 1/4 · CORE DETECTOR & INFERENCE"),
        ({"classical_ml_runtime", "torch_mobile_s3d", "s3d_temporal_checkpoint", "training_tools"},
         "BAGIAN 2/4 · TEMPORAL VISION & TRAINING"),
        ({"paddle_ocr_runtime"}, "BAGIAN 3/4 · OCR"),
        ({"ollama_moondream_vision", "coco_val2017_dataset"},
         "BAGIAN 4/4 · LOCAL VISION & DATASET"),
        ({"yolo11_runtime", "yolo11n_agpl"}, "BAGIAN AGPL · YOLO11"),
    )
    for ids, label in groups:
        if item_id in ids:
            return label
    return "KOMPONEN TAMBAHAN"


def _print_status(status: dict):
    by_state = status.get("by_state") or {}
    print("\nUAIP provisioning · status lokal (tanpa API server)")
    print(f"Validated/ready : {status.get('ready', 0)}/{status.get('total', 0)}")
    print(f"Assets prepared : {status.get('assets_prepared', 0)}/{status.get('total', 0)}")
    print("States          : " + ", ".join(f"{key}={value}" for key, value in sorted(by_state.items())))
    for item in status.get("items", []):
        print(f"[{item.get('state','?'):20}] {item.get('item_id')} · {item.get('progress',0):.0f}%")
        if item.get("phase"):
            print("  phase=" + str(item["phase"]) + " · attempt=" + str(item.get("attempt", 0)))
        if item.get("error"):
            print("  " + str(item["error"]))



def _acquire_install_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open("a+b")
    stream.seek(0, os.SEEK_END)
    if stream.tell() == 0:
        stream.write(b"\\0")
        stream.flush()
    stream.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return stream
    except (OSError, BlockingIOError):
        stream.close()
        return None


def _release_install_lock(stream) -> None:
    if stream is None:
        return
    try:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        stream.close()
    except OSError:
        pass

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=["core", "temporal_vision", "training", "ocr", "local_vision", "yolo11", "all_safe", "full", "resume"])
    parser.add_argument("--ack-agpl", action="store_true")
    parser.add_argument("--status-only", action="store_true")
    args = parser.parse_args()

    try:
        from app.core.config import paths
        from app.core.uaip import provisioning, store

        # AI provisioning is isolated from the main application DB. Do not call
        # Paths.ensure(): it can create/overwrite the user's authoritative storage anchor.
        # The PowerShell manager selects the shared or explicitly confirmed standalone
        # workspace and passes its paths through the environment.
        if args.status_only:
            if not store.db_path().is_file():
                print("UAIP provisioning ledger belum tersedia; status kosong (read-only, tidak membuat database; tanpa API server).")
                return 0
            try:
                _print_status(provisioning.provisioning_status(read_only=True))
            except Exception as exc:
                print(f"[WARN] Ledger status tidak dapat dibaca secara read-only: {type(exc).__name__}: {exc}")
                return 2
            return 0

        # Foreground AI Manager installs should expose live transfer/installer progress in CMD.
        # Background workers do not set this flag and continue writing to their managed logs.
        os.environ["DVP_CLI_PROGRESS"] = "1"
        os.environ.setdefault("PIP_PROGRESS_BAR", "on")

        from app.core.uaip.provisioning import runtime_root, cache_root
        required_dirs = [paths.data, paths.database_dir, paths.models, paths.dataset,
                         paths.logs, paths.temporary, runtime_root(), cache_root()]
        for directory in required_dirs:
            directory.mkdir(parents=True, exist_ok=True)
        store.init_db()
        provisioning.sync_manifest()
        if not args.profile:
            parser.error("Pilih --profile atau --status-only")

        specs = {str(item["item_id"]): item for item in provisioning.manifest().get("items", []) if item.get("item_id")}
        selected = _profile_ids(args.profile, specs)
        if args.profile == "resume" and not selected:
            print("Tidak ada pilihan operator tersimpan untuk dilanjutkan; tidak ada komponen baru yang dipilih.")
            try:
                _print_status(provisioning.provisioning_status(read_only=True))
            except Exception as exc:
                print(f"[WARN] Ledger status tidak dapat dibaca secara read-only: {type(exc).__name__}: {exc}")
                return 2
            return 0
        missing = selected - set(specs)
        if missing:
            raise ValueError("Item pilihan tidak tersedia: " + ", ".join(sorted(missing)))
        expanded = provisioning._expand_operator_item_dependencies(selected, specs)
        agpl = sorted(item_id for item_id in expanded if specs[item_id].get("license_profile") == "agpl_compatible")
        if agpl and not args.ack_agpl:
            raise PermissionError("Profil membutuhkan --ack-agpl setelah persetujuan operator eksplisit: " + ", ".join(agpl))
        if agpl and not bool(provisioning.config().get("allow_agpl_models", False)):
            raise PermissionError("allow_agpl_models=false pada config/uaip/provisioning.json; policy tidak diubah oleh installer.")

        # Record only selected components/profiles. Existing choices and license records are merged.
        prefs = provisioning._load_operator_preferences()
        enabled = set(prefs.get("enabled_item_ids", [])) | expanded
        prefs["enabled_item_ids"] = sorted(enabled)
        profiles = set(prefs.get("enabled_profiles", [])) | {args.profile}
        prefs["enabled_profiles"] = sorted(profiles)
        acknowledgements = dict(prefs.get("license_acknowledgements", {}))
        timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for item_id in agpl:
            acknowledgements[item_id] = {"license": "AGPL-3.0", "acknowledged_at": timestamp,
                                         "profile": args.profile, "explicit_operator_acknowledgement": True}
        prefs["license_acknowledgements"] = acknowledgements
        prefs["updated_at"] = timestamp
        provisioning._save_operator_preferences(prefs)

        cli_lock = _acquire_install_lock(Path(paths.logs) / "uaip-provisioning-cli.lock")
        if cli_lock is None:
            print("[BUSY] Provisioning lain sedang berjalan. Tidak ada installer kedua yang dimulai; status dapat diperiksa secara read-only.")
            return 3
        try:
            order = _ordered(expanded, specs)
            print(f"\nProfil: {args.profile} | komponen terpilih + dependensi: {len(order)}")
            print("Runtime ledger: " + str(store.db_path()))
            print("Mode: installer lokal langsung; API server tidak diperlukan.")
            failures = 0
            last_group = None
            for index, item_id in enumerate(order, start=1):
                title = specs[item_id].get("title") or item_id
                group = _group_label(item_id)
                if group != last_group:
                    print(f"\n{'=' * 68}\n{group}\n{'=' * 68}", flush=True)
                    last_group = group
                print(f"\n[{index}/{len(order)}] {title} ({item_id})", flush=True)
                try:
                    result = provisioning._execute_item({"item_id": item_id})
                    state = str(result.get("state") or "unknown")
                    print(f"[STATE] {state} · {result.get('reason') or result.get('note') or result.get('error') or ''}", flush=True)
                    if state != "ready":
                        if state in {"failed", "blocked_license", "blocked_platform"}:
                            failures += 1
                except KeyboardInterrupt:
                    print("\n[STOP] Dihentikan operator. File parsial/verified cache dipertahankan untuk resume.")
                    return 130
                except Exception as exc:
                    failures += 1
                    print(f"[ERROR] {type(exc).__name__}: {exc}", flush=True)
            final_status = provisioning.provisioning_status()
            _print_status(final_status)
            by_id = {str(row.get("item_id")): row for row in final_status.get("items", [])}
            not_ready = []
            for item_id in order:
                row = by_id.get(item_id, {})
                state = str(row.get("state") or "not_registered")
                if state != "ready":
                    not_ready.append((item_id, state, str(row.get("error") or "")))
            if not_ready:
                print("\n[INCOMPLETE] Profil belum seluruhnya siap; tidak akan dilaporkan sukses palsu.")
                for item_id, state, reason in not_ready:
                    print(f"  - {item_id}: {state}" + (f" · {reason}" if reason else ""))
                print("Checkpoint, file parsial, dan cache terverifikasi dipertahankan. Gunakan menu 9 untuk melanjutkan komponen yang belum siap.")
                return 2
            print("\n[VERIFIED] Seluruh komponen terpilih berstatus ready dan lolos pemeriksaan lokal.")
            return 0
        finally:
            _release_install_lock(cli_lock)
    except KeyboardInterrupt:
        print("\n[STOP] Dibatalkan operator. Data persisten dan cache terverifikasi dipertahankan.")
        return 130
    except Exception as exc:
        print(f"[FATAL] {type(exc).__name__}: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
