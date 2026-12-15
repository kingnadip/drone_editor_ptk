from datetime import date, datetime
from test_rev13341_strategy import local, config, row, Fake
from app.services import strategy_postgres as s
import pytest


def test_reported_period_and_inclusive_bounds(local, monkeypatch):
    cfg=config(date_from='2025-02-03',date_to='2025-06-04')
    assert s._validate(cfg)['date_from']=='2025-02-03'
    a,b=s._window(s._validate(cfg))
    assert (b-a).days==122
    assert (a,b)==(datetime(2025,2,3),datetime(2025,6,5))
    f=Fake([]);monkeypatch.setattr(s,'_connect',lambda *args:f)
    assert s.test_connection(cfg)['ok']
    assert tuple(f.calls[-1][1])==(a,b)
    assert s.save(cfg)['saved']
    assert s.status()['max_historical_days']==366
    assert s.sync_once()['ok']
    assert tuple(f.calls[-1][1])==(a,b)

@pytest.mark.parametrize('start,end,reason',[
    ('2025-01-01','2026-01-02','historical_limit'),
    ('2025-06-04','2025-02-03','date_order'),
    ('2025-02-30','2025-06-04','invalid_dates'),
    ('2025-02-03','','invalid_dates'),
])
def test_invalid_ranges(start,end,reason):
    with pytest.raises(s.StrategyConfigError) as e:s._validate(config(date_from=start,date_to=end))
    assert e.value.code==reason

def test_366_days_and_rolling_bounds():
    assert s._validate(config(date_from='2028-01-01',date_to='2028-12-31'))
    assert s._validate(config(date_from='',date_to='',days=31))
    with pytest.raises(s.StrategyConfigError):s._validate(config(date_from='',date_to='',days=32))

def test_safe_api_errors(local,monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.routes_strategy import router
    app=FastAPI();app.include_router(router)
    client=TestClient(app,base_url='http://127.0.0.1',client=('127.0.0.1',1234))
    path='/api/v2/strategy'
    bad=config(date_from='2025-01-01',date_to='2026-02-01')
    response=client.post(path+'/configure',json=bad)
    assert response.status_code==400 and '366 hari' in response.json()['detail']
    result=client.post(path+'/test',json=bad).json()
    assert result['reason']=='historical_limit' and '366 hari' in result['message']
    def fail(*args):raise s.StrategyConfigError('dpapi_failed','DPAPI gagal; gunakan akun Windows yang sama')
    monkeypatch.setattr(s,'_crypt',fail)
    response=client.post(path+'/configure',json=config())
    assert response.status_code==400 and 'DPAPI gagal' in response.json()['detail']
    def raw(*args):raise RuntimeError('testing-secret')
    monkeypatch.setattr(s,'_crypt',raw)
    response=client.post(path+'/configure',json=config())
    assert response.status_code==500 and 'testing-secret' not in response.text
    s._LOCK.acquire()
    try:
        response=client.post(path+'/configure',json=config())
        assert response.status_code==409 and 'Sinkronisasi' in response.json()['detail']
    finally:s._LOCK.release()
