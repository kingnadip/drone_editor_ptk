import numpy as np
from app.services.shared_ai.frame_broker import SharedFrameBroker

def test_frame_byte_budget_and_oversize(tmp_path):
    b=SharedFrameBroker(max_frames=24,max_memory_mb=1,db_path=tmp_path/'frames.db')
    for n in range(4):
        frame=np.full((480,480,3),n,dtype=np.uint8)
        assert np.array_equal(b.get_or_decode('v',n,lambda:frame),frame)
        assert b.stats()['memory_bytes']<=1024**2
    big=np.zeros((1024,1024,3),dtype=np.uint8)
    assert np.array_equal(b.get_or_decode('v',99,lambda:big),big)
    assert b.stats()['memory_bytes']<=1024**2


def test_automatic_duplicate_hooks_do_not_delete(tmp_path,monkeypatch):
    from app.api import routes_sources
    from app.services import duplicate_scan_queue
    from types import SimpleNamespace
    root=tmp_path/'youtube_downloads';root.mkdir(); video=root/'old.mp4';video.write_bytes(b'original')
    monkeypatch.setattr(routes_sources,'paths',SimpleNamespace(data=tmp_path))
    events=[]
    monkeypatch.setattr(routes_sources,'_append_youtube_decision',lambda *a,**k:events.append((a,k)))
    assert routes_sources._purge_superseded_download(video,'v1') is False
    assert events[0][0][1]=='retained_noncanonical'
    assert duplicate_scan_queue._auto_delete_old_managed_file(1,{'path':str(video)},2,1.,'sha256') is False
    assert video.read_bytes()==b'original'
