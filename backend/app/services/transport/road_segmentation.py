"""Optional local semantic ONNX road model with explicit contract and checkpoint hash.
No fabricated mask or automatic promotion of an unvalidated checkpoint.
"""
import hashlib,json,threading
import numpy as np
from ...core.config import paths
_LOCK=threading.Lock(); _CACHE=None

def segment_road(frame):
    import cv2
    global _CACHE
    root=paths.models/'road_segmentation'; manifest=root/'validated.json'
    if not manifest.is_file(): return None
    try:
        m=json.loads(manifest.read_text(encoding='utf8'))
        if m.get('domain_validation_passed') is not True or not m.get('license') or m.get('format')!='nchw_rgb_imagenet_logits': return None
        path=root/'road.onnx'; sig=(path.stat().st_size,path.stat().st_mtime_ns,manifest.stat().st_mtime_ns)
        with _LOCK:
            if _CACHE is None or _CACHE[0]!=sig:
                with path.open('rb') as f: digest=hashlib.file_digest(f,'sha256').hexdigest()
                if digest!=m.get('sha256'): return None
                net=cv2.dnn.readNetFromONNX(str(path)); _CACHE=(sig,net)
            net=_CACHE[1]; size=int(m.get('input_size',512))
            if not 128<=size<=1024: return None
            rgb=cv2.cvtColor(cv2.resize(frame,(size,size)),cv2.COLOR_BGR2RGB).astype(np.float32)/255
            inp=((rgb-np.array([.485,.456,.406],np.float32))/np.array([.229,.224,.225],np.float32)).transpose(2,0,1)[None]
            net.setInput(inp); logits=np.asarray(net.forward())
        if logits.ndim!=4 or logits.shape[0]!=1 or not np.isfinite(logits).all(): return None
        ids=[int(x) for x in m['road_class_ids']]; mask=np.isin(logits[0].argmax(axis=0),ids).astype(np.uint8)
        return cv2.resize(mask,(frame.shape[1],frame.shape[0]),interpolation=cv2.INTER_NEAREST).astype(bool)
    except Exception: return None
