from pathlib import Path


def test_downloaded_media_mirrors_to_shared_source_library_idempotently(tmp_path, monkeypatch):
    from app.services import media_library_service as service

    video = tmp_path / "download.mp4"
    video.write_bytes(b"video-bytes")

    class FakeDB:
        def __init__(self): self.projects = None; self.videos = {}; self.next_id = 1
        def query_one(self, sql, params=()):
            if "FROM projects" in sql: return self.projects
            if "FROM source_videos" in sql:
                return next((v for v in self.videos.values() if v["path"] == params[0]), None)
            return None
        def insert(self, table, values):
            if table == "projects": self.projects = {"id": 1, **values}; return 1
            if table == "source_videos":
                vid = self.next_id; self.next_id += 1; self.videos[vid] = {"id": vid, **values}; return vid
            raise AssertionError(table)
        def get(self, table, key):
            if table == "source_videos": return self.videos.get(int(key))
            if table == "projects": return self.projects
            return None
        def get_settings(self): return {"default_concurrency": 1}
        def update(self, table, key, values): self.videos[int(key)].update(values)
        def now_iso(self): return "2026-11-25T00:00:00"

    fake = FakeDB()
    monkeypatch.setattr(service, "db", fake)
    monkeypatch.setattr(service, "all_templates", lambda: [{"code": "default"}])
    monkeypatch.setattr(service, "_ensure_library_project", lambda: 1)
    monkeypatch.setattr(service.batch_service, "create_batch", lambda *a, **k: {"id": 7})
    def add_local_paths(_batch_id, paths, infos):
        path = paths[0]
        vid = fake.insert("source_videos", {"path": path, "filename": Path(path).name,
            "metadata_json": infos[0], "source_meta_json": infos[0], "source_origin": "path"})
        return [fake.videos[vid]]
    monkeypatch.setattr(service.batch_service, "add_local_paths", add_local_paths)
    monkeypatch.setattr(service.batch_service, "start_batch", lambda _bid: {"status": "running"})
    monkeypatch.setattr(service, "_attach_existing_video_to_auto_batch", lambda video_row, info: {
        "status": "started", "batch_id": 7, "batch_item_id": 1,
        "video_id": int(video_row["id"]), "copied": False, "review_available": True})
    row = {"path": str(video), "filename": video.name, "metadata": {"title": "Original title"}}

    first = service.mirror_to_trimmer_library(row)
    second = service.mirror_to_trimmer_library(row)

    assert first["id"] == second["id"] == 1
    assert len(fake.videos) == 1
    assert first["source_origin"] == "downloader"
    assert first["source_meta_json"] == {"title": "Original title"}
