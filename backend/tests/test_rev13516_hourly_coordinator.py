import base64, json, time
from contextlib import closing
from pathlib import Path

import pytest
from PIL import Image, ImageChops
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa, padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import paths
from app.services import hourly_production as hp
from app.services import multipc as m, cluster_continuity as cc, coordinator_lease as cl
from app.services import strategy_postgres as strategy
from app.compiler.scene_raster import raster


def cluster_cfg(folder, self_id='primary'):
    return {'mode':'folder','self':self_id,'epoch':'epoch-test-001','folder':str(folder),
            'manifest':{'schema':1,'cluster_id':'cluster-test','secret':'a'*64,
                        'coordinator':'primary','unassigned_owner':'primary',
                        'members':{'primary':'PC Utama','shadow':'PC Bayangan'},
                        'ring':['primary','shadow'],'assignments':{},'priorities':{}}}


def test_hourly_production_policy_is_persistent_and_quality_gated(monkeypatch,tmp_path):
    monkeypatch.setattr(paths,'data',tmp_path/'data')
    monkeypatch.setattr(paths,'exports',tmp_path/'data'/'exports')
    monkeypatch.setattr(paths,'database_dir',tmp_path/'data'/'database')
    first=hp.policy()
    assert first['enabled'] is True and first['qa_only'] is True
    saved=hp.configure({'enabled':True,'qa_only':False,'seconds_per_hour':99,'lookback_hours':-10})
    assert saved['qa_only'] is True
    assert saved['seconds_per_hour']==60 and saved['lookback_hours']==1
    assert hp.policy()['enabled'] is True
    with closing(hp._connect()) as con:
        cols={r['name'] for r in con.execute('PRAGMA table_info(hourly_segments)')}
    assert {'signature','project_id','render_job_id','segment_path','sha256','attempt'}<=cols


def test_shape_text_is_rendered_inside_centered_box(tmp_path):
    base={'id':'shape1','track':'T1','start':0,'duration':3,'text':'CENTER','font':'Arial','size':120,
          'color':'#ffffff','bold':True,'align':'center','vpos':'middle','offset_x':0,'offset_y':0,
          'shape':{'kind':'rectangle','width':.5,'height':.25,'fill':'#102438','padding':.08,'radius':.04}}
    no_text={**base,'text':''}
    raster(no_text,1280,720,tmp_path/'shape.png')
    raster(base,1280,720,tmp_path/'shape_text.png')
    a=Image.open(tmp_path/'shape.png').convert('RGBA')
    b=Image.open(tmp_path/'shape_text.png').convert('RGBA')
    diff=ImageChops.difference(a,b).convert('RGB')
    box=diff.getbbox()
    assert box is not None
    cx=(box[0]+box[2])/2;cy=(box[1]+box[3])/2
    assert abs(cx-640)<8 and abs(cy-360)<8


def test_shadow_takes_over_with_new_coordinator_fence(monkeypatch,tmp_path):
    cfg=cluster_cfg(tmp_path,'shadow');now=time.time()
    root=cc.root(cfg);hb=root/'heartbeat'
    m._atomic(hb/'primary.json',cc.envelope({'epoch':cfg['epoch'],'pc':'primary','at':now-200,
        'process_started_at':now-1000,'online_since':now-1000},cfg))
    m._atomic(hb/'shadow.json',cc.envelope({'epoch':cfg['epoch'],'pc':'shadow','at':now,
        'process_started_at':now-1000,'online_since':now-1000},cfg))
    cl._write_lease(cfg,'primary',1,'initial_primary',now-300)
    monkeypatch.setattr(cl,'_keypair',lambda _cfg: object())
    monkeypatch.setattr(cl,'_consume_credential',lambda _cfg,_key:{'state':'installed'})
    state=cl.tick(cfg,now=now)
    lease=cl.current(cfg)
    assert state['state']=='authority'
    assert lease['owner']=='shadow' and lease['fence']==2
    assert cl.is_authority(cfg)


