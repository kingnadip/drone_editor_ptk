"""Project-scoped Compiler snapshot transport over the signed folder exchange.
The separate remote_execution service consumes verified snapshots under a fenced
SQLite lease. This module itself never copies SQLite or deletes a live origin project.
Payload is immutable; staging media is retired only after a verified destination receipt.
"""
from __future__ import annotations
import re,os,time,uuid,shutil,threading,hashlib
from copy import deepcopy
from pathlib import Path
from . import multipc as m, cluster_continuity as cc
from .daily_monitoring import _digest_file,_owned_regular
from ..compiler import store,media

_ID=re.compile(r'[0-9a-f]{32}\Z');_SHA=re.compile(r'[0-9a-f]{64}\Z');_LOCK=threading.Lock()

def _cfg():
    cfg=m.configuration()
    if cfg['mode']!='folder':raise ValueError('Transfer proyek memerlukan mode folder bersama.')
    return cfg

def _root(cfg):return cc.root(cfg)/'transfers'
def _objects(cfg):
    path=cc.root(cfg)/'objects'/'sha256';path.mkdir(parents=True,exist_ok=True);return path

def _path(cfg,ident):
    if not _ID.fullmatch(str(ident)):raise ValueError('ID transfer tidak valid.')
    return _root(cfg)/ident

def _safe_copy(src,dst,sha=None):
    src=Path(src);dst=Path(dst);before=src.stat()
    if os.path.lexists(dst):raise ValueError('File tujuan sudah ada; transfer tidak menimpa file.')
    if shutil.disk_usage(dst.parent).free<before.st_size+512*1024*1024:raise ValueError('Ruang disk transfer tidak cukup.')
    # Known checksum allows stable partial files for interrupted restore; new staging
    # uses unique scratch, never overwrites or deletes unrelated files.
    tmp=dst.with_name('.'+dst.name+'.'+(sha if sha else uuid.uuid4().hex)+'.partial')
    if sha and _digest_file(src)!=sha:raise ValueError('Checksum sumber tidak cocok; partial tidak diubah.')
    source_hash=hashlib.sha256();offset=0
    try:
        if tmp.exists():
            if not sha or not _owned_regular(tmp,dst.parent) or tmp.stat().st_size>before.st_size:raise ValueError('Partial tidak aman.')
            with src.open('rb') as f,tmp.open('rb') as old:
                for chunk in iter(lambda:old.read(1024*1024),b''):
                    if f.read(len(chunk))!=chunk:raise ValueError('Prefix partial tidak sesuai. Periksa paket.')
                    source_hash.update(chunk);offset+=len(chunk)
        limit=max(1,min(1024,float(os.environ.get('DVP_TRANSFER_MIBPS','32'))))*1024*1024
        start=time.monotonic();written=0
        with src.open('rb') as f,tmp.open('ab' if offset or tmp.exists() else 'xb') as out:
            f.seek(offset)
            for chunk in iter(lambda:f.read(1024*1024),b''):
                source_hash.update(chunk);out.write(chunk);written+=len(chunk)
                delay=written/limit-(time.monotonic()-start)
                if delay>0:time.sleep(delay)
            out.flush();os.fsync(out.fileno())
        digest=_digest_file(tmp);after=src.stat()
        if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns) or digest!=source_hash.hexdigest() or (sha and digest!=sha):raise ValueError('Media berubah selama transfer atau checksum tidak cocok.')
        if os.path.lexists(dst):raise ValueError('File tujuan sudah ada; transfer tidak menimpa file.')
        os.replace(tmp,dst)
        return digest,before.st_size
    finally:
        if not sha:tmp.unlink(missing_ok=True)


