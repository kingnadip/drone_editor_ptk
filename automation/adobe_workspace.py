from __future__ import annotations

import json
import hashlib
import os
import re
import shutil
import unicodedata
from datetime import date, datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
DAYS_ID = ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"]
SUBFOLDERS = [
    "00 Exports",
    "01 Script Working Files",
    "02 RAW",
    "03 MUSIC",
    "04 Graphics",
    # 05 VO sengaja tidak dibuat: tidak diperlukan untuk workflow ini.
    "06 SFX",
    "07 Templates",
]


def _folder_settings() -> dict:
    """Load editable folder preferences saved by the Sources dashboard."""
    data_root = Path(os.environ.get("ADT_DATA_DIR", ROOT / "data")).resolve()
    p = data_root / "source_manager" / "config.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data.get("folder", {}) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _safe_folder_name(value: str) -> str:
    value = unicodedata.normalize("NFC", str(value or "")).strip()
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value)
    value = value.strip(" .")
    if not value or value in {".", ".."}:
        return "Pemantauan"
    return value[:180]


def _configured_subfolders(folder_cfg: dict) -> list[str]:
    requested = folder_cfg.get("subfolders")
    if not isinstance(requested, list) or len(requested) != len(SUBFOLDERS):
        return list(SUBFOLDERS)
    cleaned = [_safe_folder_name(str(x)) for x in requested]
    # Order is semantic: 1=Exports, 2=Working Files, 3=RAW, etc.
    if len(set(cleaned)) != len(cleaned) or any("05 VO".casefold() in x.casefold() for x in cleaned):
        return list(SUBFOLDERS)
    return cleaned


def _workspace_folder_name(pattern: str, identity: dict) -> str:
    fields = {
        "day": identity["event_day"],
        "date": datetime.strptime(identity["event_date"], "%Y-%m-%d").strftime("%d.%m.%Y"),
        "location": _token(identity["location"]),
        "time": identity["event_time"].replace(":", "."),
        "incident": _token(identity.get("incident_id") or identity.get("source_id") or "Pemantauan"),
    }
    try:
        name = pattern.format_map(fields)
    except (KeyError, ValueError):
        name = "Pemantauan_{day}_{date}_{location}".format_map(fields)
    return _safe_folder_name(name)


def _token(value: Any, fallback: str = "TanpaLokasi") -> str:
    raw = unicodedata.normalize("NFKD", str(value or ""))
    raw = raw.encode("ascii", "ignore").decode("ascii")
    raw = re.sub(r"[^A-Za-z0-9]+", "", raw)
    raw = raw[:64].strip(" ._")
    return raw or fallback


def _parse_date(value: Any, source_path: str | None = None) -> tuple[date, str]:
    if value:
        try:
            return date.fromisoformat(str(value)[:10]), "report_metadata"
        except ValueError:
            pass
    # Fallback: date is embedded in the Downloader filename DD.MM_HH.MM_...
    if source_path:
        m = re.match(r"^(\d{2})\.(\d{2})_", Path(source_path).stem)
        if m:
            try:
                return date(datetime.now().year, int(m.group(2)), int(m.group(1))), "filename_inferred_year"
            except ValueError:
                pass
        try:
            return datetime.fromtimestamp(Path(source_path).stat().st_mtime).date(), "source_file_mtime"
        except OSError:
            pass
    return date.today(), "system_date_fallback"


def _parse_time(value: Any, source_path: str | None = None) -> str:
    if value:
        text = str(value).strip().replace(".", ":")
        m = re.match(r"^(\d{1,2}):(\d{2})", text)
        if m:
            return f"{int(m.group(1)):02d}:{m.group(2)}"
    if source_path:
        m = re.match(r"^\d{2}\.\d{2}_(\d{2})\.(\d{2})_", Path(source_path).stem)
        if m:
            return f"{m.group(1)}:{m.group(2)}"
    return "00:00"