def test_registry_mutations_reject_old_coordinator_fence(monkeypatch,tmp_path):
    from app.services import job_registry
    cfg=cluster_cfg(tmp_path,'shadow');now=time.time();root=cc.root(cfg)
    hb=root/'heartbeat'
    m._atomic(hb/'primary.json',cc.envelope({'epoch':cfg['epoch'],'pc':'primary','at':now-200},cfg))
    m._atomic(hb/'shadow.json',cc.envelope({'epoch':cfg['epoch'],'pc':'shadow','at':now},cfg))
    cl._write_lease(cfg,'shadow',7,'takeover',now)
    request={'actor':'primary','job_id':'job_1','request_id':'req_1','op':'register','coordinator_fence':6}
    with pytest.raises(ValueError,match='Fencing token'):
        job_registry.process(cfg,request)


def test_shadow_credential_escrow_is_target_encrypted_not_plaintext(monkeypatch,tmp_path):
    cfg=cluster_cfg(tmp_path,'primary')
    private=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    public_pem=private.public_key().public_bytes(serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo).decode('ascii')
    key_body={'epoch':cfg['epoch'],'pc':'shadow','public_key':public_pem,'updated_at':time.time()}
    m._atomic(cl.root(cfg)/'keys'/'shadow.json',cc.envelope(key_body,cfg))
    hb=cc.root(cfg)/'heartbeat'/'shadow.json'
    m._atomic(hb,cc.envelope({'epoch':cfg['epoch'],'pc':'shadow','at':time.time()},cfg))
    connection={'host':'db.internal','port':5432,'database':'strategidb','username':'read_only',
                'sslmode':'require','allow_unencrypted':False,'interval':60,'days':7,
                'date_from':'','date_to':'','enabled':True,'rights_confirmed':True}
    secret='this-is-a-test-password-never-store-in-plaintext'
    monkeypatch.setattr(m,'configuration',lambda:cfg)
    monkeypatch.setattr(strategy,'_credentials',lambda:(connection,secret))
    monkeypatch.setattr(strategy,'test_connection',lambda _cfg:{'ok':True,'read_only':True})
    result=cl.provision_shadow('shadow')
    assert result['encrypted'] is True and result['plaintext_written_to_shared_folder'] is False
    envelope=m._read(cl._credential_path(cfg,'shadow'))
    body=envelope['body']
    assert 'password' not in body and secret not in json.dumps(envelope)
    key=private.decrypt(base64.b64decode(body['wrapped_key']),padding.OAEP(
        mgf=padding.MGF1(algorithm=hashes.SHA256()),algorithm=hashes.SHA256(),label=None))
    plaintext=AESGCM(key).decrypt(base64.b64decode(body['nonce']),base64.b64decode(body['ciphertext']),
        (cfg['epoch']+'|shadow').encode())
    assert json.loads(plaintext)['password']==secret


