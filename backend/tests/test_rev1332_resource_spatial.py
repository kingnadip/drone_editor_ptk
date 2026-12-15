import threading
from app.core.uaip import admission,provisioning,resources


def test_reported_pressure_zero_admission_without_sampling_change():
    cpu={'physical':4,'logical':8,'percent':92.5,'identity':{'vendor':'GenuineIntel','family':6,'model':158}}
    _,_,p=resources._classify_profile(cpu,{'total_bytes':int(15.8*1024**3),'available_bytes':int(.6*1024**3)}, {'available':False},'nt')
    r=p['recommendations']; assert r['max_ai_jobs']==0 and r['max_background_installers']==0
    assert (r['detector_sampling_fps'],r['frame_sampling_fps'],r['feature_width'],r['max_tiles_per_frame'])==(1.0,2.0,512,24)


def test_maintenance_and_production_exclusion(monkeypatch):
    admission.reset_shutdown();monkeypatch.setattr(admission,'capacity',lambda:2)
    with admission.slot():
        with admission.maintenance_slot() as available: assert not available
    entered=threading.Event();start=threading.Event()
    def producer():
        start.set()
        with admission.slot():entered.set()
    with admission.maintenance_slot() as available:
        assert available
        t=threading.Thread(target=producer);t.start();assert start.wait(1);assert not entered.wait(.1)
    assert entered.wait(2);t.join(2)



def test_geospatial_and_aerial_takeout_items_are_absent_from_provisioning():
    retired_tokens = ("gis", "osm", "aerial", "visdrone", "dinov2", "depth_anything", "places365", "rfdetr", "pidnet", "ddrnet")
    item_ids = {str(item.get("item_id", "")).casefold() for item in provisioning.manifest().get("items", [])}
    assert not {item for item in item_ids if any(token in item for token in retired_tokens)}