def make_project_identity(info: dict, source_path: str | None = None) -> dict:
    event_date, date_source = _parse_date(info.get("date") or info.get("event_date"), source_path)
    event_time = _parse_time(info.get("time") or info.get("event_time"), source_path)
    location = str(info.get("location") or info.get("location_name") or "Tanpa Lokasi").strip()
    traffic = str(info.get("traffic") or info.get("traffic_condition") or "Tidak Teridentifikasi").strip()
    day = DAYS_ID[event_date.weekday()]
    folder_name = f"Pemantauan_{day}_{event_date:%d.%m.%Y}_{_token(location)}"
    tz = str(info.get("timezone") or "WIB").strip()
    return {
        "folder_name": folder_name,
        "event_date": event_date.isoformat(),
        "event_date_display": f"{day}, {event_date.day} {['Januari','Februari','Maret','April','Mei','Juni','Juli','Agustus','September','Oktober','November','Desember'][event_date.month-1]} {event_date.year}",
        "event_day": day,
        "event_time": event_time,
        "event_time_display": f"{event_time.replace(':', '.') } {tz}" if event_time != "00:00" else "Waktu tidak tersedia",
        "location": location,
        "simpul": location,
        "traffic": traffic,
        "weather": info.get("weather") or "Tidak tersedia",
        "wave_height": info.get("wave_height"),
        "wave_direction": info.get("wave_direction"),
        "traffic_engineering": info.get("traffic_engineering") or "-",
        "notes": info.get("notes") or [],
        "date_source": date_source,
        "timezone": tz,
    }


def _copy_tree_missing(source: Path, destination: Path) -> int:
    """Copy master assets without overwriting per-project edits."""
    if not source.is_dir():
        return 0
    copied = 0
    for item in source.rglob("*"):
        if not item.is_file() or item.name == ".gitkeep":
            continue
        rel = item.relative_to(source)
        target = destination / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            continue
        shutil.copy2(item, target)
        copied += 1
    return copied


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)


def _seed_templates(workspace: Path, cfg: dict, identity: dict, raw_file: Path | None = None, folders: dict | None = None) -> dict:
    """Seed the exact requested project tree from the reusable master library."""
    counts: dict[str, int] = {}
    folders = folders or {name: workspace / name for name in SUBFOLDERS}
    lib = Path(cfg.get("adobe_master_library", "adobe/master_library"))
    if not lib.is_absolute():
        lib = ROOT / lib
    mappings = {
        "03 MUSIC": "03 MUSIC",
        "04 Graphics": "04 Graphics",
        "06 SFX": "06 SFX",
        "07 Templates": "07 Templates",
    }
    for src_name, dst_name in mappings.items():
        src = lib / src_name
        dst = folders[dst_name]
        counts[dst_name] = _copy_tree_missing(src, dst)

    # Import existing project-level Adobe libraries without deleting/replacing user assets.
    legacy_dirs = [
        (ROOT / "adobe" / "illustrator_assets", folders["04 Graphics"] / "Illustrator Assets"),
        (ROOT / "adobe" / "premiere_templates", folders["07 Templates"] / "Premiere"),
        (ROOT / "adobe" / "mogrt", folders["07 Templates"] / "MOGRT"),
        (ROOT / "adobe" / "export_presets", folders["07 Templates"] / "Export Presets"),
    ]
    for src, dst in legacy_dirs:
        counts[str(dst.relative_to(workspace))] = counts.get(str(dst.relative_to(workspace)), 0) + _copy_tree_missing(src, dst)

    seq_map = ROOT / "adobe" / "sequence_map.json"
    if seq_map.is_file():
        dest = folders["07 Templates"] / "sequence_map.json"
        if not dest.exists():
            shutil.copy2(seq_map, dest)
            counts["07 Templates"] = counts.get("07 Templates", 0) + 1

    master = Path(cfg.get("premiere_template_path", "adobe/premiere_templates/MASTER_TEMPLATE.prproj"))
    if not master.is_absolute():
        master = ROOT / master
    if not master.is_file():
        # Also allow the master .prproj to live in the reusable 07 Templates library.
        library_templates = Path(cfg.get("adobe_master_library", "adobe/master_library"))
        if not library_templates.is_absolute():
            library_templates = ROOT / library_templates
        candidates = sorted((folders["07 Templates"]).glob("*.prproj"))
        if not candidates:
            candidates = sorted((library_templates / "07 Templates").glob("*.prproj"))
        preferred = [p for p in candidates if p.name.lower() == "master_template.prproj"]
        if preferred or candidates:
            master = (preferred or candidates)[0]
    copied_master = None
    working_project = None
    if master.is_file():
        template_dest = folders["07 Templates"] / master.name
        if not template_dest.exists():
            shutil.copy2(master, template_dest)
        copied_master = template_dest
        # One editable Premiere project per source clip, while the master template stays immutable.
        if raw_file and raw_file.is_file():
            safe_name = _token(raw_file.stem, "Footage")
            working_project = folders["01 Script Working Files"] / f"{safe_name}.prproj"
            if not working_project.exists():
                shutil.copy2(master, working_project)
    return {
        "copy_counts": counts,
        "master_template": str(copied_master) if copied_master else None,
        "working_project": str(working_project) if working_project else None,
    }


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _link_or_copy(source: Path, destination: Path) -> str:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        try:
            if destination.stat().st_size == source.stat().st_size and _sha256(destination) == _sha256(source):
                return "already_present"
        except OSError:
            pass
        stem, suffix = destination.stem, destination.suffix
        n = 2
        while destination.exists():
            destination = destination.with_name(f"{stem}_{n}{suffix}")
            n += 1
    # Hardlink keeps RAW folders fast and space-efficient on the same volume.
    # Cross-volume or permission failures transparently fall back to a normal copy.
    try:
        os.link(source, destination)
        return "hardlink"
    except OSError:
        shutil.copy2(source, destination)
        return "copy"