def test_hourly_master_merges_verified_segments_and_replaces_atomically(monkeypatch,tmp_path):
    import subprocess
    monkeypatch.setattr(paths,'data',tmp_path/'data')
    monkeypatch.setattr(paths,'exports',tmp_path/'data'/'exports')
    monkeypatch.setattr(paths,'database_dir',tmp_path/'data'/'database')
    monkeypatch.setattr(paths,'compiler_root',tmp_path/'data'/'compiler')
    monkeypatch.setattr(paths,'compiler_results',tmp_path/'data'/'compiler'/'results')
    compiler_dir=paths.exports/'compiler';compiler_dir.mkdir(parents=True)
    def make(path,color):
        subprocess.run(['/usr/bin/ffmpeg','-hide_banner','-loglevel','error','-y','-f','lavfi','-i',
            f'color=c={color}:s=160x90:r=10:d=1','-c:v','libx264','-pix_fmt','yuv420p','-an',str(path)],
            check=True,timeout=60)
    one=compiler_dir/'hour10.mp4';two=compiler_dir/'hour11.mp4'
    make(one,'red');make(two,'blue')
    node='Pelabuhan Uji';day='2026-12-02';key=hp._node_key(node)
    with closing(hp._connect()) as con:
        con.execute("INSERT INTO hourly_segments(node_key,node,event_date,hour,signature,status,updated) VALUES(?,?,?,?,?,'preparing',?)",
                    (key,node,day,10,'sig10',time.time()))
    d1=hp._duration(one);h1=hp._sha(one)
    manifest=hp._rebuild_master(node,day,10,one,h1,d1,'sig10')
    seg10=next(x for x in manifest['segments'] if x['hour']==10)
    with closing(hp._connect()) as con:
        con.execute("UPDATE hourly_segments SET segment_path=?,sha256=?,duration=?,status='published' WHERE node_key=? AND event_date=? AND hour=10",
                    (seg10['path'],seg10['sha256'],seg10['duration'],key,day))
        con.execute("INSERT INTO hourly_segments(node_key,node,event_date,hour,signature,status,updated) VALUES(?,?,?,?,?,'preparing',?)",
                    (key,node,day,11,'sig11',time.time()))
    d2=hp._duration(two);h2=hp._sha(two)
    second=hp._rebuild_master(node,day,11,two,h2,d2,'sig11')
    master=Path(second['master_path'])
    assert master.is_file() and len(second['segments'])==2
    assert abs(second['duration']-(d1+d2))<.30
    assert hp._sha(master)==second['master_sha256']
    # Previous master is atomically replaced; no extra MASTER timestamp copies accumulate.
    assert len(list(master.parent.glob('MASTER*.mp4')))==1


def test_primary_automatically_fails_back_after_stable_return_and_idle_registry(monkeypatch,tmp_path):
    cfg=cluster_cfg(tmp_path,'primary');now=time.time();root=cc.root(cfg);hb=root/'heartbeat'
    m._atomic(hb/'primary.json',cc.envelope({'epoch':cfg['epoch'],'pc':'primary','at':now,
        'process_started_at':now-1000,'online_since':now-400},cfg))
    m._atomic(hb/'shadow.json',cc.envelope({'epoch':cfg['epoch'],'pc':'shadow','at':now,
        'process_started_at':now-1000,'online_since':now-1000},cfg))
    cl._write_lease(cfg,'shadow',2,'takeover',now-20)
    m._atomic(cl._state_snapshot_path(cfg),cc.envelope({'epoch':cfg['epoch'],'authority':'shadow','fence':2,
        'jobs':[],'at':now-1},cfg))
    monkeypatch.setattr(cl,'_keypair',lambda _cfg:object())
    monkeypatch.setattr(cl,'_consume_credential',lambda _cfg,_key:{'state':'not_provisioned'})
    monkeypatch.setattr(cl,'_primary_db_ready',lambda:True)
    from app.services import job_registry
    monkeypatch.setattr(job_registry,'restore_snapshot',lambda _cfg:{'restored':0})
    state=cl.tick(cfg,now=now)
    lease=cl.current(cfg)
    assert state['state']=='authority' and state['last_action']=='failback_to_primary'
    assert lease['owner']=='primary' and lease['fence']==3


def test_primary_does_not_failback_while_shadow_has_active_job_lease(monkeypatch,tmp_path):
    cfg=cluster_cfg(tmp_path,'primary');now=time.time();root=cc.root(cfg);hb=root/'heartbeat'
    m._atomic(hb/'primary.json',cc.envelope({'epoch':cfg['epoch'],'pc':'primary','at':now,
        'process_started_at':now-1000,'online_since':now-400},cfg))
    m._atomic(hb/'shadow.json',cc.envelope({'epoch':cfg['epoch'],'pc':'shadow','at':now,
        'process_started_at':now-1000,'online_since':now-1000},cfg))
    cl._write_lease(cfg,'shadow',2,'takeover',now-20)
    m._atomic(cl._state_snapshot_path(cfg),cc.envelope({'epoch':cfg['epoch'],'authority':'shadow','fence':2,
        'jobs':[{'state':'running','expires':now+60}],'at':now-1},cfg))
    monkeypatch.setattr(cl,'_keypair',lambda _cfg:object())
    monkeypatch.setattr(cl,'_consume_credential',lambda _cfg,_key:{'state':'not_provisioned'})
    monkeypatch.setattr(cl,'_primary_db_ready',lambda:True)
    state=cl.tick(cfg,now=now)
    lease=cl.current(cfg)
    assert state['state']=='standby'
    assert lease['owner']=='shadow' and lease['fence']==2


