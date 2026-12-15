"""Cleanup only explicitly owned, incomplete backup scratch files, never completed backups.
No recursive scans, no age-only matching, no symlinks/reparse points or hardlinks.
"""
import json,os,re,stat,time,uuid
from pathlib import Path
from ..core.config import paths
from ..core.storage_layout import resolve_storage_layout


def _safe(p):
    try:
        st=p.lstat()
        return not stat.S_ISLNK(st.st_mode) and not getattr(st,'st_file_attributes',0)&getattr(stat,'FILE_ATTRIBUTE_REPARSE_POINT',1024) and (stat.S_ISDIR(st.st_mode) or (stat.S_ISREG(st.st_mode) and st.st_nlink==1))
    except OSError:return False


def root():
    # Scratch is created on the configured backup volume; os.replace from a
    # different drive is not atomic and can fail with cross-device errors.
    # Honour the canonical layout in production, but respect the live Paths
    # object when an embedding/test harness has explicitly redirected paths.data.
    layout=resolve_storage_layout()
    explicit_layout=any(os.environ.get(k) for k in (
        "DVP_BACKUP_DIR", "DVP_HOME", "DVP_STORAGE_ROOT", "ADT_DATA_DIR", "DVP_DATA_DIR"))
    base=layout.backups if explicit_layout or Path(paths.data).resolve()==layout.data.resolve() else Path(paths.data)/"maintenance"
    r=base/'owned-backup-scratch'
    base.mkdir(parents=True,exist_ok=True)
    if not _safe(base):raise RuntimeError('Folder backup tidak aman.')
    r.mkdir(exist_ok=True)
    if not _safe(r):raise RuntimeError('Folder scratch tidak aman.')
    return r


def allocate():
    r=root();ident=uuid.uuid4().hex;file=r/(ident+'.partial');marker=r/(ident+'.json')
    with marker.open('x',encoding='utf8') as f:json.dump({'owner':'DVP-backup-scratch-v1','id':ident,'pid':os.getpid(),'created':time.time()},f)
    try:
        with file.open('xb'):pass
    except Exception:
        marker.unlink(missing_ok=True);raise
    return file,marker


def clean(days=3,apply=False,limit=20):
    import psutil
    r=root();now=time.time();result={'eligible':0,'files_removed':0,'bytes_freed':0,'dry_run':not apply,'policy':'registered_incomplete_backup_only'}
    for marker in sorted(r.glob('*.json')):
        if result['eligible']>=limit:break
        ident=marker.stem;f=r/(ident+'.partial')
        if not re.fullmatch(r'[a-f0-9]{32}',ident) or not _safe(marker) or marker.stat().st_size>2048:continue
        try:
            d=json.loads(marker.read_text(encoding='utf8'))
            if d.get('owner')!='DVP-backup-scratch-v1' or d.get('id')!=ident or type(d.get('pid')) is not int or d['pid']<=0 or psutil.pid_exists(d['pid']):continue
            if now-float(d['created'])<days*86400 or now-marker.stat().st_mtime<days*86400:continue
            if not _safe(f) or not f.is_file() or now-f.stat().st_mtime<days*86400:continue
            size=f.stat().st_size;result['eligible']+=1
            if apply:
                f.unlink();marker.unlink();result['files_removed']+=1;result['bytes_freed']+=size
        except (OSError,ValueError,KeyError,TypeError):continue
    return result
