"""Read-only project/site catalog for Multi-PC ownership; no map projection."""
from __future__ import annotations
import sqlite3
from ..core.config import paths
from .site_identity import key, points


def catalog():
    if not paths.database.is_file():
        return []
    con = sqlite3.connect(paths.database.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
    con.row_factory = sqlite3.Row
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='projects'").fetchone():
            return []
        projects = [dict(row) | {"points": []} for row in con.execute("SELECT id,name,location_name FROM projects ORDER BY name,id")]
        by_id = {project["id"]: project for project in projects}
        seen = {project["id"]: set() for project in projects}

        def add(project_id, name):
            if project_id not in by_id:
                return
            for site in points(name):
                site_key = key(site)
                if site_key and site_key not in seen[project_id]:
                    seen[project_id].add(site_key)
                    by_id[project_id]["points"].append(site)

        for project in projects:
            add(project["id"], project["name"] if len(points(project["name"])) > 1 else (project["location_name"] or project["name"]))
        for table in ("location_groups", "source_videos"):
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                continue
            for row in con.execute(f"SELECT DISTINCT project_id,location_name FROM {table} WHERE location_name IS NOT NULL AND trim(location_name) != ''"):
                add(row[0], row[1])
        return projects
    finally:
        con.close()
