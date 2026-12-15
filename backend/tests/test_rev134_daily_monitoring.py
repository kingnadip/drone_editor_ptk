import json, subprocess
from pathlib import Path
import pytest
from PIL import Image
from app.services import daily_monitoring as dm
from app.core.config import paths
from app.database import db

@pytest.fixture
def workspace(monkeypatch,tmp_path):
    old=paths.data; monkeypatch.setenv('ADT_DATA_DIR',str(tmp_path)); paths.refresh(); db.init_db()
    yield tmp_path
    db.close_thread_conn(); monkeypatch.setenv('ADT_DATA_DIR',str(old)); paths.refresh()

def test_real_db_full_master_month_and_alias(workspace):
    names=dm.lookup(dm.config())[0]; assert len(names)==92
    r=dm.daily(2028,2); assert len(r['rows'])==92*29; assert len(r['rows'][0]['slots'])==24
    assert dm.daily(2025,1,1)['rows'][0]['date']=='2025-01-01'
    with pytest.raises(ValueError): dm.daily(2029,2,29)
    with pytest.raises(ValueError): dm.daily(2030,13)
    p=workspace/'source.mp4';p.write_bytes(b'test')
    pid=db.insert('projects',{'name':'test','template_code':db.query('SELECT code FROM templates')[0]['code'],'created_at':db.now_iso(),'updated_at':db.now_iso()})
    for t in ('08:15','08:45'):
        db.insert('source_videos',{'project_id':pid,'filename':'test.mp4','path':str(p),'event_date':'2026-11-30','event_time':t,'location_name':'Pelabuhan Gilimanuk Rabu','uploaded_at':db.now_iso()})
    row=dm.daily(2026,11,30,'Pel. Gilimanuk')['rows'][0]; assert row['available']==1; assert row['slots'][8]['count']==1; assert row['slots'][8]['status']=='available'
    p.unlink(); row=dm.daily(2026,11,30,'Pel. Gilimanuk')['rows'][0]; assert row['slots'][8]['status']=='unavailable'

def test_overlay_asset(workspace):
    p=workspace/'overlay.png';dm.overlay(p,'Pel. Gilimanuk','2026-11-30',3,None,1280,720)
    with Image.open(p) as im: assert im.mode=='RGBA' and im.size==(1280,720)
    with pytest.raises(ValueError): dm._asset('bad',workspace/'bad.png')

def test_actual_ffmpeg_24_slot_master(workspace):
    import shutil
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'): pytest.skip('FFmpeg not installed')
    p=workspace/'source.mp4'; subprocess.run(['ffmpeg','-loglevel','error','-y','-f','lavfi','-i','color=c=blue:s=320x180:r=30','-t','5','-c:v','libx264','-pix_fmt','yuv420p',str(p)],check=True)
    node='Pel. Gilimanuk'; day='2026-11-30'; folder=dm._folder(node,day); folder.mkdir(parents=True)
    job={'id':'test','status':'queued','progress':0}; item={'id':1,'time':day+'T08:15:00+07:00','path':str(p),'exported':False,'processing':False,'failed':False}
    dm.render(node,day,job,{'seconds':5,'resolution':'720p','strict':False,'title':'UAIP','accent':'#38bdf8'},folder,None,None,{(node,day,8):{'a':item}})
    assert job['status']=='done',job; assert job['actual_clips']==1; assert abs(dm._duration(folder/'daily.mp4')-120)<.2
    manifest=json.loads((folder/'test'/'manifest.json').read_text()); assert len(manifest['slots'])==24 and manifest['slots'][8]['video_id']==1



def test_daily_monitoring_lookup_indexes_are_created(workspace):
    indexes={row["name"] for row in db.query("PRAGMA index_list('analysis_jobs')")}
    assert "ix_analysis_jobs_video_status_finished" in indexes
    indexes={row["name"] for row in db.query("PRAGMA index_list('export_jobs')")}
    assert "ix_export_jobs_final_kind_status_id" in indexes
    indexes={row["name"] for row in db.query("PRAGMA index_list('batch_items')")}
    assert "ix_batch_items_video_status" in indexes
