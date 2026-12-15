"""Regression tests for provisioning starvation and misleading status."""
import threading
import time
from app.core.uaip import admission, provisioning, store


def test_aged_provisioning_at_boundary_then_production(monkeypatch):
    admission.reset_shutdown()
    monkeypatch.setattr(admission,'capacity',lambda:1)
    monkeypatch.setattr(admission,'_provision_grace_seconds',0)
    first=threading.Event(); release=threading.Event(); p_entered=threading.Event(); order=[]
    def provision():
        with admission.maintenance_slot(provisioning=True,wait_seconds=3) as allowed:
            assert allowed
            order.append('installer');first.set();release.wait(3)
    def producer():
        with admission.slot():
            order.append('production');p_entered.set()
    with admission.slot():
        p=threading.Thread(target=producer);p.start()
        t=threading.Thread(target=provision);t.start()
        deadline=time.monotonic()+2
        while admission.admission_status()['provisioning_waiters']!=1 and time.monotonic()<deadline:time.sleep(.01)
        assert admission.admission_status()['provisioning_waiters']==1
        assert not first.is_set() and not p_entered.is_set()
    assert first.wait(2) and not p_entered.is_set()
    release.set();t.join(3);p.join(3)
    assert order==['installer','production']
    assert admission.admission_status()['active_slots']==0


def test_unaged_provisioning_and_national_index_do_not_preempt(monkeypatch):
    admission.reset_shutdown();monkeypatch.setattr(admission,'capacity',lambda:1)
    with admission.slot():
        with admission.maintenance_slot(provisioning=True) as allowed:assert not allowed
        with admission.maintenance_slot(provisioning=True,fair=False) as allowed:assert not allowed
    with admission.maintenance_slot(provisioning=True) as allowed:assert allowed
    assert not admission.admission_status()['maintenance_active']


def test_policy_and_dependency_before_admission(monkeypatch,tmp_path):
    monkeypatch.setenv('DVP_UAIP_DB',str(tmp_path/'test.db'))
    monkeypatch.setattr(provisioning,'config',lambda:{'allow_noncommercial_datasets':False})
    monkeypatch.setattr(provisioning,'_resource_gate',lambda _: (_ for _ in ()).throw(AssertionError('must not query resource')))
    assert provisioning._execute_item({'item_id':'visdrone2019_det_dataset'})['state']=='skipped'
    assert provisioning._execute_item({'item_id':'training_tools'})['required_items']==['torch_mobile_s3d']
    rows={x['item_id']:x for x in provisioning.list_items()}
    assert 'visdrone2019_det_dataset' not in rows
    assert rows['training_tools']['phase']=='waiting_for_dependency'


def test_waiting_status_and_retry_not_ready(monkeypatch):
    monkeypatch.setattr(provisioning,'list_items',lambda:[{'state':'ready'},{'state':'deferred_resource'},{'state':'pending'},{'state':'blocked_license'}])
    p=provisioning.provisioning_status();assert p['ready']==1 and p['progress']==25 and p['waiting_total']==2 and p['pending']==1
    assert provisioning._resource_retry_delay({'phase':'waiting_for_production_slot'})==60
    assert provisioning._resource_retry_delay({'phase':'waiting_for_resource_headroom'})==300


def test_gate_low_ram_does_not_request_fair_slot(monkeypatch,tmp_path):
    monkeypatch.setenv('DVP_UAIP_DB',str(tmp_path/'test.db'))
    monkeypatch.setattr(provisioning,'_resource_gate',lambda _: (False,'RAM critical',{'summary':{}}))
    admission.reset_shutdown()
    result=provisioning._execute_item({'item_id':'onnx_runtime_cpu'})
    row=next(x for x in provisioning.list_items() if x['item_id']=='onnx_runtime_cpu')
    assert result['state']=='deferred_resource' and row['phase']=='waiting_for_resource_headroom' and row['attempt']==0
    assert admission.admission_status()['provisioning_waiters']==0


def test_overdue_slot_requeues_once_and_ready_not_reinstalled(monkeypatch,tmp_path):
    from app.core.uaip.orchestrator import GlobalOrchestrator
    original_config = provisioning.config
    monkeypatch.setattr(provisioning, 'config', lambda: {**original_config(), 'execution_mode': 'api_orchestrator'})
    monkeypatch.setenv('DVP_UAIP_DB',str(tmp_path/'test.db'))
    monkeypatch.setattr(provisioning,'_resource_gate',lambda _: (True,None,{}))
    admission.reset_shutdown()
    provisioning.sync_manifest()
    with store.connect() as con:
        con.execute("UPDATE uaip_provisioning_items SET state='ready' WHERE item_id='yolox_s_baseline'")
        con.execute("UPDATE uaip_provisioning_items SET state='deferred_resource',phase='waiting_for_production_slot',updated_at=? WHERE item_id='onnx_runtime_cpu'",(time.time()-100,))
    o=GlobalOrchestrator()
    try:
        ids={'onnx_runtime_cpu'}
        job=provisioning.ensure_provisioning_job(o,include_item_ids=ids)
        assert job and len(job['tasks'])==1
        assert provisioning.ensure_provisioning_job(o,include_item_ids=ids)['job_id']==job['job_id']
        assert len(o.get_job(job['job_id'])['tasks'])==1
        assert provisioning.retry_item(o,'yolox_s_baseline')['state']=='ready'
    finally:o.stop()
