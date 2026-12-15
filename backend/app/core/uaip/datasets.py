from __future__ import annotations
import json
from pathlib import Path
from . import store

RETIRED_DATASET_IDS = frozenset({"visdrone_det", "visdrone_mot", "visdrone_official", "visdrone2019_det_dataset", "visdrone2019_mot_dataset", "uavdt", "dronevehicle", "dota", "jatayu", "vaid", "transset", "uavid", "cityscapes", "bdd100k", "mapillary_vistas", "deepglobe", "indotraffic", "indonesia_drone_local", "hagdavs_aerial_dataset", "drone_road_aerial_dataset", "uav_road_vehicles_voc", "songdo_vision_v2", "songdo_vision_v2_train", "songdo_vision_v2_test"})

CATALOG_PATH = Path(__file__).with_name("dataset_catalog.json")


def catalog() -> list[dict]: return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def synchronize_catalog() -> int:
    store.init_db(); rows = catalog()
    with store.connect() as con:
        for item in rows:
            previous = con.execute("SELECT metadata_json FROM uaip_datasets WHERE dataset_id=? AND version=?", (item["dataset_id"],item.get("version","catalog"))).fetchone()
            metadata = {**item, **(store.json_load(previous["metadata_json"], {}) if previous else {})}
            con.execute("""INSERT INTO uaip_datasets(dataset_id,name,version,status,license,source_url,metadata_json,updated_at)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(dataset_id,version) DO UPDATE SET
                name=excluded.name,license=excluded.license,source_url=COALESCE(uaip_datasets.source_url,excluded.source_url),
                metadata_json=excluded.metadata_json,updated_at=excluded.updated_at""",
                (item["dataset_id"],item["name"],item.get("version","catalog"),item.get("status","catalogued"),
                 item.get("license"),item.get("source_url"),store.json_dump(metadata),store.now()))
    return len(rows)


def list_datasets() -> list[dict]:
    synchronize_catalog()
    with store.connect() as con:
        rows=con.execute("SELECT * FROM uaip_datasets ORDER BY name").fetchall()
    result = [{"dataset_id":r["dataset_id"],"name":r["name"],"version":r["version"],"status":r["status"],
               "license":r["license"],"source_url":r["source_url"],"metadata":store.json_load(r["metadata_json"]),
               "production_eligible":r["dataset_id"] in production_catalog_ids()} for r in rows if r["dataset_id"] not in RETIRED_DATASET_IDS]
    # Manual uploads are held in the persistent Dataset Manager manifest rather
    # than the provisioning catalog. Include them in this read model without
    # silently approving license or production eligibility.
    try:
        from ...services import dataset_manager
        known = {(x["dataset_id"], x["version"]) for x in result}
        for item in dataset_manager.list_datasets():
            key = (str(item.get("dataset_id")), str(item.get("version")))
            if key in known:
                continue
            result.append({
                "dataset_id": key[0], "name": item.get("name") or key[0], "version": key[1],
                "status": item.get("status") or "uploaded", "license": item.get("license"),
                "source_url": item.get("source_url"), "production_eligible": False,
                "metadata": {"dataset_manager": True, "license_status": item.get("license_status"),
                             "archive_size_bytes": item.get("archive_size_bytes"),
                             "archive_sha256": item.get("archive_sha256"),
                             "training_ready": bool(item.get("training_ready")),
                             "training_blockers": (item.get("preparation") or {}).get("training_blockers", []),
                             "category": item.get("category"), "extraction_path": item.get("extraction_path")}
            })
    except Exception:
        pass
    return sorted(result, key=lambda x: str(x.get("name") or "").casefold())


def register_dataset(dataset_id: str, name: str, version: str, license: str, source_url: str | None,
                     metadata: dict | None = None) -> dict:
    if dataset_id in RETIRED_DATASET_IDS:
        raise ValueError("Dataset retired from the open production catalogue")
    with store.connect() as con:
        con.execute("""INSERT INTO uaip_datasets(dataset_id,name,version,status,license,source_url,metadata_json,updated_at)
            VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(dataset_id,version) DO UPDATE SET
            name=excluded.name,license=excluded.license,source_url=excluded.source_url,metadata_json=excluded.metadata_json,updated_at=excluded.updated_at""",
            (dataset_id,name,version,"registered",license,source_url,store.json_dump(metadata or {}),store.now()))
    return next(x for x in list_datasets() if x["dataset_id"]==dataset_id and x["version"]==version)


def update_dataset_state(dataset_id: str, version: str, status: str, *, local_path: str | None = None,
                        sha256: str | None = None, metadata: dict | None = None) -> dict:
    """Update a specific dataset version without overwriting another version."""
    with store.connect() as con:
        row = con.execute("SELECT * FROM uaip_datasets WHERE dataset_id=? AND version=?",
                          (dataset_id, version)).fetchone()
        if not row:
            raise KeyError(f"{dataset_id}:{version}")
        current = store.json_load(row["metadata_json"], {})
        current.update(metadata or {})
        if local_path:
            current["local_path"] = local_path
        if sha256:
            current["sha256"] = sha256
        con.execute("UPDATE uaip_datasets SET status=?,metadata_json=?,updated_at=? WHERE dataset_id=? AND version=?",
                    (status, store.json_dump(current), store.now(), dataset_id, version))
    return next(x for x in list_datasets() if x["dataset_id"] == dataset_id and x["version"] == version)


def production_catalog_ids():
    return {'coco'}