def _owned_transfer_file(path, transfer_root, cfg, sha=None):
    """Accept an ordinary transfer copy or a hardlink to its verified CAS inode."""
    path=Path(path);transfer_root=Path(transfer_root)
    if _owned_regular(path,transfer_root):
        return not sha or _digest_file(path)==sha
    try:
        if path.resolve()!=transfer_root.resolve()/path.relative_to(transfer_root):return False
        for q in (path,*path.parents):
            st=q.lstat()
            if os.path.islink(q) or getattr(st,'st_file_attributes',0)&0x400:return False
            if q==transfer_root:break
        st=path.lstat()
        if not os.path.isfile(path) or st.st_nlink<2:return False
        objects=_objects(cfg);obj=objects/path.name
        if obj.resolve()!=objects.resolve()/obj.name:return False
        ost=obj.lstat()
        if os.path.islink(obj) or getattr(ost,'st_file_attributes',0)&0x400:return False
        if not os.path.isfile(obj) or (st.st_dev,st.st_ino)!=(ost.st_dev,ost.st_ino):return False
        return not sha or _digest_file(path)==sha==_digest_file(obj)
    except (OSError,ValueError,RuntimeError):return False


def _manifest(cfg,ident):
    p=_path(cfg,ident);manifest_path=p/'manifest.json'
    try:
        if p.is_symlink() or getattr(p.lstat(),'st_file_attributes',0)&0x400 or manifest_path.is_symlink() or getattr(manifest_path.lstat(),'st_file_attributes',0)&0x400:
            raise ValueError('Folder/manifest transfer tidak boleh berupa symlink atau reparse point.')
    except OSError as exc:
        raise ValueError('Folder/manifest transfer tidak tersedia.') from exc
    b=cc.verified(manifest_path,cfg)
    if not b or b.get('id')!=ident or b.get('sender') not in cfg['manifest']['members'] or b.get('target') not in cfg['manifest']['members'] or b['sender']==b['target']:
        raise ValueError('Manifest transfer belum lengkap atau signature tidak cocok.')
    files=b.get('files');project=b.get('project')
    if not isinstance(project,dict) or not isinstance(files,list) or len(files)>512:raise ValueError('Manifest proyek tidak valid.')
    seen=set();names={}
    for f in files:
        filename=str(f.get('file','')) if isinstance(f,dict) else ''
        if not isinstance(f,dict) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',str(f.get('media_id',''))) or not re.fullmatch(r'[0-9a-f]{64}\.[a-z0-9]{1,8}',filename) or not store.kind_of(filename) or not _SHA.fullmatch(str(f.get('sha256',''))) or type(f.get('size')) is not int or f['size']<1 or f['media_id'] in seen:
            raise ValueError('Daftar media transfer tidak valid.')
        if filename.split('.',1)[0] != f['sha256'] or (filename in names and names[filename] != (f['sha256'],f['size'])):
            raise ValueError('Objek content-addressed tidak cocok dengan checksum/ukuran.')
        seen.add(f['media_id']);names[filename]=(f['sha256'],f['size'])
    required={c.get('media_id') for c in project.get('clips',[]) if c.get('media_id')}
    if not required<=seen:raise ValueError('Referensi media proyek tidak lengkap.')
    return p,b

