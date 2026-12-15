import json
import numpy as np
import pytest
from app.services.onnx_contract import decode,VISDRONE_CLASSES
from app.services import telegram_alerts as tg
from app.api import routes_core as rc
from app.schemas.models import ModelConfigCreate

@pytest.mark.parametrize('transpose',[False,True])
def test_raw_contract(transpose):
    a=np.zeros((20,14),np.float32); a[0,:4]=[320,320,100,60];a[0,4+9]=.8
    b,c,i=decode((a.T if transpose else a)[None],10,.25,'raw_xywh',640,1280,640,.5,(0,160))
    assert i.tolist()==[9] and b[0].tolist()==[540,260,740,380] and c[0]>.79

def test_end2end_contract():
    a=np.zeros((1,300,6),np.float32);a[0,0]=[100,200,300,400,.9,8]
    b,c,i=decode(a,10,.25,'end2end_xyxy',640,640,640)
    assert b.tolist()==[[100,200,300,400]] and i.tolist()==[8]
    with pytest.raises(ValueError):decode(a,10,.25,'raw_xywh',640,640,640)
    a[0,0,5]=80
    with pytest.raises(ValueError):decode(a,10,.25,'end2end_xyxy',640,640,640)

@pytest.mark.parametrize('shape',[(1,84,100),(1,15,100),(1,14,14),(1,3,2,2)])
def test_reject_wrong_shape(shape):
    with pytest.raises(ValueError):decode(np.zeros(shape),10,.25,'raw_xywh',640,640,640)

def test_invalid_scores_and_boxes():
    a=np.zeros((2,14));a[0,4]=1.5
    with pytest.raises(ValueError):decode(a,10,.25,'raw_xywh',640,640,640)
    a[0,4]=.8
    assert len(decode(a,10,.25,'raw_xywh',640,640,640)[0])==0

def test_invalid_model_does_not_disable_active(tmp_path,monkeypatch):
    p=tmp_path/'model.onnx';p.write_bytes(b'bad')
    monkeypatch.setattr(rc.db,'execute',lambda *a:pytest.fail('active config mutated'))
    with pytest.raises(rc.HTTPException) as e:rc.add_model(ModelConfigCreate(name='x',path=str(p),params={'class_names':list(VISDRONE_CLASSES)}))
    assert e.value.status_code==422

def test_telegram_diagnose_no_token(monkeypatch):
    monkeypatch.setattr(tg,'_credentials',lambda:('123:SECRET','-10001',False))
    calls=[]
    def probe(token,method,fields=None):
        calls.append((method,fields));return ({'username':'demo'} if method=='getMe' else {'type':'supergroup','title':'Monitoring'}),None
    monkeypatch.setattr(tg,'_probe_call',probe)
    result=tg.diagnose();assert result['ok'] and 'SECRET' not in json.dumps(result) and calls==[('getMe',None),('getChat',{'chat_id':'-10001'})]

def test_telegram_stage_failure(monkeypatch):
    monkeypatch.setattr(tg,'_credentials',lambda:('','','False'))
    monkeypatch.setattr(tg,'_probe_call',lambda *a: (None,'invalid_token'))
    assert tg.diagnose('123:SECRET','-42')=={'ok':False,'stage':'getMe','reason':'invalid_token'}
    assert tg.diagnose('123:SECRET','abc')['stage']=='configuration'

def test_telegram_http_error_sanitized(monkeypatch):
    from urllib.error import HTTPError
    def fail(*a,**kw):raise HTTPError('https://api.telegram.org/bot123:SECRET/getMe',401,'secret',{},None)
    monkeypatch.setattr(tg.urllib.request,'urlopen',fail)
    assert tg._probe_call('123:SECRET','getMe')==(None,'invalid_token')


def test_embedded_class_order():
    from app.services.onnx_contract import verify_class_metadata
    assert verify_class_metadata(str(dict(enumerate(VISDRONE_CLASSES))),VISDRONE_CLASSES)
    assert not verify_class_metadata(None,VISDRONE_CLASSES)
    with pytest.raises(ValueError):verify_class_metadata(json.dumps(list(reversed(VISDRONE_CLASSES))),VISDRONE_CLASSES)

def test_empty_draft_chat_not_replaced_with_saved(monkeypatch):
    monkeypatch.setattr(tg,'_credentials',lambda:('123:SECRET','-42',True))
    assert tg.diagnose('', '')['reason']=='invalid_chat_id'
