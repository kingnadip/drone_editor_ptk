import sqlite3
from pathlib import Path
from app.core.uaip import resources, provisioning
from app.services import maintenance_service as maintenance

def test_16gb_and_upgrade():
    gb=1024**3
    _,_,p=resources._classify_profile({'physical':4,'logical':8,'percent':79.3},{'total_bytes':16*gb,'available_bytes':4*gb},{'available':False},'nt')
    assert p['recommendations']['max_ai_jobs']==1
    assert p['recommendations']['cpu_inference_threads']==1
    assert p['recommendations']['max_frame_cache_mb']==64
    _,_,p=resources._classify_profile({'physical':12,'logical':24,'percent':20},{'total_bytes':64*gb,'available_bytes':30*gb},{'available':False},'nt')
    assert p['recommendations']['max_ai_jobs']==3
    assert p['recommendations']['max_trimmer_concurrency']==3
    assert p['recommendations']['cpu_inference_threads']==4

def test_online_backup_retains_wal(tmp_path):
    db=tmp_path/'source.db'; target=tmp_path/'backup'/'one.db'
    with sqlite3.connect(db) as con:
        con.execute('PRAGMA journal_mode=WAL');con.execute('CREATE TABLE test(x)');con.execute('INSERT INTO test VALUES (123)');con.commit()
        assert maintenance.backup_database(db,target)
        assert not maintenance.backup_database(db,target)
        with sqlite3.connect(target) as copy: assert copy.execute('SELECT x FROM test').fetchone()==(123,)
    assert db.exists()

def test_tls_no_blind_retry():
    assert provisioning._transient_failure_retry_delay({'result':{'retryable':True},'error':'URLError SSL CERTIFICATE_VERIFY_FAILED hostname mismatch'}, {}) is None

def test_readiness_only_ready(monkeypatch):
    monkeypatch.setattr(provisioning,'list_items',lambda:[{'state':'ready','progress':100},{'state':'deferred_resource','progress':0},{'state':'failed','progress':1},{'state':'blocked_license','progress':0}])
    assert provisioning.provisioning_status()['progress']==25
