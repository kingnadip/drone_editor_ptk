import json
from datetime import date, datetime
from pathlib import Path


def test_strategy_payload_keeps_full_source_record(monkeypatch):
    from app.services import strategy_postgres as s
    from test_rev13341_strategy import row
    source={
        'id':'source-1','tanggal':'2025-03-28','jam':'06:00','waktu':'2025-03-28T06:00:00',
        'upt':'UPT Merak','lokasi':'Pelabuhan Merak','video_id':'abcdefghijk',
        'video_title':'Pelabuhan Merak 28 Maret 2025 06.00 WIB','video_channel_id':'channel-1',
        'video_status_live':'ended','kondisi_cuaca':'Cerah','kondisi_lalu_lintas':'Normal Lancar',
        'rekayasa_lalu_lintas':'Tidak ada','id_lokasi_livestreaming':7,'deleted_at':None,
        'link_live':'https://example.invalid/watch','custom_column':'source metadata retained'
    }
    r={
      'id':'11111111-1111-4111-8111-111111111111','tanggal':date(2025,3,28),
      'jam':datetime(2025,3,28,6,0).time(),'waktu':datetime(2025,3,28,6,0),
      'upt':'UPT Merak','link_live':'https://example.invalid/watch','lokasi':'Pelabuhan Merak',
      'video_id':'abcdefghijk','video_title':'Pelabuhan Merak 28 Maret 2025 06.00 WIB',
      'video_channel_id':'channel-1','video_status_live':'ended','kondisi_cuaca':'Cerah',
      'kondisi_lalu_lintas':'Normal Lancar','rekayasa_lalu_lintas':'Tidak ada',
      'id_lokasi_livestreaming':7,'deleted_at':None,'nama_lokasi':'Pelabuhan Merak',
      'source_record':source,'location_record':{'id':7,'nama_lokasi':'Pelabuhan Merak','custom_location_field':'kept'}
    }
    result=s.normalize_video(r)
    assert result['reported_traffic']=='Normal Lancar'
    assert result['link_live']==source['link_live']
    assert result['source_record']['custom_column']=='source metadata retained'
    assert result['location_record']['custom_location_field']=='kept'
    assert result['source_record']['kondisi_lalu_lintas']=='Normal Lancar'


def test_telegram_outbox_is_durable_and_retryable(tmp_path,monkeypatch):
    from app.core.uaip import store
    from app.services import reporting_service as rs
    db=tmp_path/'uaip.sqlite3'
    monkeypatch.setattr(store,'db_path',lambda:db)
    queued=rs.enqueue_event('download_failed','Unduhan gagal','Video A gagal','test-dedup-1')
    assert queued['queued']
    # Same event key must not create duplicates.
    rs.enqueue_event('download_failed','Unduhan gagal','Video A gagal','test-dedup-1')
    assert rs.outbox_status().get('pending')==1
    from app.services import telegram_alerts as tg
    monkeypatch.setattr(tg,'status',lambda:{'configured':True,'enabled':True})
    sent=[]
    monkeypatch.setattr(tg,'send',lambda text: sent.append(text) or True)
    result=rs.flush_events()
    assert result['sent']==1 and len(sent)==1
    assert rs.outbox_status().get('sent')==1


def test_telegram_outbox_retry_backoff(tmp_path,monkeypatch):
    from app.core.uaip import store
    from app.services import reporting_service as rs
    from app.services import telegram_alerts as tg
    monkeypatch.setattr(store,'db_path',lambda:tmp_path/'retry.sqlite3')
    rs.enqueue_event('pipeline_failed','Pipeline gagal','Trimmer gagal','retry-1')
    monkeypatch.setattr(tg,'status',lambda:{'configured':True,'enabled':True})
    monkeypatch.setattr(tg,'send',lambda text:False)
    rs.flush_events()
    assert rs.outbox_status().get('retry')==1
    with store.connect() as con:
        row=con.execute('SELECT attempt,next_attempt FROM dvp_telegram_outbox').fetchone()
    assert row['attempt']==1 and row['next_attempt']>0


