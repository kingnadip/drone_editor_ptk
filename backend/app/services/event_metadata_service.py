"""Optional local-LLM extraction of explicit event metadata after media intake.

The extractor is enrichment-only: it never gates or delays authorized downloads,
never substitutes YouTube publication time, and never overwrites deterministic
fields already parsed from the video's title or structured report metadata.
"""
from __future__ import annotations

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from ..database import db
from ..core.logging_setup import get_logger

log = get_logger("event_metadata")
_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="local-event-metadata")
_PENDING: set[str] = set()
_LOCK = threading.Lock()


def _parse_local_llm(metadata: dict) -> dict:
    from . import ai_connectors
    cfg = ai_connectors.get_config()
    if not cfg.get("ollama_enabled") or not cfg.get("ollama_model"):
        return {"status": "skipped", "reason": "LLM lokal belum dikonfigurasi."}
    status = ai_connectors.ollama_status(cfg)
    if not status.get("available") or not status.get("selected_model_available"):
        return {"status": "skipped", "reason": "Runtime/model LLM lokal belum tersedia."}
    title = str(metadata.get("original_youtube_title") or metadata.get("title") or "")[:500]
    description = str(metadata.get("description") or "")[:1800]
    tags = metadata.get("tags") if isinstance(metadata.get("tags"), list) else []
    prompt = (
        "Ekstrak hanya fakta kejadian transportasi yang tertulis eksplisit pada judul/deskripsi/tag video. "
        "Jangan gunakan tanggal publikasi YouTube, waktu upload, tanggal sistem, atau tebakan. "
        "Jangan mengarang nilai yang tidak ada; gunakan null. Hari harus konsisten dengan tanggal kalender. "
        "Nama simpul harus nama lokasi/fasilitas fisik, bukan channel, uploader, instansi, atau wilayah penerbit. "
        "Kondisi lalu lintas hanya salah satu dari Lancar, Ramai, Padat, Padat Merayap, Macet, atau null. "
        "Waktu format HH:MM; tanggal format YYYY-MM-DD; zona WIB/WITA/WIT atau null. Keluarkan JSON saja: "
        "{\"node_name\":null,\"event_date\":null,\"weekday\":null,\"event_time\":null,\"timezone\":null,\"traffic\":null,\"evidence\":[]}.\n"
        f"JUDUL: {title}\nDESKRIPSI: {description}\nTAG: {json.dumps(tags[:30], ensure_ascii=False)}"
    )
    payload = {"model": status.get("selected_model") or cfg.get("ollama_model"),
               "messages": [{"role": "system", "content": "Anda mengekstrak metadata kejadian secara konservatif. Jangan menebak. JSON saja."},
                            {"role": "user", "content": prompt}],
               "stream": False, "format": "json", "options": {"temperature": 0, "num_predict": 180}}
    try:
        response = ai_connectors._request_json(str(status.get("base_url")) + "/api/chat", payload, timeout=12)
        parsed = json.loads(((response.get("message") or {}).get("content") or "{}").strip())
        if not isinstance(parsed, dict):
            raise ValueError("Respons LLM bukan objek JSON.")
    except Exception as exc:  # noqa: BLE001
        return {"status": "warning", "reason": f"Ekstraksi LLM gagal: {type(exc).__name__}: {str(exc)[:180]}"}

    result = {"status": "completed", "model": status.get("selected_model") or cfg.get("ollama_model"),
              "evidence": [str(x)[:180] for x in parsed.get("evidence", [])[:8]] if isinstance(parsed.get("evidence"), list) else []}
    # Only return fields with strict shape/allowlist validation.
    node = str(parsed.get("node_name") or "").strip()
    if node:
        from .node_naming import normalize_transport_node_name, has_transport_facility_marker, is_organization_label
        normalized = normalize_transport_node_name(node)
        if normalized and has_transport_facility_marker(normalized) and not is_organization_label(normalized):
            result["node_name"] = normalized
    event_date = str(parsed.get("event_date") or "").strip()
    try:
        date.fromisoformat(event_date)
        result["event_date"] = event_date
        result["weekday"] = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")[date.fromisoformat(event_date).weekday()]
    except ValueError:
        pass
    event_time = str(parsed.get("event_time") or "").strip()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", event_time)
    if match and int(match.group(1)) < 24 and int(match.group(2)) < 60:
        result["event_time"] = f"{int(match.group(1)):02d}:{int(match.group(2)):02d}"
    zone = str(parsed.get("timezone") or "").upper()
    if zone in {"WIB", "WITA", "WIT"}:
        result["timezone"] = zone
    traffic = str(parsed.get("traffic") or "").strip().casefold()
    traffic_map = {"lancar": "Lancar", "ramai": "Ramai", "padat": "Padat",
                   "padat merayap": "Padat Merayap", "macet": "Macet"}
    if traffic in traffic_map:
        result["traffic"] = traffic_map[traffic]
    return result