def test_shadow_authority_can_revoke_delegated_credentials(monkeypatch,tmp_path):
    cfg=cluster_cfg(tmp_path,'shadow');now=time.time()
    cl._write_lease(cfg,'shadow',4,'takeover',now)
    monkeypatch.setattr(m,'configuration',lambda:cfg)
    monkeypatch.setattr(paths,'data',tmp_path/'data')
    credential=paths.data/'secrets'/'strategy.dpapi.json';credential.parent.mkdir(parents=True)
    credential.write_text(json.dumps({'delegated_from_coordinator':True,'delegated_at':now-20}),encoding='utf8')
    rev={'epoch':cfg['epoch'],'source':'shadow','target':'primary','issued_at':now,'reason':'operator_disconnected_strategi'}
    m._atomic(cl.root(cfg)/'credentials'/'revocations'/'primary.json',cc.envelope(rev,cfg))
    state=cl._apply_revocation({**cfg,'self':'primary'})
    assert state['state']=='revoked'
    assert not credential.exists()


def test_strategy_traffic_condition_overrides_legacy_local_or_filename_value(monkeypatch):
    from app.services import metadata_normalization as mn, editorial_metadata
    local=[{'location':'Pelabuhan Merak','event_date':'2025-03-28','event_time':'06:00','traffic':'Normal'}]
    strategy=[{'location':'Pelabuhan Merak','event_date':'2025-03-28','event_time':'06:00',
               'traffic':'Padat Merayap','source':'postgresql_strategi'}]
    monkeypatch.setattr(mn,'_traffic_rows_for_date',lambda _day:(local,strategy))
    assert mn.resolve_traffic_from_database('Pelabuhan Merak','2025-03-28','06:00')=='Padat Merayap'
    aliases={key:'Pelabuhan Merak' for key in [__import__('app.services.site_identity',fromlist=['key']).key('Pelabuhan Merak')]}
    row={'location_name':'Pelabuhan Merak','event_date':'2025-03-28','event_time':'06:00',
         'traffic_condition':'Normal','filename':'video-tanpa-format.mp4'}
    resolved=editorial_metadata.resolve(row,aliases)
    assert resolved[3]=='Padat Merayap'


def test_hourly_default_uses_institutional_overlay_with_traffic_row():
    from app.services import daily_monitoring as dm
    template=dm.load_template('dvp_hourly_monitoring')
    assert template['style']=='institutional'
    assert template['institutional']['show_empty_statistics'] is True
    assert template['institutional']['panel_scale']<1


def test_institutional_overlay_contains_traffic_and_separate_day_footer(tmp_path):
    from app.services.institutional_template import overlay
    out=tmp_path/'institutional.png'
    item={'time':'2025-03-28T06:00:00+07:00','traffic':'Normal Lancar','traffic_condition':'Normal Lancar'}
    overlay(out,'Pelabuhan Merak','2025-03-28',6,item,1920,1080,None,None,'#58a6c9',
            {'institutional':{'opacity':.78,'panel_scale':.82,'window_minutes':0,'show_empty_statistics':True},
             'official_statistics':{}})
    image=Image.open(out).convert('RGBA')
    assert image.size==(1920,1080)
    assert image.getpixel((120,80))[3]>0
    footer=image.crop((int(1920*.80),int(1080*.90),1920,1080)).getchannel('A')
    assert footer.getbbox() is not None