def test_reporting_bundle_kinds_and_safe_copy(tmp_path,monkeypatch):
    from app.services import reporting_service as rs
    from app.core.config import paths
    monkeypatch.setattr(paths,'data',tmp_path/'data')
    monkeypatch.setattr(paths,'exports',tmp_path/'data'/'exports')
    (paths.data/'youtube_downloads').mkdir(parents=True)
    (paths.data/'youtube_downloads'/'sample.mp4').write_bytes(b'video-bytes')
    result=rs.build_bundle('downloads')
    assert Path(result['path']).is_file() and result['files']==1
    import zipfile
    with zipfile.ZipFile(result['path']) as z:
        assert 'youtube_downloads/sample.mp4' in z.namelist()
        manifest=json.loads(z.read('manifest.json'))
        assert manifest['kind']=='downloads'


def test_preferences_persist_and_reject_secrets(tmp_path,monkeypatch):
    from app.core.uaip import store
    from app.services import persistent_preferences as prefs
    monkeypatch.setattr(store,'db_path',lambda:tmp_path/'preferences.sqlite3')
    saved=prefs.save('downloader',{'outputDir':'D:/DVP/downloads','options':{'quality':0,'parallel':2}})
    loaded=prefs.get('downloader')
    assert saved['saved'] and loaded['exists'] and loaded['revision']==1
    assert loaded['payload']['options']['quality']==0
    with __import__('pytest').raises(ValueError):
        prefs.save('telegram',{'token':'123:secret'})
    with __import__('pytest').raises(ValueError):
        prefs.save('downloader',{'password':'must-not-be-stored'})


def test_large_telegram_bundle_is_split_below_document_cap(tmp_path,monkeypatch):
    from app.services import reporting_service as rs
    from app.services import telegram_alerts as tg
    source=tmp_path/'large.zip'
    with source.open('wb') as f:f.truncate(48*1024*1024+123)
    sent=[]
    monkeypatch.setattr(tg,'send_document',lambda path,caption='':sent.append((Path(path).stat().st_size,caption)) or True)
    ok,reason=rs._send_bundle_telegram(str(source),'DVP test')
    assert ok and reason is None and len(sent)==2
    assert all(size<=rs.MAX_TELEGRAM_BYTES for size,_ in sent)
    assert 'Bagian 1/2' in sent[0][1] and 'Bagian 2/2' in sent[1][1]


def test_unique_node_throughput_uses_rolling_hour_window(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.services import monitoring_dashboard as md
    now=datetime(2026,12,1,12,0,tzinfo=ZoneInfo('Asia/Jakarta'))
    cfg={'timezone':'Asia/Jakarta','nodes':[f'Lokasi {i}' for i in range(24)],'priority':[],'critical':[],'aliases':{}}
    monkeypatch.setattr(md,'config',lambda:cfg)
    monkeypatch.setattr(md.db,'query',lambda *a,**k:[])
    monkeypatch.setattr('app.services.multipc.allows',lambda *a:True)
    result=md.throughput(now)
    assert result['window_minutes']==60
    assert result['target_nodes']==24 and result['minimum_target_nodes']==20
    assert '60 minutes (1 hour)' in result['basis']


def test_reporting_hourly_and_editing_zip_roots_are_disjoint(tmp_path, monkeypatch):
    from app.core.config import paths
    from app.services import reporting_service as rs
    data=tmp_path/'data'
    exports=data/'exports'
    compiler_results=data/'compiler'/'results'
    projects=data/'projects'
    monkeypatch.setattr(paths,'data',data)
    monkeypatch.setattr(paths,'exports',exports)
    monkeypatch.setattr(paths,'compiler_results',compiler_results)
    monkeypatch.setattr(paths,'projects',projects)
    # Current and legacy hourly outputs remain in the hourly bundle.
    hourly_new=exports/'hourly'/'new-master.mp4'
    hourly_old=compiler_results/'hourly'/'old-master.mp4'
    editing=compiler_results/'edit'/'manual.mp4'
    compiler_export=exports/'compiler'/'final.mp4'
    project=projects/'project.json'
    for path in (hourly_new,hourly_old,editing,compiler_export,project):
        path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'content')
    hourly_paths={str(p) for _,p,_,_ in rs._safe_files('hourly')}
    editing_paths={str(p) for _,p,_,_ in rs._safe_files('editing')}
    assert str(hourly_new.resolve()) in hourly_paths
    assert str(hourly_old.resolve()) in hourly_paths
    assert str(editing.resolve()) not in hourly_paths
    assert str(editing.resolve()) in editing_paths
    assert str(compiler_export.resolve()) in editing_paths
    assert str(project.resolve()) in editing_paths
    assert str(hourly_new.resolve()) not in editing_paths
    assert str(hourly_old.resolve()) not in editing_paths
