import copy
from fastapi import HTTPException
import pytest
from app.compiler import router as r
from app.compiler import store as s

@pytest.fixture
def project(monkeypatch):
    state=s.blank_project('Compiler test')
    writes=[]
    monkeypatch.setattr(s,'get_project',lambda pid:copy.deepcopy(state))
    def save(p):
        writes.append(copy.deepcopy(p))
        return p
    monkeypatch.setattr(s,'save_project',save)
    return state,writes

def test_dry_run_has_no_write_and_generates_editable_layers(project):
    p,writes=project
    res=r.project_apply_layout(p['id'],r.LayoutApplyBody(layout_id='institutional_editable',start=3,duration=15,dry_run=True,values={'day_label':'H-6','location':'Pel. Gilimanuk','passengers':'0','vehicles':''}))
    clips=res['created_clips']
    assert not writes and not p['clips']
    assert len(clips)==7
    assert all(c['track']=='T1' and c['duration']==15 and c['start']==3 for c in clips)
    assert sum(bool(c.get('shape')) for c in clips)==2
    assert any(c['text']=='0 Penumpang' and not c.get('bg') for c in clips)
    assert not any('Kendaraan' in c['text'] for c in clips)
    assert all(not c.get('bg') for c in clips if c.get('text'))

def test_old_apply_layout_still_saves(project):
    p,writes=project
    res=r.project_apply_layout(p['id'],r.LayoutApplyBody(layout_id='transport_lower_third'))
    assert len(writes)==1 and len(res['created_clips'])==5
    assert sum(bool(c.get('shape')) for c in res['created_clips'])==2
    assert all(not c.get('bg') for c in res['created_clips'] if c.get('text'))

def test_locked_track_prevents_direct_write(project):
    p,writes=project
    next(t for t in p['tracks'] if t['id']=='T1')['locked']=True
    with pytest.raises(HTTPException) as e:
        r.project_apply_layout(p['id'],r.LayoutApplyBody(layout_id='institutional_editable'))
    assert e.value.status_code==400 and not writes

def test_invalid_layout(project):
    p,writes=project
    with pytest.raises(HTTPException):
        r.project_apply_layout(p['id'],r.LayoutApplyBody(layout_id='nonexistent',dry_run=True))
    assert not writes
