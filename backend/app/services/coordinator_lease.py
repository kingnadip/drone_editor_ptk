"""Fenced coordinator election and encrypted Strategi credential escrow.

The shared SMB folder carries signed heartbeat/lease/state envelopes only. Each PC
keeps its own SQLite database. A standby can read Strategi only after the primary
explicitly provisions an encrypted credential envelope to that standby's RSA
public key; the private key is DPAPI-protected on the target Windows account.
"""
from __future__ import annotations
import base64, json, os, shutil, threading, time, uuid, hmac, hashlib, logging
from contextlib import contextmanager
from pathlib import Path

from ..core.config import paths
from . import multipc as m, cluster_continuity as cc

log=logging.getLogger('dvp.coordinator-lease')
LEASE_TTL=90
LOCK_STALE=120
PRIMARY_RETURN_STABLE=300
_LOCK=threading.RLock();_STATE={}


def root(cfg=None):
    cfg=cfg or m.configuration()
    return cc.root(cfg)/'coordinator-authority'


def _private_file(): return paths.data/'secrets'/'multipc-coordinator-private.dpapi.json'


def _atomic_local(path:Path,value:dict):
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.partial')
    tmp.write_text(json.dumps(value,ensure_ascii=False,separators=(',',':')),encoding='utf8')
    os.replace(tmp,path)


def _crypt(value:bytes,protect:bool):
    from .strategy_postgres import _crypt as dpapi
    return dpapi(value,protect)


