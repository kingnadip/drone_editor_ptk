from pathlib import Path
import json
import os
from scripts.ops.lifecycle_recovery import classify, record_startup


def test_stop_intent_not_exit_code(tmp_path):
    assert classify({'state':'ready'}, True) == 'intentional_stop'
    assert classify({'state':'ready'}) == 'unexpected_or_unverified_exit'
    assert classify({'state':'stopped','reason':'user_stop'}) == 'resume_after_user_stop'
    (tmp_path/'startup-state.json').write_text('{"state":"ready"}')
    assert record_startup(tmp_path,'test')['reason'] == 'unexpected_or_unverified_exit'
    assert (tmp_path/'last-recovery.json').exists()


def test_global_recovery_preserves_cancel(tmp_path,monkeypatch):
    from app.core.uaip import store
    from app.core.uaip.orchestrator import GlobalOrchestrator
    monkeypatch.setenv('DVP_UAIP_DB', str(tmp_path/'global.sqlite3'))
    o=GlobalOrchestrator()
    j=o.create_job('test','test',[{'task_key':'a','handler':'test'}]); jid=j['job_id']
    with store.connect() as c:
        c.execute("UPDATE uaip_jobs SET status='cancelling',cancel_requested=1 WHERE job_id=?",(jid,))
        c.execute("UPDATE uaip_tasks SET status='running' WHERE job_id=?",(jid,))
    o.recover_interrupted()
    assert o.get_job(jid)['status']=='cancelled'
    o.stop()


def test_download_recovery_pending_and_cancel(tmp_path):
    from app.downloader.jobs import BatchManager,Batch,Job,JobStatus
    m=BatchManager(None,tmp_path/'history'); target=tmp_path/'out'; target.mkdir()
    a=Job('a','b',1,'https://example.com','a',{},status=JobStatus.DOWNLOADING)
    b=Job('c','b',2,'https://example.com','c',{},status=JobStatus.DOWNLOADING,cancel_requested=True)
    batch=Batch('b','now',720,1,str(target),'rename',[a,b]);m.save(batch)
    assert m.load_history()==1
    assert [j.status for j in m.get('b').jobs]==[JobStatus.PENDING,JobStatus.CANCELLED]


def test_download_reconcile_completed_rename(tmp_path,monkeypatch):
    from app.downloader import jobs
    m=jobs.BatchManager(None,tmp_path/'history'); target=tmp_path/'out';target.mkdir()
    a=jobs.Job('a','b',1,'https://example.com','a',{},status=jobs.JobStatus.PROCESSING)
    batch=jobs.Batch('b','now',720,1,str(target),'rename',[a]);stage=m.staging_dir(batch);stage.mkdir(parents=True)
    source=stage/'a.mp4';source.write_bytes(b'fixture');final=target/'a.mp4'
    a.publish_intent={'staged':str(source),'final':str(final),'identity':m._file_identity(source)}
    m.save(batch);os.replace(source,final)
    monkeypatch.setattr(jobs,'record_video',lambda *a,**k:None)
    monkeypatch.setattr(jobs,'_register_shared_media',lambda *a,**k:None)
    m.load_history(); assert m.get('b').jobs[0].status==jobs.JobStatus.SUCCESS
    assert final.read_bytes()==b'fixture'


def test_download_reconcile_completed_node_day_nested_publish(tmp_path, monkeypatch):
    from app.downloader import jobs
    manager = jobs.BatchManager(None, tmp_path / "history")
    root = tmp_path / "downloads"
    root.mkdir()
    job = jobs.Job("nested", "nested-batch", 1, "https://example.com", "recording", {
        "location": "Pelabuhan Merak", "event_date": "2026-03-25",
        "standard_output_layout": "node_dd-mm-yyyy",
    }, status=jobs.JobStatus.PROCESSING)
    batch = jobs.Batch("nested-batch", "now", 720, 1, str(root), "rename", [job])
    stage_dir = manager.staging_dir(batch)
    stage_dir.mkdir(parents=True)
    staged = stage_dir / "recording.mp4"
    staged.write_bytes(b"nested-fixture")
    final = root / "Pelabuhan Merak" / "25-03-2026" / "recording.mp4"
    job.publish_intent = {
        "staged": str(staged), "final": str(final),
        "identity": manager._file_identity(staged),
    }
    manager.save(batch)
    final.parent.mkdir(parents=True)
    os.replace(staged, final)
    monkeypatch.setattr(jobs, "record_video", lambda *a, **k: None)
    monkeypatch.setattr(jobs, "_register_shared_media", lambda *a, **k: None)
    manager.load_history()
    restored = manager.get("nested-batch").jobs[0]
    assert restored.status == jobs.JobStatus.SUCCESS
    assert Path(restored.output_path) == final
    assert final.read_bytes() == b"nested-fixture"


def test_download_publish_recovery_rejects_path_outside_batch_root(tmp_path):
    from app.downloader import jobs
    manager = jobs.BatchManager(None, tmp_path / "history")
    root = tmp_path / "downloads"
    root.mkdir()
    stage_dir = manager.staging_dir(jobs.Batch("b", "now", 720, 1, str(root), "rename", []))
    stage_dir.mkdir(parents=True)
    staged = stage_dir / "recording.mp4"
    staged.write_bytes(b"fixture")
    outside = tmp_path / "outside.mp4"
    batch = jobs.Batch("b", "now", 720, 1, str(root), "rename", [])
    job = jobs.Job("j", "b", 1, "https://example.com", "recording", {},
                   status=jobs.JobStatus.PROCESSING,
                   publish_intent={"staged": str(staged), "final": str(outside),
                                   "identity": manager._file_identity(staged)})
    assert manager._recover_publish(batch, job) is False
    assert staged.is_file() and not outside.exists()
