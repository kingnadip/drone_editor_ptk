"""Strategy regressions. Remote connections and DPAPI are fixtures, not live tests."""
import json
from datetime import date, datetime
from unittest.mock import patch
import pytest
from test_rev13341_strategy import local, config, row, Fake, Result
from app.services import strategy_postgres as s
from app.database import db


def test_backend_accepts_indonesian_dates():
    cfg=s._validate(config(date_from='03/02/2025',date_to='04/06/2025'))
    assert (cfg['date_from'],cfg['date_to'])==('2025-02-03','2025-06-04')
    assert (s._window(cfg)[1]-s._window(cfg)[0]).days==122


def test_corrupt_config_recovery_requires_explicit_password(local):
    s.save(config());p=s._file();p.write_text('{invalid')
    assert s.status()['configuration_issue']['reason']=='config_corrupt'
    with pytest.raises(s.StrategyConfigError) as e:s.save(config(password=''))
    assert e.value.code=='config_corrupt'
    assert p.read_text()=='{invalid'
    assert s.save(config())['saved']
    assert s._credentials()[1]=='testing-secret'
    assert s.status()['configuration_issue'] is None


def test_corrupt_ciphertext_recovery(local):
    s.save(config());p=s._file();data=json.loads(p.read_text());data['encrypted_password']='!not-base64!';p.write_text(json.dumps(data))
    with pytest.raises(s.StrategyConfigError) as e:s.save(config(password=''))
    assert e.value.code=='credential_corrupt'
    assert s.save(config())['saved']


def test_local_db_error_keeps_previous_configuration(local,monkeypatch):
    s.save(config());before=s._file().read_bytes()
    def fail(*a):raise RuntimeError('internal secret testing-secret')
    monkeypatch.setattr(s,'_schema',fail)
    with pytest.raises(s.StrategyConfigError) as e:s.save(config(date_from='2026-04-02'))
    assert e.value.code=='local_import_failed'
    assert s._file().read_bytes()==before
    assert 'testing-secret' not in str(e.value)


@pytest.mark.parametrize('text,code',[
    ('password authentication failed for user secret','authentication_failed'),
    ('no pg_hba.conf entry for host secret','access_denied'),
    ('connection refused secret','connection_refused'),
    ('timeout expired secret','connection_timeout'),
    ('server does not support SSL secret','tls_failed'),
    ('root certificate file missing secret','tls_certificate_failed'),
    ('database secret does not exist','database_not_found'),
    ('network is unreachable secret','network_unreachable'),
])
def test_connection_startup_diagnostics(local,monkeypatch,text,code):
    def fail(*a):raise RuntimeError(text)
    monkeypatch.setattr(s,'_connect',fail)
    result=s.test_connection(config())
    assert not result['ok'] and result['stage']=='connection' and result['reason']==code
    assert result['message'] and 'secret' not in json.dumps(result)


def test_select_stage_and_sqlstate(local,monkeypatch):
    class Failure(RuntimeError):sqlstate='42501'
    class NoMaster(Fake):
        def execute(self,q,args=()):
            if q==s.MASTER_SQL:raise Failure('testing-secret')
            return super().execute(q,args)
    monkeypatch.setattr(s,'_connect',lambda *a:NoMaster([]))
    result=s.test_connection(config())
    assert result['checks']==['configuration','connection','read_only']
    assert result['stage']=='master_select' and result['reason']=='select_permission_denied'
    assert 'testing-secret' not in json.dumps(result)


def test_sync_fails_closed_if_read_only_not_verified(local,monkeypatch):
    class Unsafe(Fake):
        def execute(self,q,args=()):
            assert q=='SHOW transaction_read_only'
            return Result([{'transaction_read_only':'off'}])
    s.save(config());monkeypatch.setattr(s,'_connect',lambda *a:Unsafe([]))
    result=s.sync_once()
    assert not result['ok'] and result['reason']=='read_only_failed' and result['stage']=='read_only'
    assert db.scalar('SELECT count(*) FROM uaip_strategy_inbox')==0


def test_date_type_and_invalid_record_does_not_rollback_page(local,monkeypatch):
    s.save(config());f=Fake([row(tanggal=date(2026,4,7)),row(id=None)]);monkeypatch.setattr(s,'_connect',lambda *a:f)
    result=s.sync_once()
    assert result['ok'] and result['invalid_metadata']==1 and result['states']=={'invalid_metadata':1,'metadata_only':1}
    assert db.scalar('SELECT count(*) FROM uaip_strategy_inbox')==1
    assert s.status()['runtime']['invalid_metadata']==1


def test_driver_requires_importable_connect():
    with patch('importlib.import_module',side_effect=ImportError('broken libpq')):
        assert not s.driver_status()['available']


def test_config_save_clears_stale_runtime(local):
    s._STATE.update(ok=False,reason='authentication_failed',message='previous failure')
    s.save(config())
    assert s.status()['runtime']=={}


def test_saved_config_status_is_not_connection_success(local):
    result=s.save(config());status=s.status()
    assert result['saved'] and 'Uji koneksi' in result['message']
    assert status['password_saved'] and not status['config']['enabled'] and not status['runtime']
