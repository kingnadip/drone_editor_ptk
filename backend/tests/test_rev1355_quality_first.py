import json
import math
import cv2
import numpy as np
import pytest
from app.services.shared_ai.policy import trimmer_detector_policy, resolve_sampling_policy
from app.services.video_service import iter_frames

@pytest.mark.parametrize('duration', [60,600,1800,3600])
@pytest.mark.parametrize('rate', [.7,1.0])
def test_reference_sampling_restored(duration,rate):
    old=resolve_sampling_policy(duration,requested_detector_fps=rate)
    for profile in ('reference','operational',None):
        new=trimmer_detector_policy(duration,old['detector_fps'],profile)
        assert new['profile']=='reference'
        assert new['detector_fps']==old['detector_fps']
        assert new['estimated_scan_inferences']==math.ceil(duration*rate)
        assert new['focused_candidates_max']==10 and new['focused_samples_per_candidate']==3
        assert new['quality_audit_unchanged']

def test_sqlite_existing_and_stale_client_migration(monkeypatch,tmp_path):
    from app.database import db
    from app.core.config import DEFAULT_SETTINGS
    db.close_thread_conn()
    monkeypatch.setattr(db.paths,'database_dir',tmp_path)
    monkeypatch.setattr(db.paths,'database',tmp_path/'test.db')
    monkeypatch.setattr(db.paths,'ensure',lambda:None)
    try:
        db.init_db()
        assert DEFAULT_SETTINGS['trimmer_profile']=='reference'
        db.execute('UPDATE settings SET value_json=? WHERE key=?',(json.dumps('operational'),'trimmer_profile'))
        db.set_settings({'detector_sample_fps':.7,'generate_preview_proxy':False})
        db.ensure_default_settings()
        assert db.get_settings()['trimmer_profile']=='reference'
        assert db.get_settings()['detector_sample_fps']==.7
        assert db.get_settings()['generate_preview_proxy'] is False
        assert db.set_settings({'trimmer_profile':'operational'})['trimmer_profile']=='reference'
        db.ensure_default_settings()
        assert db.get_settings()['trimmer_profile']=='reference'
    finally:db.close_thread_conn()

def test_decoder_rejects_incomplete_scan(monkeypatch):
    class Capture:
        pos=0
        def isOpened(self):return True
        def get(self,k):return {cv2.CAP_PROP_FPS:10,cv2.CAP_PROP_FRAME_COUNT:100,cv2.CAP_PROP_POS_FRAMES:self.pos}.get(k,0)
        def grab(self):self.pos+=1;return self.pos<15
        def read(self):self.pos+=1;return True,np.zeros((16,16,3),np.uint8)
        def release(self):pass
    monkeypatch.setattr(cv2,'VideoCapture',lambda *args:Capture())
    with pytest.raises(RuntimeError,match='Scan video tidak lengkap'):
        list(iter_frames('stub',1,16,preserve_resolution=True))
