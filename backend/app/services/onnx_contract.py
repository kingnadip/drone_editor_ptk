"""Explicit single-output YOLO detection contracts. No guessed class layout."""
import numpy as np

VISDRONE_CLASSES = ('pedestrian','people','bicycle','car','van','truck','tricycle','awning-tricycle','bus','motor')


def decode(raw, count, threshold, layout, size, width, height, scale=None, pad=(0,0)):
    a=np.asarray(raw)
    if a.ndim==3 and a.shape[0]==1: a=a[0]
    if a.ndim!=2 or not np.isfinite(a).all(): raise ValueError('Output ONNX harus tensor deteksi 2D/3D batch 1 yang finite.')
    cols=6 if layout=='end2end_xyxy' else 4+count
    if layout=='raw_xywh':
        if a.shape[1]!=cols and a.shape[0]==cols: a=a.T
        if a.shape[1]!=cols or a.shape[0]==cols: raise ValueError(f'Output raw ambigu/tidak cocok: {a.shape}; perlu 4 + {count} kelas.')
        scores=a[:,4:]
        if np.any((scores<0)|(scores>1)): raise ValueError('Output raw harus berisi probabilitas kelas 0..1, bukan logits.')
        ids=scores.argmax(axis=1); conf=scores[np.arange(len(a)),ids]; cx,cy,w,h=a[:,:4].T
        boxes=np.column_stack((cx-w/2,cy-h/2,cx+w/2,cy+h/2))
    elif layout=='end2end_xyxy':
        if a.shape[1]!=6: raise ValueError(f'Output end-to-end harus [N,6]: {a.shape}')
        conf=a[:,4]; raw_ids=a[:,5]; valid=conf>=threshold
        if np.any((conf<0)|(conf>1)) or np.any((raw_ids[valid]<0)|(raw_ids[valid]>=count)|(raw_ids[valid]!=np.floor(raw_ids[valid]))): raise ValueError('Confidence atau ID kelas end-to-end tidak valid.')
        ids=raw_ids.astype(np.int32); boxes=a[:,:4].copy()
    else: raise ValueError('Decoder tidak didukung.')
    keep=conf>=threshold
    boxes=boxes[keep].astype(np.float32,copy=True); conf=conf[keep].astype(np.float32); ids=ids[keep].astype(np.int32)
    if scale is not None:
        boxes[:,[0,2]]=(boxes[:,[0,2]]-pad[0])/scale
        boxes[:,[1,3]]=(boxes[:,[1,3]]-pad[1])/scale
    else:
        boxes[:,[0,2]]*=width/size; boxes[:,[1,3]]*=height/size
    boxes[:,[0,2]]=np.clip(boxes[:,[0,2]],0,width); boxes[:,[1,3]]=np.clip(boxes[:,[1,3]],0,height)
    good=(boxes[:,2]>boxes[:,0])&(boxes[:,3]>boxes[:,1])
    return boxes[good],conf[good],ids[good]


def verify_class_metadata(raw, expected):
    """Validate order when export embeds a conventional names field. Missing is not proof."""
    import ast, json
    if not raw: return False
    if len(raw)>65536: raise ValueError('Metadata kelas terlalu besar.')
    try:
        try: names=json.loads(raw)
        except (ValueError,TypeError): names=ast.literal_eval(raw)
        if isinstance(names,dict):
            by_id={int(k):v for k,v in names.items()}
            if len(by_id)!=len(names) or set(by_id)!=set(range(len(by_id))): raise ValueError()
            names=[by_id[i] for i in range(len(by_id))]
        if not isinstance(names,(list,tuple)) or any(not isinstance(n,str) for n in names): raise ValueError()
    except (ValueError,TypeError,SyntaxError,KeyError,OverflowError,RecursionError):
        raise ValueError('Metadata names tidak dapat ditafsirkan; verifikasi export.') from None
    normalize=lambda x: str(x).strip().casefold().replace('_','-')
    if list(map(normalize,names))!=list(map(normalize,expected)):
        raise ValueError('Urutan nama kelas tidak cocok dengan metadata ONNX.')
    return True