def _font(size: int, bold: bool = False):
    candidates = []
    if os.name == "nt":
        candidates.extend([
            Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / ("segoeuib.ttf" if bold else "segoeui.ttf"),
            Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / ("arialbd.ttf" if bold else "arial.ttf"),
        ])
    candidates.extend([Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"), Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf")])
    for candidate in candidates:
        try:
            return ImageFont.truetype(str(candidate), size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def generate_metadata_overlay(path: Path, fields: dict, style: dict | None = None) -> None:
    """Render a transparent 1920x1080 metadata card; Premiere can import it as a still graphic."""
    style = style or {}
    width, height = int(style.get("width", 1920)), int(style.get("height", 1080))
    image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image, "RGBA")
    margin = int(width * 0.045)
    box_h = int(height * 0.205)
    box_y = height - margin - box_h
    box_w = min(int(width * 0.72), int(style.get("box_width", width * 0.72)))
    x2, y2 = margin + box_w, box_y + box_h
    draw.rounded_rectangle((margin, box_y, x2, y2), radius=26, fill=(8, 18, 31, 218), outline=(255, 255, 255, 48), width=2)
    accent_w = max(10, int(width * 0.007))
    draw.rounded_rectangle((margin, box_y, margin + accent_w, y2), radius=6, fill=(35, 153, 220, 255))
    left = margin + int(width * 0.026)
    top = box_y + int(height * 0.027)
    title_font = _font(int(height * 0.034), True)
    main_font = _font(int(height * 0.027), True)
    small_font = _font(int(height * 0.020), False)
    title = str(fields.get("PROJECT_TITLE") or "PEMANTAUAN DRONE").upper()
    line2 = " | ".join(x for x in [str(fields.get("EVENT_DATE") or fields.get("DAY_NAME") or ""), str(fields.get("EVENT_TIME") or "")] if x)
    line3 = " | ".join(x for x in [f"SIMPUL: {fields.get('NODE') or fields.get('LOCATION') or '-'}", f"LALIN: {fields.get('TRAFFIC') or '-'}"] if x)
    line4 = " | ".join(x for x in [f"CUACA: {fields.get('WEATHER') or '-'}", f"REKAYASA: {fields.get('TRAFFIC_ENGINEERING') or '-'}"] if x)
    max_text_width = box_w - (left - margin) - int(width * 0.025)
    def fit(text: str, font, max_width: int) -> str:
        if draw.textbbox((0, 0), text, font=font)[2] <= max_width:
            return text
        while text and draw.textbbox((0, 0), text + "…", font=font)[2] > max_width:
            text = text[:-1]
        return text + "…"
    draw.text((left, top), fit(title, title_font, max_text_width), font=title_font, fill=(255, 255, 255, 255))
    y = top + int(height * 0.050)
    draw.text((left, y), fit(line2, main_font, max_text_width), font=main_font, fill=(230, 240, 248, 255))
    y += int(height * 0.046)
    draw.text((left, y), fit(line3, small_font, max_text_width), font=small_font, fill=(220, 231, 239, 255))
    y += int(height * 0.034)
    draw.text((left, y), fit(line4, small_font, max_text_width), font=small_font, fill=(190, 207, 220, 255))
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, format="PNG", optimize=True)


