from threading import Event


def _video(db, project_id, location, now):
    return db.insert("source_videos", {
        "project_id": project_id, "filename": f"{location}.mp4", "path": f"/tmp/{location}.mp4",
        "uploaded_at": now, "location_name": location, "event_date": "2026-11-30", "event_time": "09:00",
    })


def test_dispatcher_prefers_unprocessed_site_before_repeat(monkeypatch, tmp_path):
    from app.core.config import paths
    from app.database import db
    from app.core.uaip import admission
    from app.workers import batch_worker
    from app.services import hardware_service

    old=paths.data
    monkeypatch.setenv("ADT_DATA_DIR",str(tmp_path/"dispatcher"));paths.refresh();db.init_db()
    now=db.now_iso();template=db.scalar("SELECT code FROM templates LIMIT 1")
    p1=db.insert("projects",{"name":"Pel. Merak","location_name":"Pel. Merak","template_code":template,"created_at":now,"updated_at":now})
    p2=db.insert("projects",{"name":"Pel. Ketapang","location_name":"Pel. Ketapang","template_code":template,"created_at":now,"updated_at":now})
    v1=_video(db,p1,"Pel. Merak",now);v2=_video(db,p2,"Pel. Ketapang",now)
    db.insert("analysis_jobs",{"video_id":v1,"status":"done","started_at":now,"finished_at":now})
    batch=db.insert("batch_jobs",{"project_id":p1,"name":"Fairness test","template_code":template,"final_duration":30,"trip_mode":"single","concurrency":1,"metadata_mode":"shared","status":"running","created_at":now})
    i1=db.insert("batch_items",{"batch_id":batch,"video_id":v1,"status":"waiting"})
    i2=db.insert("batch_items",{"batch_id":batch,"video_id":v2,"status":"waiting"})
    submitted=[]
    class Executor:
        def submit(self,fn,item_id): submitted.append(item_id)
    monkeypatch.setattr(batch_worker,"_executor",Executor())
    monkeypatch.setattr(hardware_service,"detect",lambda:{"max_concurrency":1})
    monkeypatch.setattr(admission,"capacity",lambda:1)
    monkeypatch.setattr(batch_worker,"_active",set())
    monkeypatch.setattr(batch_worker,"_active_nodes",{})
    batch_worker._stop.clear()
    try:
        assert batch_worker._dispatch_once()==1
        assert submitted==[i2]
        assert db.get("batch_items",i2)["status"]=="analyzing"
        assert db.get("batch_items",i1)["status"]=="waiting"
    finally:
        batch_worker._active.clear();batch_worker._active_nodes.clear();db.close_thread_conn();paths.data=old