def test_strategy_video_preserves_all_row_attributes_for_hourly_overlay():
    import uuid
    from datetime import date,time as clock,datetime,timezone
    from app.services.strategy_postgres import normalize_video
    source={'jumlah_penumpang':1234,'jumlah_kendaraan':567,'kondisi_lalu_lintas':'Normal Lancar',
            'kondisi_cuaca':'Cerah','rekayasa_lalu_lintas':'Normal'}
    row={'id':str(uuid.uuid4()),'tanggal':date(2025,3,28),'jam':clock(6,0),
         'waktu':datetime(2025,3,28,6,0,tzinfo=timezone.utc),'nama_lokasi':'Pelabuhan Merak',
         'lokasi':'Pelabuhan Merak','video_title':'Pelabuhan Merak 28 Maret 2025 06.00 WIB',
         'link_live':'','video_channel_id':'','upt':'','video_status_live':None,
         'kondisi_lalu_lintas':'Normal Lancar','kondisi_cuaca':'Cerah','rekayasa_lalu_lintas':'Normal',
         'id_lokasi_livestreaming':1,'deleted_at':None,'source_record':source,
         'location_record':{'nama_lokasi':'Pelabuhan Merak'}}
    normalized=normalize_video(row)
    assert normalized['event']['passengers']==1234
    assert normalized['event']['vehicles']==567
    assert normalized['event']['traffic']=='Normal Lancar'
    assert normalized['source_record']==source


def test_daily_monitoring_extracts_official_counts_from_strategy_metadata():
    from app.services.daily_monitoring import _official_count
    metadata={'official_statistics':{'passengers':1,'vehicles':2},
              'report_metadata':{'official_statistics':{'passengers':1234,'vehicles':567}},
              'strategy_source_record':{'jumlah_penumpang':9999}}
    assert _official_count(metadata,('passengers','jumlah_penumpang'))==1234
    assert _official_count(metadata,('vehicles','jumlah_kendaraan'))==567


def test_hourly_selection_scores_all_exported_clips_and_prefers_busy_tie(monkeypatch):
    from app.services import daily_monitoring as dm
    monkeypatch.setattr(dm,'_duration',lambda _path:30.0)
    scores={'a':(.90,2.0),'b':(.90,4.0),'c':(.99,6.0)}
    monkeypatch.setattr(dm,'_quality_candidate',lambda path,_length,_seconds:scores[Path(path).stem])
    candidates=[{'path':'a.mp4','exported':True,'vehicles':100},
                {'path':'b.mp4','exported':True,'vehicles':900},
                {'path':'c.mp4','exported':False,'vehicles':1500}]
    selected,offset,score=dm.choose_clip(candidates,15,'quality')
    assert selected['path']=='b.mp4' and offset==4.0 and score is not None


def test_strategy_counts_fall_back_to_location_record_and_keep_zero():
    import uuid
    from datetime import date,time as clock,datetime,timezone
    from app.services.strategy_postgres import normalize_video
    row={'id':str(uuid.uuid4()),'tanggal':date(2025,3,28),'jam':clock(6,0),
         'waktu':datetime(2025,3,28,6,0,tzinfo=timezone.utc),'nama_lokasi':'Pelabuhan Merak',
         'lokasi':'Pelabuhan Merak','video_title':'Pelabuhan Merak 28 Maret 2025 06.00 WIB',
         'link_live':'','video_channel_id':'','upt':'','video_status_live':None,
         'kondisi_lalu_lintas':'Normal','kondisi_cuaca':'Cerah','rekayasa_lalu_lintas':'Normal',
         'id_lokasi_livestreaming':1,'deleted_at':None,'source_record':{},
         'location_record':{'nama_lokasi':'Pelabuhan Merak','jumlah_penumpang':0,'jumlah_kendaraan':12}}
    normalized=normalize_video(row)
    assert normalized['event']['passengers']==0
    assert normalized['event']['vehicles']==12


def test_strategy_local_import_diagnostic_distinguishes_sqlite_from_internal_exception():
    from app.services.strategy_postgres import _failure
    sqlite_error=_failure(__import__('sqlite3').OperationalError('database is locked'),'local_import')
    internal_error=_failure(ValueError('unexpected value'),'local_import')
    assert sqlite_error['reason']=='local_db_busy'
    assert internal_error['reason']=='local_import_failed'
    assert internal_error['diagnostic']['error_type']=='ValueError'