def stage(project_id,target=None):
    cfg=_cfg();pc=cfg['self'];members=cfg['manifest']['members']
    if target is None:
        target=next((x.get('successor') for x in cc.status().get('members',[]) if x['id']==pc),None)
    if target not in members or target==pc:raise ValueError('Pilih PC tujuan anggota cluster yang berbeda.')
    with _LOCK:
        project=store.get_project(project_id);ident=uuid.uuid4().hex;p=_path(cfg,ident);p.mkdir(parents=True,exist_ok=False)
        index=store.all_media(); mids={x.get('id') for x in project.get('media',[]) if x.get('id')}
        mids|={c.get('media_id') for c in project.get('clips',[]) if c.get('media_id')}
        if len(mids)>512:raise ValueError('Maksimal 512 media per paket.')
        files=[];object_root=_objects(cfg)
        for mid in sorted(mids):
            entry=index.get(mid) or {};src=Path(entry.get('path') or '')
            if not src.is_file() or not store.kind_of(src.name) or src.is_symlink():raise ValueError('Ada media proyek yang hilang atau bukan file media biasa.')
            digest=_digest_file(src);size=src.stat().st_size;suffix=src.suffix.lower()
            name=digest+suffix;object_path=object_root/name;transfer_path=p/name
            if object_path.exists():
                if not _owned_regular(object_path,object_root) or object_path.stat().st_size!=size or _digest_file(object_path)!=digest:
                    raise ValueError('Objek CAS lama tidak cocok; transfer dihentikan tanpa menimpa data.')
            else:
                _safe_copy(src,object_path,digest)
            # A hardlink makes the transfer manifest self-contained while keeping
            # only one physical copy in the shared content-addressed object store.
            if not transfer_path.exists():
                try:os.link(object_path,transfer_path)
                except OSError:_safe_copy(object_path,transfer_path,digest)
            if not _owned_transfer_file(transfer_path,p,cfg,digest):
                raise ValueError('Link/copy objek transfer gagal diverifikasi.')
            files.append({'media_id':mid,'file':name,'name':str(entry.get('name') or src.name)[:250],'sha256':digest,'size':size})
        # A newly edited revision must be staged again. Absolute local media paths are not transferred.
        if store.get_project(project_id)!=project:raise ValueError('Proyek berubah selama transfer; simpan lalu ulangi.')
        project['media']=[{'id':f['media_id'],'name':f['name']} for f in files]
        body={'epoch':cfg['epoch'],'id':ident,'sender':pc,'target':target,'created':time.time(),'project':project,'files':files}
        m._atomic(p/'manifest.json',cc.envelope(body,cfg))
        return {'id':ident,'target':target,'files':len(files),'bytes':sum(f['size'] for f in files),'state':'ready'}

def restore(ident):
    cfg=_cfg();p,b=_manifest(cfg,ident)
    if b['target']!=cfg['self']:raise ValueError('Paket tidak ditujukan ke PC ini.')
    with _LOCK:
        local=store.dirs()['media']/('continuity_'+ident)
        receipt=cc.verified(p/'receipt.json',cfg)
        if receipt and receipt.get('target')==cfg['self'] and receipt.get('manifest_hmac')==m._sign(b,cfg):
            existing=store.get_project(receipt['project_id'])
            # Idempotent success only if the local copies still match.
            for f in b['files']:
                dest=local/f['file']
                if not _owned_regular(dest,local) or _digest_file(dest)!=f['sha256']:raise ValueError('Salinan tujuan tidak lagi sesuai receipt.')
            return {'id':existing['id'],'state':'already_restored'}
        local.mkdir(exist_ok=True)
        if local.is_symlink() or getattr(local.lstat(),'st_file_attributes',0)&0x400 or local.resolve().parent!=store.dirs()['media'].resolve():raise ValueError('Folder pemulihan bukan direktori lokal yang aman.')
        mapping={};public=[]
        for f in b['files']:
            src=p/f['file'];dest=local/f['file']
            if not _owned_transfer_file(src,p,cfg,f['sha256']) or src.stat().st_size!=f['size']:raise ValueError('Media paket tidak tersedia atau tidak aman.')
            if dest.exists():
                if not _owned_regular(dest,local) or _digest_file(dest)!=f['sha256']:raise ValueError('File lokal konflik; jangan timpa file pemulihan.')
            else:_safe_copy(src,dest,f['sha256'])
            entry=media.register_file(str(dest),f['name']);mapping[f['media_id']]=entry['id'];public.append(media.public(entry))
        project=store.normalize(deepcopy(b['project']));project['id']=store.new_id('p');project['media']=public
        for c in project['clips']:
            if c.get('media_id'):c['media_id']=mapping[c['media_id']]
        comparison=project['settings'].get('comparison') or {}
        if comparison.get('opening_media_id') in mapping:comparison['opening_media_id']=mapping[comparison['opening_media_id']]
        project['settings']['continuity']={'transfer_id':ident,'origin_pc':b['sender'],'origin_project_id':b['project']['id']}
        saved=store.save_project(project);saved=store.get_project(saved['id'])
        for f in b['files']:
            if _digest_file(local/f['file'])!=f['sha256']:raise ValueError('Verifikasi disk tujuan gagal.')
        ack={'epoch':cfg['epoch'],'id':ident,'target':cfg['self'],'project_id':saved['id'],'manifest_hmac':m._sign(b,cfg),'at':time.time()}
        m._atomic(p/'receipt.json',cc.envelope(ack,cfg))
        return {'id':saved['id'],'state':'restored','url':'/compiler/#/p/'+saved['id']}