def _merge_into_library(media_id: int, path: str, extracted: dict) -> None:
    row = db.query_one("SELECT metadata_json FROM media_library WHERE id=?", (media_id,)) or {}
    raw = row.get("metadata") if isinstance(row.get("metadata"), dict) else row.get("metadata_json")
    if isinstance(raw, str):
        try: raw = json.loads(raw or "{}")
        except (TypeError, ValueError): raw = {}
    metadata = dict(raw) if isinstance(raw, dict) else {}
    event = dict(metadata.get("event_metadata_llm") or {})
    event.update(extracted)
    metadata["event_metadata_llm"] = event
    # Deterministic title/report values have priority. LLM fills only missing fields.
    for source_key, target_key in (("node_name", "location"), ("event_date", "date"),
                                   ("event_time", "time"), ("traffic", "traffic")):
        value = extracted.get(source_key)
        if value and not metadata.get(target_key):
            metadata[target_key] = value
    if extracted.get("timezone") and not metadata.get("event_timezone"):
        metadata["event_timezone"] = extracted["timezone"]
    if metadata.get("date") and not metadata.get("weekday"):
        try:
            metadata["weekday"] = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")[date.fromisoformat(str(metadata["date"])).weekday()]
        except ValueError:
            pass
    db.update("media_library", media_id, {"metadata_json": metadata, "updated_at": db.now_iso()})
    source = db.query_one("SELECT id, batch_id, location_group_id, filename, metadata_json, source_meta_json FROM source_videos WHERE path=? ORDER BY id LIMIT 1", (str(Path(path).resolve()),))
    if not source:
        return
    def obj(value):
        if isinstance(value, dict): return value
        try: return json.loads(value or "{}") if isinstance(value, str) else {}
        except (TypeError, ValueError): return {}
    db.update("source_videos", int(source["id"]), {
        "location_name": metadata.get("location") or metadata.get("location_name"),
        "event_date": metadata.get("date") or metadata.get("event_date"),
        "event_time": metadata.get("time") or metadata.get("event_time"),
        "traffic_condition": metadata.get("traffic") or metadata.get("traffic_condition"),
        "metadata_json": {**obj(source.get("metadata_json")), **metadata},
        "source_meta_json": {**obj(source.get("source_meta_json")), **metadata},
    })
    if source.get("location_group_id"):
        group_values = {"location_name": metadata.get("location"), "event_date": metadata.get("date"),
                        "event_time": metadata.get("time"), "traffic_condition": metadata.get("traffic")}
        db.update("location_groups", int(source["location_group_id"]),
                  {key: value for key, value in group_values.items() if value})
    if source.get("batch_id"):
        try:
            from .media_library_service import _reconcile_auto_batch_node_name
            _reconcile_auto_batch_node_name(int(source["batch_id"]), metadata)
        except Exception:
            pass


def schedule(media_id: int, path: str, metadata: dict) -> bool:
    key = str(Path(path).resolve())
    with _LOCK:
        if key in _PENDING:
            return False
        _PENDING.add(key)

    def work():
        try:
            extracted = _parse_local_llm(metadata)
            _merge_into_library(media_id, key, extracted)
        except Exception:
            log.exception("Enrichment metadata kejadian gagal untuk %s", Path(key).name)
        finally:
            with _LOCK:
                _PENDING.discard(key)
    try:
        _EXECUTOR.submit(work)
        return True
    except Exception:
        with _LOCK:
            _PENDING.discard(key)
        return False