def _keypair(cfg):
    """Create/reload an RSA keypair; private material never leaves local DPAPI."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    p=_private_file();private=None
    if p.is_file():
        try:
            data=json.loads(p.read_text(encoding='utf8'))
            raw=_crypt(base64.b64decode(data['protected_private'],validate=True),False)
            private=serialization.load_pem_private_key(raw,password=None)
        except Exception as exc:
            raise RuntimeError('Kunci privat koordinator bayangan tidak dapat dibuka pada akun Windows ini.') from exc
    else:
        private=rsa.generate_private_key(public_exponent=65537,key_size=3072)
        raw=private.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption())
        protected=_crypt(raw,True)
        _atomic_local(p,{'schema':1,'protected_private':base64.b64encode(protected).decode('ascii'),'created_at':time.time()})
    public=private.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo).decode('ascii')
    body={'epoch':cfg['epoch'],'pc':cfg['self'],'public_key':public,'updated_at':time.time()}
    m._atomic(root(cfg)/'keys'/(cfg['self']+'.json'),cc.envelope(body,cfg))
    return private


def _read_envelope(path,cfg):
    try:
        value=m._read(path);body=value['body'];signature=value['hmac']
        if body.get('epoch')!=cfg['epoch'] or not hmac.compare_digest(str(signature),m._sign(body,cfg)):return None
        return body
    except (OSError,ValueError,KeyError,TypeError):return None


def _credential_path(cfg,target): return root(cfg)/'credentials'/(target+'.json')


def provision_shadow(target=None):
    """Explicitly provision the next eligible shadow; plaintext is never written to SMB."""
    cfg=m.configuration()
    if cfg['mode']!='folder':raise ValueError('Aktifkan mode folder cluster terlebih dahulu.')
    primary=cfg['manifest']['coordinator']
    if cfg['self']!=primary:raise ValueError('Provisioning credential hanya dapat dimulai dari PC koordinator utama.')
    from . import strategy_postgres
    config,password=strategy_postgres._credentials()
    if not config.get('enabled') or not config.get('rights_confirmed'):
        raise ValueError('Koneksi Strategi harus aktif dan hak akses unduh harus dikonfirmasi pada PC utama.')
    # A real successful read-only connection is required before escrow.
    test=strategy_postgres.test_connection({**config,'password':password})
    if not test.get('ok'):raise ValueError('Uji PostgreSQL Strategi belum lulus; credential tidak dibagikan.')
    ring=cc.ring_order(cfg)
    if target is None:
        target=next((pc for pc in ring if pc!=primary),None)
    if target not in cfg['manifest']['members'] or target==primary:raise ValueError('Pilih satu PC bayangan yang terdaftar pada cluster.')
    key_body=_read_envelope(root(cfg)/'keys'/(target+'.json'),cfg)
    if not _peer_online(cfg,target):raise ValueError('PC bayangan harus online pada folder SMB saat provisioning agar public key dan DPAPI dapat diverifikasi.')
    if not key_body or key_body.get('pc')!=target or time.time()-float(key_body.get('updated_at') or 0)>120:
        raise ValueError('Public key PC bayangan belum tersedia atau sudah kedaluwarsa. Jalankan backend pada PC tujuan, tunggu heartbeat, lalu ulangi.')
    from cryptography.hazmat.primitives import hashes,serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    public=serialization.load_pem_public_key(key_body['public_key'].encode('ascii'))
    aes_key=os.urandom(32);nonce=os.urandom(12)
    payload={'schema':1,'epoch':cfg['epoch'],'target':target,'source':cfg['self'],'issued_at':time.time(),
             'config':{k:config[k] for k in ('host','port','database','username','sslmode','allow_unencrypted','interval','days','date_from','date_to','enabled','rights_confirmed')},
             'password':password}
    raw=json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode('utf8')
    encrypted=AESGCM(aes_key).encrypt(nonce,raw,(cfg['epoch']+'|'+target).encode('utf8'))
    wrapped=public.encrypt(aes_key,padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()),algorithm=hashes.SHA256(),label=None))
    body={'epoch':cfg['epoch'],'target':target,'source':cfg['self'],'issued_at':time.time(),'expires_at':time.time()+30*86400,
          'wrapped_key':base64.b64encode(wrapped).decode('ascii'),'nonce':base64.b64encode(nonce).decode('ascii'),
          'ciphertext':base64.b64encode(encrypted).decode('ascii')}
    m._atomic(_credential_path(cfg,target),cc.envelope(body,cfg))
    return {'provisioned':True,'target':target,'target_name':cfg['manifest']['members'][target],
            'encrypted':True,'plaintext_written_to_shared_folder':False,'expires_in_seconds':30*86400,
            'message':'Credential terenkripsi untuk satu PC bayangan. Password tidak ditulis ke manifest atau file bersama.'}


def _apply_revocation(cfg):
    rev_path=root(cfg)/'credentials'/'revocations'/(cfg['self']+'.json')
    rev=_read_envelope(rev_path,cfg)
    lease=current(cfg);authorized_sources={cfg['manifest']['coordinator']}
    if lease.get('state')=='active' and lease.get('owner'):authorized_sources.add(lease['owner'])
    if not rev or rev.get('target')!=cfg['self'] or rev.get('source') not in authorized_sources:
        return {'state':'not_revoked'}
    try:
        from . import strategy_postgres as sp
        local=sp._read()
        if local.get('delegated_from_coordinator') and float(local.get('delegated_at') or 0)<=float(rev.get('issued_at') or 0):
            sp._file().unlink(missing_ok=True)
            sp._NEXT=0;sp._FAILURES=0;sp._STOP.set();sp._WAKE.set();sp._STATE.clear();sp._STATE.update({'ok':False,'reason':'credential_revoked','stage':'configuration','message':'Credential Strategi bayangan dicabut oleh koordinator.'})
    except Exception as exc:
        return {'state':'revoke_deferred','error_type':type(exc).__name__}
    return {'state':'revoked','issued_at':rev.get('issued_at')}


def revoke_shadow_credentials():
    cfg=m.configuration()
    if cfg['mode']!='folder':return {'revoked':False,'reason':'independent'}
    if cfg['self']!=cfg['manifest']['coordinator'] and not is_authority(cfg):
        raise ValueError('Hanya koordinator utama atau authority aktif yang boleh mencabut credential shadow.')
    revoked=[];base=root(cfg)/'credentials';base.mkdir(parents=True,exist_ok=True);now=time.time()
    for target in cfg['manifest']['members']:
        if target==cfg['self']:continue
        body={'epoch':cfg['epoch'],'source':cfg['self'],'target':target,'issued_at':now,'reason':'operator_disconnected_strategi'}
        m._atomic(base/'revocations'/(target+'.json'),cc.envelope(body,cfg))
        try:_credential_path(cfg,target).unlink(missing_ok=True)
        except OSError:log.warning('Credential escrow ciphertext cleanup deferred for %s',target)
        revoked.append(target)
    return {'revoked':True,'targets':revoked,'plaintext_written':False}


def _consume_credential(cfg,private):
    revocation=_read_envelope(root(cfg)/'credentials'/'revocations'/(cfg['self']+'.json'),cfg)
    revoked_state=_apply_revocation(cfg) if revocation else {'state':'not_revoked'}
    path=_credential_path(cfg,cfg['self']);body=_read_envelope(path,cfg)
    if not body:return {'state':'revoked' if revoked_state.get('state')=='revoked' else 'not_provisioned'}
    if revocation and revocation.get('target')==cfg['self'] and float(revocation.get('issued_at') or 0)>=float(body.get('issued_at') or 0):
        return {'state':'revoked' if revoked_state.get('state')=='revoked' else revoked_state.get('state')}
    if body.get('target')!=cfg['self'] or float(body.get('expires_at') or 0)<time.time():return {'state':'expired_or_wrong_target'}
    receipt=root(cfg)/'credentials'/(cfg['self']+'.receipt.json')
    old=_read_envelope(receipt,cfg)
    if old and old.get('ciphertext_hash')==hashlib.sha256(str(body.get('ciphertext')).encode()).hexdigest():return {'state':'installed'}
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    aes_key=private.decrypt(base64.b64decode(body['wrapped_key']),padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()),algorithm=hashes.SHA256(),label=None))
    raw=AESGCM(aes_key).decrypt(base64.b64decode(body['nonce']),base64.b64decode(body['ciphertext']),(cfg['epoch']+'|'+cfg['self']).encode('utf8'))
    payload=json.loads(raw)
    if payload.get('epoch')!=cfg['epoch'] or payload.get('target')!=cfg['self'] or payload.get('source')!=cfg['manifest']['coordinator']:
        raise ValueError('Credential escrow tidak cocok dengan cluster/PC tujuan.')
    from . import strategy_postgres
    strategy_postgres.store_delegated_config(payload['config'],payload['password'])
    m._atomic(receipt,cc.envelope({'epoch':cfg['epoch'],'pc':cfg['self'],'ciphertext_hash':hashlib.sha256(str(body.get('ciphertext')).encode()).hexdigest(),'installed_at':time.time()},cfg))
    return {'state':'installed'}


def _lease():
    cfg=m.configuration();body=_read_envelope(root(cfg)/'lease.json',cfg)
    if not body:return None
    try:
        if body.get('owner') not in cfg['manifest']['members'] or int(body.get('fence',0))<1:return None
        if float(body.get('expires_at') or 0)<=time.time():return None
        return body
    except (TypeError,ValueError):return None


def current(cfg=None):
    cfg=cfg or m.configuration()
    if cfg['mode']!='folder':return {'owner':None,'fence':0,'state':'independent'}
    body=_read_envelope(root(cfg)/'lease.json',cfg)
    if not body:return {'owner':None,'fence':0,'state':'unavailable'}
    try:
        body={**body,'expires_in_seconds':max(0,int(float(body['expires_at'])-time.time()))}
        body['state']='active' if body['expires_in_seconds']>0 else 'expired'
        return body
    except (TypeError,ValueError,KeyError):return {'owner':None,'fence':0,'state':'invalid'}


@contextmanager
def _election_lock(cfg):
    lock=root(cfg)/'election.lock';lock.parent.mkdir(parents=True,exist_ok=True);token=uuid.uuid4().hex;owned=False
    try:
        try:
            lock.mkdir();owned=True
        except FileExistsError:
            try:
                owner=json.loads((lock/'owner.json').read_text(encoding='utf8'))
                age=time.time()-float(owner.get('at') or lock.stat().st_mtime)
                owner_pc=owner.get('pc')
            except Exception:
                age=time.time()-lock.stat().st_mtime;owner_pc=None
            if age>LOCK_STALE and (owner_pc not in cfg['manifest']['members'] or owner_pc==cfg['self'] or not _peer_online(cfg,owner_pc)):
                stale=lock.with_name('election.stale.'+uuid.uuid4().hex)
                try:os.replace(lock,stale);shutil.rmtree(stale,ignore_errors=True)
                except OSError:pass
                try:lock.mkdir();owned=True
                except FileExistsError:owned=False
        if owned:
            (lock/'owner.json').write_text(json.dumps({'pc':cfg['self'],'token':token,'at':time.time()}),encoding='utf8')
            yield True
        else:yield False
    finally:
        if owned:
            try:
                owner=json.loads((lock/'owner.json').read_text(encoding='utf8'))
                if owner.get('token')==token:shutil.rmtree(lock,ignore_errors=True)
            except OSError:pass


def _peer_online(cfg,pc):
    hb=cc.verified(cc.root(cfg)/'heartbeat'/(pc+'.json'),cfg)
    if not hb or hb.get('pc')!=pc:return False
    try:return -15<=time.time()-float(hb.get('at') or 0)<=cc.STALE
    except (TypeError,ValueError):return False


def _state_snapshot_path(cfg): return root(cfg)/'registry-state.json'


def _can_failback(cfg):
    """Do not preempt the shadow while a valid remote lease is still running."""
    path=_state_snapshot_path(cfg);state=_read_envelope(path,cfg)
    if not state:return False
    now=time.time()
    return not any(row.get('state')=='running' and float(row.get('expires') or 0)>now for row in state.get('jobs',[]))


def _primary_db_ready():
    """Failback only when the preferred primary can re-open its saved read-only source."""
    try:
        from . import strategy_postgres as sp
        cfg,password=sp._credentials()
        if not cfg.get('enabled') or not cfg.get('rights_confirmed'):return False
        with sp._connect(cfg,password) as con:
            sp._verify_read_only(con)
            con.execute(sp.MASTER_SQL).fetchmany(1)
            a,b=sp._window(cfg)
            con.execute(sp.VIDEO_SQL+' ORDER BY s.tanggal DESC,s.id DESC LIMIT 1',(a,b)).fetchall()
        return True
    except Exception:
        return False


def _write_lease(cfg,owner,fence,reason,now):
    body={'epoch':cfg['epoch'],'owner':owner,'fence':int(fence),'term':uuid.uuid4().hex,
          'preferred_coordinator':cfg['manifest']['coordinator'],'reason':reason,
          'issued_at':now,'expires_at':now+LEASE_TTL,'updated_at':now}
    m._atomic(root(cfg)/'lease.json',cc.envelope(body,cfg))
    check=_read_envelope(root(cfg)/'lease.json',cfg)
    if not check or check.get('owner')!=owner or check.get('fence')!=int(fence):raise RuntimeError('Lease authority gagal diverifikasi setelah ditulis.')
    return body


def _notify_authority_change(cfg, old_owner, new_owner, fence, reason):
    try:
        from . import telegram_alerts
        members = cfg['manifest']['members']
        old_name = members.get(old_owner, old_owner or 'belum ada')
        new_name = members.get(new_owner, new_owner)
        if reason == 'preferred_primary_returned':
            title = 'UAIP · FAILBACK KOORDINATOR'
            detail = 'PC utama kembali stabil; authority dipindahkan setelah pemeriksaan database read-only dan job lease.'
        elif reason == 'current_coordinator_heartbeat_stale':
            title = 'UAIP · TAKEOVER KOORDINATOR BAYANGAN'
            detail = 'Koordinator sebelumnya stale; successor mengambil lease baru, menaikkan fencing token, lalu memulihkan snapshot registry.'
        else:
            title = 'UAIP · AUTHORITY KOORDINATOR'
            detail = reason
        telegram_alerts.enqueue_message(
            f"{title}\nSebelumnya: {old_name}\nKoordinator aktif: {new_name}\nFencing token: {fence}\n{detail}\nStatus: authority diverifikasi setelah penulisan lease.",
            dedupe_key=f"coordinator-authority:{cfg['epoch']}:{fence}:{new_owner}")
    except Exception as exc:
        log.warning('Notifikasi perubahan authority ditunda: %s', type(exc).__name__)


def tick(cfg=None,rows=None,now=None):
    cfg=cfg or m.configuration();now=time.time() if now is None else now
    if cfg['mode']!='folder':return {'state':'independent','automatic_takeover':False}
    private=None;key_state='unavailable';credential_state='not_provisioned'
    try:
        private=_keypair(cfg);key_state='ready';credential_state=_consume_credential(cfg,private).get('state')
    except Exception as exc:
        key_state='not_ready';_STATE['key_error_type']=type(exc).__name__
    primary=cfg['manifest']['coordinator'];lease=_read_envelope(root(cfg)/'lease.json',cfg)
    lease_owner=lease.get('owner') if lease else None;fence=int(lease.get('fence') or 0) if lease else 0
    owner_online=_peer_online(cfg,lease_owner) if lease_owner else False
    owner_hb=cc.verified(cc.root(cfg)/'heartbeat'/(str(lease_owner)+'.json'),cfg) if lease_owner else None
    primary_hb=cc.verified(cc.root(cfg)/'heartbeat'/(primary+'.json'),cfg)
    primary_online=bool(primary_hb and primary_hb.get('pc')==primary and -15<=now-float(primary_hb.get('at') or 0)<=cc.STALE)
    primary_since=float(primary_hb.get('online_since') or primary_hb.get('at') or now) if primary_online else None
    eligible_candidate=(cfg['self']==primary) or (credential_state=='installed' and key_state=='ready')
    action=None
    need_initial=lease is None
    stale_owner=bool(lease_owner and not owner_online and owner_hb and owner_hb.get('pc')==lease_owner and now-float(owner_hb.get('at') or 0)>cc.STALE)
    return_to_primary=bool(lease_owner and lease_owner!=primary and primary_online and primary_since and now-primary_since>=PRIMARY_RETURN_STABLE and _can_failback(cfg) and _primary_db_ready())
    candidate=None
    if stale_owner:
        candidate=next((pc for pc in cc.successors(cfg,lease_owner) if _peer_online(cfg,pc)),None)
    if need_initial and cfg['self']==primary:action='initial_primary'
    elif return_to_primary and cfg['self']==primary:action='failback_to_primary'
    elif stale_owner and candidate==cfg['self'] and eligible_candidate:action='takeover_primary' if cfg['self']==primary else 'takeover_shadow'
    elif lease_owner==cfg['self']:action='renew'
    if action:
        with _election_lock(cfg) as acquired:
            if acquired:
                latest=_read_envelope(root(cfg)/'lease.json',cfg);latest_owner=latest.get('owner') if latest else None
                latest_fence=int(latest.get('fence') or 0) if latest else 0
                latest_online=_peer_online(cfg,latest_owner) if latest_owner else False
                if action=='initial_primary' and latest is None:
                    _write_lease(cfg,primary,max(1,latest_fence+1),'initial_primary',now)
                elif action=='renew' and latest_owner==cfg['self'] and latest_fence==fence:
                    _write_lease(cfg,cfg['self'],fence,'lease_renewal',now)
                elif action in ('takeover_shadow','takeover_primary') and latest_owner==lease_owner and not latest_online and eligible_candidate:
                    written = _write_lease(cfg,cfg['self'],latest_fence+1,'current_coordinator_heartbeat_stale',now)
                    _notify_authority_change(cfg, latest_owner, cfg['self'], written['fence'], written['reason'])
                    try:
                        from . import job_registry
                        job_registry.restore_snapshot(cfg)
                    except Exception as exc:log.warning('Registry snapshot import deferred: %s',type(exc).__name__)
                elif action=='failback_to_primary' and latest_owner==lease_owner and _can_failback(cfg):
                    written = _write_lease(cfg,primary,latest_fence+1,'preferred_primary_returned',now)
                    _notify_authority_change(cfg, latest_owner, primary, written['fence'], written['reason'])
                    try:
                        from . import job_registry
                        job_registry.restore_snapshot(cfg)
                    except Exception as exc:log.warning('Registry failback snapshot import deferred: %s',type(exc).__name__)
    active=current(cfg);authority=bool(active.get('owner')==cfg['self'] and active.get('state')=='active')
    state={'state':'authority' if authority else 'standby' if active.get('owner') else 'authority_unavailable',
           'owner':active.get('owner'),'owner_name':cfg['manifest']['members'].get(active.get('owner')),
           'fence':active.get('fence',0),'expires_in_seconds':active.get('expires_in_seconds'),
           'preferred_coordinator':primary,'credential_state':credential_state,'key_state':key_state,
           'automatic_takeover':True,'automatic_failback':True,'lease_ttl_seconds':LEASE_TTL,
           'stale_seconds':cc.STALE,'primary_return_stable_seconds':PRIMARY_RETURN_STABLE,
           'last_action':action,'updated_at':now}
    with _LOCK:_STATE.clear();_STATE.update(state)
    return state


def is_authority(cfg=None):
    cfg=cfg or m.configuration()
    if cfg['mode']=='independent':return True
    lease=current(cfg)
    return lease.get('state')=='active' and lease.get('owner')==cfg['self']


def status():
    with _LOCK:state=dict(_STATE)
    try:
        cfg=m.configuration()
        if cfg['mode']=='folder':
            shadows={}
            ring=cc.ring_order(cfg);primary=cfg['manifest']['coordinator']
            recommended=next((pc for pc in cc.successors(cfg,primary)),None)
            for target,name in cfg['manifest']['members'].items():
                if target==cfg['self']:continue
                receipt=_read_envelope(root(cfg)/'credentials'/(target+'.receipt.json'),cfg)
                envelope=_read_envelope(_credential_path(cfg,target),cfg)
                revocation=_read_envelope(root(cfg)/'credentials'/'revocations'/(target+'.json'),cfg)
                if revocation and (not receipt or float(revocation.get('issued_at') or 0)>=float(receipt.get('installed_at') or 0)):
                    item_state='revoked'
                elif receipt and envelope and float(envelope.get('expires_at') or 0)<time.time():
                    item_state='expired'
                elif receipt and envelope and receipt.get('ciphertext_hash')==hashlib.sha256(str(envelope.get('ciphertext')).encode()).hexdigest():
                    item_state='installed'
                elif envelope:item_state='pending_import'
                else:item_state='not_provisioned'
                shadows[target]={'name':name,'state':item_state,'installed_at':receipt.get('installed_at') if receipt else None}
            state['shadow_credentials']=shadows
            state['recommended_shadow']=recommended
            state['lease']=current(cfg)
    except Exception:pass
    return state or {'state':'not_started','automatic_takeover':True,'automatic_failback':True,'shadow_credentials':{}}