def cleanup(ident):
    """Explicit sender cleanup of transfer payload ONLY; never live media/project/cache."""
    cfg=_cfg();p,b=_manifest(cfg,ident)
    if b['sender']!=cfg['self']:raise ValueError('Hanya PC pengirim yang boleh membersihkan staging.')
    with _LOCK:
        receipt=cc.verified(p/'receipt.json',cfg)
        if not receipt or receipt.get('id')!=ident or receipt.get('target')!=b['target'] or receipt.get('manifest_hmac')!=m._sign(b,cfg):raise ValueError('Belum ada receipt terverifikasi dari tujuan.')
        candidates=[];seen=set()
        for f in b['files']:
            if f['file'] in seen:continue
            seen.add(f['file']);src=p/f['file']
            if not src.exists():continue
            if not _owned_transfer_file(src,p,cfg,f['sha256']) or _digest_file(src)!=f['sha256']:raise ValueError('Staging berubah; cleanup ditolak.')
            candidates.append(src)
        for src in candidates:src.unlink()
        m._atomic(p/'cleaned.json',cc.envelope({'epoch':cfg['epoch'],'id':ident,'at':time.time()},cfg))
        removed_objects=gc_objects(cfg)
        return {'removed':len(candidates),'objects_collected':removed_objects,'state':'cleaned'}

def gc_objects(cfg=None):
    """Remove CAS objects only when no uncleaned, signed transfer references them."""
    cfg=cfg or _cfg();root=_root(cfg);active=set()
    if root.is_dir():
        for folder in root.iterdir():
            if not folder.is_dir() or not _ID.fullmatch(folder.name):continue
            if cc.verified(folder/'cleaned.json',cfg):continue
            try:_,manifest=_manifest(cfg,folder.name)
            except (OSError,ValueError,TypeError,KeyError):continue
            active.update(str(row.get('file')) for row in manifest.get('files',[]))
    objects=_objects(cfg);removed=0
    for obj in objects.iterdir():
        if not obj.is_file() or obj.is_symlink() or obj.name in active:continue
        if not re.fullmatch(r'[0-9a-f]{64}\.[a-z0-9]{1,8}',obj.name):continue
        if not _owned_regular(obj,objects):continue
        try:
            if obj.stat().st_nlink<=1:obj.unlink();removed+=1
        except OSError:continue
    return removed


def listing():
    cfg=_cfg();r=_root(cfg);rows=[]
    if r.is_dir():
        for p in sorted(r.iterdir(),key=lambda x:x.name):
            if not _ID.fullmatch(p.name):continue
            try:_,b=_manifest(cfg,p.name)
            except (OSError,ValueError,TypeError,KeyError):continue
            if cfg['self'] not in (b['sender'],b['target']):continue
            rows.append({'id':p.name,'sender':b['sender'],'target':b['target'],'name':b['project'].get('name'),'created':b['created'],'files':len(b['files']),'state':'cleaned' if cc.verified(p/'cleaned.json',cfg) else 'received' if cc.verified(p/'receipt.json',cfg) else 'ready'})
    return {'projects':store.list_projects(),'transfers':sorted(rows,key=lambda x:x['created'],reverse=True)[:100]}