def _read_style(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def ensure_workspace(info: dict, source_path: str, cfg: dict) -> dict:
    identity = make_project_identity(info or {}, source_path)
    folder_cfg = _folder_settings()
    root_value = str(folder_cfg.get("root") or "").strip()
    workspace_root = Path(root_value) if root_value else Path(cfg.get("adobe_workspace_root", "adobe/monitoring_projects"))
    if not workspace_root.is_absolute():
        workspace_root = ROOT / workspace_root
    pattern = str(folder_cfg.get("pattern") or "Pemantauan_{day}_{date}_{location}")
    workspace_name = _workspace_folder_name(pattern, identity)
    identity["folder_name"] = workspace_name
    workspace = workspace_root / workspace_name
    workspace.mkdir(parents=True, exist_ok=True)
    actual_names = _configured_subfolders(folder_cfg)
    # Logical keys remain stable for the rest of the pipeline; actual directory
    # names come from the dashboard, in the order displayed there.
    folders = {logical: workspace / actual for logical, actual in zip(SUBFOLDERS, actual_names)}
    for folder in folders.values():
        folder.mkdir(parents=True, exist_ok=True)
    # User explicitly does not need a VO folder. Do not create 05 VO.
    source = Path(source_path) if source_path else None
    raw_dest = (folders["02 RAW"] / source.name) if source and source.is_file() else None
    raw_mode = _link_or_copy(source, raw_dest) if source and raw_dest and source.is_file() else "pending_download"
    # Copy master assets and create one editable project per actual downloaded source.
    seeded = _seed_templates(workspace, cfg, identity, raw_dest, folders)

    text_fields = {
        "PROJECT_TITLE": f"Pemantauan {identity['location']}",
        "DAY_NAME": identity["event_day"],
        "EVENT_DATE": identity["event_date_display"],
        "EVENT_DATE_SHORT": identity["event_date"],
        "EVENT_TIME": identity["event_time_display"],
        "NODE": identity["simpul"],
        "LOCATION": identity["location"],
        "TRAFFIC": identity["traffic"],
        "WEATHER": identity["weather"],
        "TRAFFIC_ENGINEERING": identity["traffic_engineering"],
    }
    text_manifest = {
        "schema_version": 1,
        "purpose": "Pengisian teks dinamis pada template Adobe Premiere/graphic overlay.",
        "fields": text_fields,
        "metadata": identity,
        "source_file": str(source.resolve()) if source and source.is_file() else None,
        "raw_file": str(raw_dest.resolve()) if raw_dest and raw_dest.exists() else None,
    }
    text_manifest_path = folders["01 Script Working Files"] / "premiere_text_manifest.json"
    _write_json(text_manifest_path, text_manifest)

    overlay_path = None
    if bool(cfg.get("premiere_metadata_overlay_enabled", True)) and source and source.is_file():
        source_stem = _token(source.stem, "Report")
        overlay_path = folders["04 Graphics"] / f"AutoMetadata_{source_stem}.png"
        overlay_style_path = ROOT / "adobe" / "metadata_overlay_style.json"
        overlay_style = _read_style(overlay_style_path)
        generate_metadata_overlay(overlay_path, text_fields, overlay_style)

    project_manifest = {
        "schema_version": 1,
        "workspace": str(workspace.resolve()),
        "workspace_name": identity["folder_name"],
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "metadata": identity,
        "folders": {k: str(v.resolve()) for k, v in folders.items()},
        "template_seed": seeded,
        "raw_storage_mode": raw_mode,
        "raw_file": str(raw_dest.resolve()) if raw_dest and raw_dest.exists() else None,
        "text_manifest": str(text_manifest_path.resolve()),
        "metadata_overlay": str(overlay_path.resolve()) if overlay_path else None,
    }
    _write_json(workspace / "_workspace_manifest.json", project_manifest)
    return {
        "workspace_dir": str(workspace.resolve()),
        "folders": {k: str(v.resolve()) for k, v in folders.items()},
        "raw_path": str(raw_dest.resolve()) if raw_dest and raw_dest.exists() else source_path,
        "text_manifest_path": str(text_manifest_path.resolve()),
        "metadata_overlay_path": str(overlay_path.resolve()) if overlay_path else None,
        "project_copy_path": seeded.get("working_project"),
        "template_path": seeded.get("master_template"),
        "identity": identity,
        "raw_storage_mode": raw_mode,
    }


def output_path_for(entry: dict, filename: str) -> Path:
    workspace = entry.get("workspace") or {}
    folders = workspace.get("folders") or {}
    export_dir = Path(folders.get("00 Exports") or ROOT / "adobe" / "output")
    export_dir.mkdir(parents=True, exist_ok=True)
    base = Path(filename).name or "Clipped_output.mp4"
    candidate = export_dir / base
    if candidate.exists():
        suffix = (entry.get("source_key") or "source")[-6:]
        candidate = export_dir / f"{Path(base).stem}_{suffix}{Path(base).suffix}"
    return candidate
