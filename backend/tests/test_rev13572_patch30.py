import pytest
from app.core.uaip.resources import _classify_profile
from app.services import multipc, project_catalog


@pytest.mark.parametrize('available,cpu,expected', [(8,12,3),(6,69,3),(4.5,72,2),(3,79,1),(2.4,12,1),(8,82,0)])
def test_compact_admission(monkeypatch, available, cpu, expected):
    monkeypatch.setenv('DVP_PERFORMANCE_PROFILE','responsive')
    _,_,profile = _classify_profile({'physical':4,'logical':8,'percent':cpu},
        {'total_bytes':16*1024**3,'available_bytes':int(available*1024**3)}, {'available':False}, 'nt')
    assert profile['state']['trimmer_concurrency']==expected


def test_three_pc_critical_priority_then_other(monkeypatch):
    nodes=['Pel. Bakauheni','Pel. BBJ Bojonegara','Pel. BBJ Muarapilu','Pel. Ciwandan','Pel. Gilimanuk','Pel. Ketapang','GT Bawen','GT Cikatama','GT Kalikangkung','GT Prambanan','GT Purwomartani','Exit Tol Amplas']
    cfg={'nodes':nodes,'critical':nodes[:3],'priority':nodes[3:6],'aliases':{}}
    monkeypatch.setattr(multipc,'_monitoring_node_config',lambda:cfg)
    monkeypatch.setattr(project_catalog,'catalog',lambda:[])
    members={str(i)*32:'PC'+str(i) for i in range(1,4)}
    owner=next(iter(members))
    manifest={'schema':1,'cluster_id':'a'*32,'secret':'b'*64,'members':members,'coordinator':owner,'unassigned_owner':owner,'assignments':{}}
    result=multipc.auto_assign(manifest)
    assert result==multipc.auto_assign(manifest)
    for pc in members:
        assigned={n for n,p in result['assignments'].items() if p==pc}
        assert len(assigned)==4
        assert len(assigned & set(cfg['critical']))==1
        assert len(assigned & set(cfg['priority']))==1
        assert result['priorities'][pc][0] in cfg['critical']
