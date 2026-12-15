import numpy as np
from datetime import datetime
from zoneinfo import ZoneInfo
from app.services import monitoring_dashboard as m, telegram_alerts
from app.services.transport.priority_tracking import align_sample_positions

def test_master_and_priority():
    cfg=m.config(); names,aliases=m.lookup(cfg)
    assert len(cfg['nodes'])==92 and len(names)==92
    assert len(cfg.get('archived_nodes', []))==9
    assert not cfg.get('legacy_retained_nodes', [])
    assert len(cfg['priority'])==0 and len(cfg['critical'])==0
    assert aliases[m.key('Pelabuhan Bakauheni')]=='Pel. Bakauheni'
    assert 'GT Cilegon Timur' not in names
    assert len(m.csv_report({'rows':[{'name':'test','hours':[0]*24}]}).splitlines()[0].split(','))==26

def test_monitor_capture_time_and_duplicate(monkeypatch,tmp_path):
    row=dict(id=1,path='v.mp4',location_name='Pelabuhan Bakauheni',event_date='2026-11-29',event_time='08:30',source_meta={'timezone':'WITA'},exported=1,failed=0,export_failed=0)
    monkeypatch.setattr(m.db,'query',lambda *a:[row,{**row,'id':2}]);from app.downloader import config
    from types import SimpleNamespace
    monkeypatch.setattr(config,'load_settings',lambda:SimpleNamespace(history_dir=tmp_path))
    r=m.dashboard('2026-11-29',datetime(2026,11,29,12,tzinfo=ZoneInfo('Asia/Jakarta')))
    merak=next(x for x in r['rows'] if x['name']=='Pel. Bakauheni')
    assert merak['total']==1 and merak['hours'][7]==1 and merak['exported']==1

def test_alignment_preserves_sample_count_and_endpoints():
    a=[0,43,86,129]; b=align_sample_positions(a,[0,45,90,129],30,130)
    assert b==[0,45,90,129]

def test_telegram_secret_not_exposed(monkeypatch):
    monkeypatch.setenv('DVP_TELEGRAM_TOKEN','123:SECRET');monkeypatch.setenv('DVP_TELEGRAM_CHAT_ID','-1');monkeypatch.setenv('DVP_TELEGRAM_ENABLED','1')
    assert telegram_alerts.status()['configured'];assert 'SECRET' not in str(telegram_alerts.status())

def test_trimmer_tracker_static():
    from app.services.transport.priority_tracking import SampledTracker
    from types import SimpleNamespace
    rng=np.random.default_rng(4); frame=rng.integers(0,255,(180,320,3),dtype=np.uint8)
    det=SimpleNamespace(class_names={2:'car'},name='fixture')
    tr=SampledTracker(); ids=[]
    for t in (0.,1.5,3.):
        rows=[{'label':'car','class_id':2,'confidence':.95,'box':[.1,.1,.2,.2]}]
        tr.update(frame,t,rows,det);ids.append(rows[0].get('track_id'))
    assert ids[0] is not None and len(set(ids))==1 and tr.summary()['stable_tracks']==1
