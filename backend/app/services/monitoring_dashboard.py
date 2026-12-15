"""Read-only monitoring projection of production records; no new video discovery queue."""
from __future__ import annotations
import copy, csv, io, json, os, re, threading, logging, time, hashlib
from datetime import datetime, date, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from ..core.config import paths
from ..core.calendar_bounds import MIN_DATE, MAX_DATE, validate_calendar_date, validate_calendar_year
from ..database import db
from .node_naming import normalize_transport_node_name, has_transport_facility_marker
from .site_identity import key
ROOT=Path(__file__).resolve().parents[3]
_STOP=threading.Event(); _THREAD=None
_NODE_CONFIG_LOCK=threading.RLock()
_CONFIG_CACHE=None
_CONFIG_CACHE_KEY=None
_THROUGHPUT_LOCK=threading.RLock()
_THROUGHPUT_CACHE=None
_THROUGHPUT_CACHE_AT=0.0
_THROUGHPUT_CACHE_KEY=None
_THROUGHPUT_TTL_SECONDS=60.0
log=logging.getLogger(__name__)

def _master_nodes_from_disk():
    """Read the operator-owned 92-node manifest; runtime data cannot expand it."""
    source = ROOT / 'config/monitoring_nodes.json'
    payload = json.loads(source.read_text(encoding='utf8'))
    nodes = list(payload.get('nodes') or [])
    seen = set()
    clean = []
    for name in nodes:
        identity = key(name)
        if identity and identity not in seen:
            seen.add(identity)
            clean.append(str(name).strip())
    return clean


def _master_resolver(master_nodes, aliases=None):
    by_key = {key(name): name for name in master_nodes if key(name)}
    alias_lookup = {}
    for alias, canonical in (aliases or {}).items():
        target = by_key.get(key(canonical))
        if target:
            alias_lookup[key(alias)] = target
    def resolve(value):
        identity = key(value)
        return by_key.get(identity) or alias_lookup.get(identity)
    return resolve


def _active_node_names(master_nodes, custom_nodes):
    """Canonical active inventory: immutable shipped 92 plus explicit additions."""
    result=[]; seen=set()
    for value in list(master_nodes or []) + list(custom_nodes or []):
        identity=key(value)
        if identity and identity not in seen:
            result.append(str(value).strip()); seen.add(identity)
    return result


def _normalize_custom_node(value, active_nodes=()):
    """Normalize an explicitly operator-entered transport facility name.

    Unlike title parsing, this accepts only a single facility name, never a source
    publisher/video title. The generic transport normalizer remains the authority.
    """
    normalized=normalize_transport_node_name(value)
    if not normalized or not has_transport_facility_marker(value):
        return ''
    identity=key(normalized)
    for known in active_nodes or ():
        if key(known)==identity:
            return known
    return normalized


def config():
    """Load the immutable 92-node base plus separately registered custom nodes.

    Legacy unknown rows remain archived. Only ``custom_nodes`` (written by the
    explicit add/import action) can extend the active inventory, so stale duplicates
    from older installations never silently inflate the master.
    """
    global _CONFIG_CACHE, _CONFIG_CACHE_KEY
    base_path=ROOT/'config/monitoring_nodes.json'
    override=paths.data/'monitoring'/'nodes.json'
    base_stat=base_path.stat()
    override_stat=override.stat() if override.is_file() else None
    cache_key=(str(paths.data),base_stat.st_mtime_ns,base_stat.st_size,
               override_stat.st_mtime_ns if override_stat else None,
               override_stat.st_size if override_stat else None)
    with _NODE_CONFIG_LOCK:
        if _CONFIG_CACHE is not None and _CONFIG_CACHE_KEY==cache_key:
            return copy.deepcopy(_CONFIG_CACHE)
        base=json.loads(base_path.read_text(encoding='utf8'))
        master_nodes=_master_nodes_from_disk()
        archived=list(dict.fromkeys(base.get('archived_nodes') or base.get('legacy_retained_nodes') or []))
        extra={}
        if override_stat is not None:
            try: extra=json.loads(override.read_text(encoding='utf8'))
            except (OSError,ValueError,TypeError):
                log.warning('Konfigurasi simpul tidak dapat dibaca; memakai master bawaan tanpa menghapus file.',exc_info=True)
                extra={}
        archived=list(dict.fromkeys(list(archived) + list(extra.get('archived_nodes') or [])))
        raw_aliases={**(base.get('aliases') or {}),**(extra.get('aliases') or {})}
        custom_nodes=[]; custom_keys=set()
        for raw in extra.get('custom_nodes') or []:
            normalized=_normalize_custom_node(raw,master_nodes)
            identity=key(normalized)
            if normalized and identity not in {key(n) for n in master_nodes} and identity not in custom_keys:
                custom_nodes.append(normalized); custom_keys.add(identity)
            elif raw and not normalized:
                archived.append(str(raw))
        active_nodes=_active_node_names(master_nodes,custom_nodes)
        resolve=_master_resolver(active_nodes,raw_aliases)
        for raw in list(extra.get('nodes') or [])+list(extra.get('legacy_retained_nodes') or []):
            if not resolve(raw) and str(raw) not in archived:
                archived.append(str(raw))
        archived=list(dict.fromkeys(archived))

        raw_priority=list(extra.get('priority') or [])
        priority_source=raw_priority if extra.get('replace_priority') is True else list(base.get('priority') or [])+raw_priority
        priority=[]; seen=set()
        for value in priority_source:
            canonical=resolve(value); identity=key(canonical) if canonical else ''
            if identity and identity not in seen:
                priority.append(canonical); seen.add(identity)
        critical=[]; seen=set()
        for value in list(base.get('critical') or [])+list(extra.get('critical') or []):
            canonical=resolve(value); identity=key(canonical) if canonical else ''
            if identity and identity not in seen:
                critical.append(canonical); seen.add(identity)
        aliases={}
        for alias,target in raw_aliases.items():
            canonical=resolve(target); alias_identity=key(alias)
            if canonical and alias_identity and alias_identity!=key(canonical):
                aliases[str(alias)]=canonical

        base.update({
            'nodes':active_nodes,'master_nodes':master_nodes,'custom_nodes':custom_nodes,
            'priority':priority,'critical':critical,'aliases':aliases,
            'archived_nodes':archived,'legacy_retained_nodes':[],
            'registry_revision':'master-92-plus-custom-v1',
            'registry_change_id':int(extra.get('registry_change_id') or 0),
            'registry_source_pc':extra.get('registry_source_pc'),
        })
        for field in ('timezone','stale_hours','grace_minutes','hourly_grace_minutes','hourly_monitor_all_nodes'):
            if field in extra: base[field]=extra[field]
        migrated={**extra,'schema':3,'registry_revision':'master-92-plus-custom-v1',
                  'nodes':list(master_nodes),'custom_nodes':list(custom_nodes),
                  'archived_nodes':archived,'legacy_retained_nodes':[],
                  'priority':priority,'critical':critical,'aliases':aliases,'replace_priority':True}
        must_migrate=(override_stat is not None and (
            extra.get('schema')!=3 or extra.get('registry_revision')!='master-92-plus-custom-v1'
            or list(extra.get('custom_nodes') or [])!=custom_nodes
            or list(extra.get('nodes') or [])!=master_nodes
            or list(extra.get('archived_nodes') or [])!=archived
            or list(extra.get('priority') or [])!=priority
            or list(extra.get('critical') or [])!=critical
            or dict(extra.get('aliases') or {})!=aliases))
        if must_migrate:
            try:
                override.parent.mkdir(parents=True,exist_ok=True)
                temporary=override.with_name(override.name+f'.{os.getpid()}.{threading.get_ident()}.tmp')
                temporary.write_text(json.dumps(migrated,ensure_ascii=False,indent=2)+'\n',encoding='utf8')
                os.replace(temporary,override)
            except OSError:
                log.warning('Migrasi registry simpul belum dapat disimpan; konfigurasi tetap aktif di memori.',exc_info=True)
        elif override_stat is None:
            base['nodes']=master_nodes
            base['master_nodes']=master_nodes
            base['custom_nodes']=[]
            base['priority']=[n for n in (base.get('priority') or []) if key(n) in {key(x) for x in master_nodes}]
            base['critical']=[n for n in (base.get('critical') or []) if key(n) in {key(x) for x in master_nodes}]
            base['aliases']={a:b for a,b in (base.get('aliases') or {}).items() if key(b) in {key(x) for x in master_nodes}}
        base['nodes']=_active_node_names(master_nodes,custom_nodes)
        base['master_nodes']=list(master_nodes)
        base['custom_nodes']=list(custom_nodes)
        resolve=_master_resolver(base['nodes'],base.get('aliases'))
        for field in ('priority','critical'):
            clean=[]; seen=set()
            for value in base.get(field) or []:
                canonical=resolve(value); identity=key(canonical) if canonical else ''
                if identity and identity not in seen:
                    clean.append(canonical); seen.add(identity)
            base[field]=clean
        base['aliases']={alias:canonical for alias,target in (base.get('aliases') or {}).items()
                         if (canonical:=resolve(target)) and key(alias)!=key(canonical)}
        _CONFIG_CACHE=base; _CONFIG_CACHE_KEY=cache_key
        return copy.deepcopy(base)


def ensure_persistent_node_registry():
    """Materialize the shipped 92-node master on first boot without resetting operator data."""
    path = paths.data / 'monitoring' / 'nodes.json'
    cfg = config()
    if not path.is_file():
        # _save_node_config is an additive, atomic write. At this point there are
        # no runtime custom nodes/priority overrides to overwrite.
        _save_node_config(cfg, bump_revision=False)
    return node_registry()


def _save_node_config(cfg, *, bump_revision=True):
    global _CONFIG_CACHE,_CONFIG_CACHE_KEY
    if bump_revision: cfg['registry_change_id']=int(cfg.get('registry_change_id') or 0)+1
    cfg.setdefault('registry_source_pc',None)
    master_nodes=_master_nodes_from_disk()
    custom_nodes=[]; seen={key(n) for n in master_nodes}
    for raw in cfg.get('custom_nodes') or []:
        normalized=_normalize_custom_node(raw,master_nodes)
        identity=key(normalized)
        if normalized and identity not in seen:
            custom_nodes.append(normalized); seen.add(identity)
    active_nodes=_active_node_names(master_nodes,custom_nodes)
    resolve=_master_resolver(active_nodes,cfg.get('aliases') or {})
    def canonical_list(values):
        result=[]; seen_keys=set()
        for value in values or []:
            canonical=resolve(value); identity=key(canonical) if canonical else ''
            if identity and identity not in seen_keys:
                result.append(canonical); seen_keys.add(identity)
        return result
    canonical_aliases={}
    for alias,target in (cfg.get('aliases') or {}).items():
        canonical=resolve(target)
        if canonical and key(alias) and key(alias)!=key(canonical): canonical_aliases[str(alias)]=canonical
    path=paths.data/'monitoring'/'nodes.json'
    path.parent.mkdir(parents=True,exist_ok=True)
    payload={'schema':3,'registry_revision':'master-92-plus-custom-v1','nodes':master_nodes,
             'custom_nodes':custom_nodes,'archived_nodes':list(dict.fromkeys(cfg.get('archived_nodes') or [])),
             'priority':canonical_list(cfg.get('priority')),'critical':canonical_list(cfg.get('critical')),
             'aliases':canonical_aliases,'replace_priority':True,
             'registry_change_id':int(cfg.get('registry_change_id') or 0),
             'registry_source_pc':cfg.get('registry_source_pc'),'timezone':cfg.get('timezone','Asia/Jakarta'),
             'stale_hours':cfg.get('stale_hours',24),'grace_minutes':cfg.get('grace_minutes',15),
             'hourly_grace_minutes':cfg.get('hourly_grace_minutes',20),
             'hourly_monitor_all_nodes':bool(cfg.get('hourly_monitor_all_nodes',True))}
    temporary=path.with_name(path.name+f'.{os.getpid()}.{threading.get_ident()}.tmp')
    try:
        with open(temporary,'w',encoding='utf8',newline='\n') as handle:
            handle.write(json.dumps(payload,ensure_ascii=False,indent=2)+'\n')
            handle.flush(); os.fsync(handle.fileno())
        os.replace(temporary,path)
    finally:
        try: temporary.unlink(missing_ok=True)
        except OSError: pass
    _CONFIG_CACHE=None; _CONFIG_CACHE_KEY=None


def node_registry():
    cfg=config(); priority_keys={key(n) for n in cfg.get('priority',[])}
    critical_keys={key(n) for n in cfg.get('critical',[])}
    master_keys={key(n) for n in cfg.get('master_nodes',[])}
    names=list(cfg.get('nodes') or [])
    alias_rows={}
    for alias,canonical in (cfg.get('aliases') or {}).items(): alias_rows.setdefault(key(canonical),[]).append(alias)
    priority_order={key(name):index+1 for index,name in enumerate(cfg.get('priority',[])) if key(name)}
    rows=[{'name':name,'priority':key(name) in priority_keys,
           'priority_rank':0 if key(name) in critical_keys else priority_order.get(key(name),999),
           'critical':key(name) in critical_keys,'is_custom':key(name) not in master_keys,
           'legacy_retained':False,
           'aliases':sorted(alias_rows.get(key(name),[]),key=str.casefold)} for name in names]
    rows.sort(key=lambda row:(not row['priority'], row['priority_rank'] if row['priority'] else 999, row['is_custom'], names.index(row['name'])))
    try:
        from . import multipc
        state=multipc.configuration(); manifest=state.get('manifest') or {}
        can_edit=state.get('mode')=='independent' or state.get('self')==manifest.get('coordinator')
        edit_reason='' if can_edit else 'Master simpul dan prioritas hanya dapat diubah pada PC koordinator.'
    except Exception:
        can_edit=False; edit_reason='Status otoritas belum dapat diverifikasi.'
    return {'nodes':rows,'registered_nodes':len(rows),'master_node_count':len(master_keys),
            'custom_node_count':sum(1 for row in rows if row['is_custom']),
            'requested_master_nodes':len(master_keys),'legacy_retained_nodes':0,
            'archived_nodes':list(cfg.get('archived_nodes',[])),
            'archived_node_count':len(cfg.get('archived_nodes',[])),
            'registry_revision':cfg.get('registry_revision','master-92-plus-custom-v1'),
            'registry_change_id':int(cfg.get('registry_change_id') or 0),
            'registry_source_pc':cfg.get('registry_source_pc'),
            'priority_count':sum(1 for row in rows if row['priority']),
            'nonpriority_count':sum(1 for row in rows if not row['priority']),
            'can_edit':can_edit,'edit_reason':edit_reason,
            'override_path':str(paths.data/'monitoring'/'nodes.json')}


def _resolve_registered_node(name,cfg):
    normalized=_normalize_registry_name(name,tuple(cfg.get('nodes') or []))
    if not normalized: raise ValueError('Nama simpul tidak valid atau bukan nama fasilitas transportasi.')
    _,aliases=lookup(cfg)
    canonical=aliases.get(key(normalized)) or aliases.get(key(name))
    if not canonical: raise ValueError('Simpul belum terdaftar. Tambahkan simpul terlebih dahulu.')
    return canonical


def add_node(name, priority=False):
    """Explicitly add a custom transport node; the shipped 92 remain unchanged."""
    if not isinstance(priority, bool):
        raise ValueError('Status priority harus boolean.')
    with _NODE_CONFIG_LOCK:
        cfg = config()
        normalized = _normalize_custom_node(name, cfg.get('nodes') or [])
        if not normalized:
            raise ValueError('Nama simpul baru harus menyebut jenis fasilitas transportasi dan lokasi yang jelas (contoh: Pelabuhan X, Gerbang Tol Y, Stasiun Z, Terminal X, atau Jalan Arteri X).')
        names = list(cfg.get('nodes') or [])
        by_key = {key(n): n for n in names}
        _, known_aliases = lookup(cfg)
        alias_target = known_aliases.get(key(normalized)) or known_aliases.get(key(name))
        if alias_target and key(alias_target) not in by_key:
            raise ValueError('Alias simpul mengarah ke target yang tidak aktif; perbaiki pemetaan alias terlebih dahulu.')
        if alias_target and key(alias_target) != key(normalized):
            raise ValueError(f"Nama tersebut sudah terdaftar sebagai alias dari {alias_target}; gunakan fitur alias, bukan simpul baru.")
        existing = by_key.get(key(normalized))
        if existing:
            if str(name or '').strip().casefold() != str(existing).strip().casefold():
                raise ValueError(f"Nama tersebut sudah terdaftar atau dikenali sebagai alias/variasi dari {existing}; gunakan simpul yang sudah ada, bukan menambah duplikat.")
            canonical = existing
            created = False
        else:
            if len(cfg.get('custom_nodes') or []) >= 200:
                raise ValueError('Batas 200 simpul tambahan tercapai. Master bawaan 92 simpul tidak berubah.')
            canonical = normalized
            cfg.setdefault('custom_nodes', []).append(canonical)
            cfg['nodes'] = _active_node_names(cfg.get('master_nodes'), cfg['custom_nodes'])
            created = True
        cfg['priority'] = [n for n in cfg.get('priority', []) if key(n) != key(canonical)]
        if priority:
            cfg['priority'].append(canonical)
        _save_node_config(cfg)
    result = node_registry()
    row = next((item for item in result['nodes'] if key(item['name']) == key(canonical)), None)
    result['created_node'] = row if created else None
    result['updated_node'] = row
    result['persisted'] = bool(row and row['priority'] is priority)
    return result


def set_node_priority(name,priority):
    if not isinstance(priority,bool): raise ValueError('Status priority harus boolean.')
    with _NODE_CONFIG_LOCK:
        cfg=config(); canonical=_resolve_registered_node(name,cfg)
        cfg['priority']=[n for n in cfg.get('priority',[]) if key(n)!=key(canonical)]
        if priority: cfg['priority'].append(canonical)
        _save_node_config(cfg)
    result=node_registry()
    row=next((item for item in result['nodes'] if key(item['name'])==key(canonical)),None)
    result['updated_node']=row; result['persisted']=bool(row and row['priority'] is priority)
    return result


def set_node_critical(name, critical):
    """Persist the operator's critical tier independently of ordinary priority."""
    if not isinstance(critical, bool):
        raise ValueError('Status critical harus boolean.')
    with _NODE_CONFIG_LOCK:
        cfg = config(); canonical = _resolve_registered_node(name, cfg)
        cfg['critical'] = [n for n in cfg.get('critical', []) if key(n) != key(canonical)]
        if critical:
            # Critical is an explicit top tier and therefore always participates
            # in priority scheduling; clearing critical does not demote ordinary priority.
            cfg['critical'].append(canonical)
            if key(canonical) not in {key(n) for n in cfg.get('priority', [])}:
                cfg.setdefault('priority', []).append(canonical)
        _save_node_config(cfg)
    result = node_registry()
    row = next((item for item in result['nodes'] if key(item['name']) == key(canonical)), None)
    result['updated_node'] = row
    result['persisted'] = bool(row and row['critical'] is critical and (not critical or row['priority']))
    return result

def add_node_alias(alias, canonical_name):
    alias_name=normalize_transport_node_name(alias)
    if not alias_name:
        raise ValueError('Alias simpul tidak valid.')
    with _NODE_CONFIG_LOCK:
        cfg=config(); canonical=_resolve_registered_node(canonical_name,cfg)
        _,aliases=lookup(cfg)
        existing=aliases.get(key(alias_name))
        if existing and key(existing)!=key(canonical):
            raise ValueError('Alias sudah terhubung ke simpul master lain.')
        if key(alias_name)==key(canonical):
            raise ValueError('Alias sama dengan nama simpul master.')
        cfg['aliases'][alias_name]=canonical
        _save_node_config(cfg)
    return node_registry()


def _normalize_registry_name(value, known_names=()):
    """Normalize an operator registry name without weakening video-title parsing.

    A small number of institutional labels are intentionally rejected by the
    generic title parser. They remain valid only when they exactly resolve to a
    canonical node already present in the explicit monitoring master.
    """
    # Exact master identity wins over heuristic text normalization. This is
    # important for official institutional labels already present in the
    # operator-owned registry (for example UPP/UPT port authority names).
    raw_key=key(value)
    if raw_key:
        for known in known_names:
            if key(known)==raw_key:
                return known
    normalized=normalize_transport_node_name(value)
    if normalized:
        return normalized
    return ''


def import_node_registry(payload):
    if not isinstance(payload,dict) or not isinstance(payload.get('nodes'),list):
        raise ValueError('File master simpul tidak memiliki daftar nodes yang valid.')
    entries=payload['nodes']
    if not entries or len(entries)>500: raise ValueError('Daftar simpul harus berisi 1–500 simpul.')
    with _NODE_CONFIG_LOCK:
        cfg=config(); master=list(cfg.get('master_nodes') or _master_nodes_from_disk())
        master_by_key={key(n):n for n in master}; seen=set(); custom=[]; priorities=[]; imported_aliases={}
        for entry in entries:
            if isinstance(entry,str): entry={'name':entry,'priority':False,'aliases':[]}
            if not isinstance(entry,dict) or not isinstance(entry.get('name'),str):
                raise ValueError('Setiap simpul harus memiliki name yang valid.')
            raw=entry['name'].strip(); normalized=_normalize_registry_name(raw,master)
            node_key=key(normalized) if normalized else ''
            canonical=master_by_key.get(node_key) if node_key else None
            if not canonical:
                normalized=_normalize_custom_node(raw,master)
                if not normalized: raise ValueError(f'Nama simpul tambahan harus menyebut jenis fasilitas transportasi dan lokasi yang jelas: {raw}')
                node_key=key(normalized)
                canonical=normalized
                custom.append(canonical)
            if node_key in seen: raise ValueError('File berisi nama simpul duplikat setelah normalisasi.')
            seen.add(node_key)
            if entry.get('priority') is True: priorities.append(canonical)
            elif entry.get('priority') not in (False,None): raise ValueError('Status priority harus boolean.')
            aliases=entry.get('aliases') or []
            if not isinstance(aliases,list): raise ValueError('Daftar alias harus berupa array.')
            for raw_alias in aliases:
                alias_name=normalize_transport_node_name(raw_alias)
                if not alias_name or key(alias_name)==node_key: continue
                existing=imported_aliases.get(key(alias_name))
                if existing and key(existing)!=node_key: raise ValueError('Satu alias terhubung ke lebih dari satu simpul.')
                imported_aliases[alias_name]=canonical
        missing=[n for n in master if key(n) not in seen]
        if missing: raise ValueError('Import harus tetap memuat seluruh 92 simpul bawaan. Hilang: '+', '.join(missing[:5]))
        active=_active_node_names(master,custom)
        for alias_name,canonical_name in imported_aliases.items():
            existing=cfg.get('aliases',{}).get(alias_name)
            if existing and key(existing)!=key(canonical_name):
                raise ValueError('Alias impor bertentangan dengan pemetaan yang sudah tersimpan.')
        cfg['master_nodes']=master; cfg['nodes']=active; cfg['custom_nodes']=custom
        cfg['priority']=priorities; cfg['aliases'].update(imported_aliases)
        _save_node_config(cfg)
    return node_registry()


def export_cluster_node_registry():
    cfg=config()
    return {'schema':1,'registry_revision':str(cfg.get('registry_revision') or 'master-92-plus-custom-v1'),
            'change_id':int(cfg.get('registry_change_id') or 0),
            'master_nodes':list(cfg.get('master_nodes') or []),
            'custom_nodes':list(cfg.get('custom_nodes') or []),
            'nodes':list(dict.fromkeys(cfg.get('nodes') or [])),
            'archived_nodes':list(dict.fromkeys(cfg.get('archived_nodes') or [])),
            'priority':list(dict.fromkeys(cfg.get('priority') or [])),
            'critical':list(dict.fromkeys(cfg.get('critical') or [])),
            'aliases':dict(cfg.get('aliases') or {})}


def apply_cluster_node_registry(payload,*,coordinator_pc:str):
    if not isinstance(payload,dict) or payload.get('schema')!=1:
        raise ValueError('Snapshot master simpul tidak valid.')
    master_nodes=payload.get('master_nodes')
    custom_nodes=payload.get('custom_nodes') or []
    nodes=payload.get('nodes'); priority=payload.get('priority'); critical=payload.get('critical')
    aliases=payload.get('aliases'); change_id=payload.get('change_id')
    if (not isinstance(master_nodes,list) or not isinstance(nodes,list) or not isinstance(custom_nodes,list)
            or not isinstance(priority,list) or not isinstance(critical,list) or not isinstance(aliases,dict)
            or type(change_id) is not int or change_id<0):
        raise ValueError('Daftar simpul/prioritas coordinator tidak valid.')
    with _NODE_CONFIG_LOCK:
        cfg=config(); local_master=list(cfg.get('master_nodes') or _master_nodes_from_disk())
        if {key(x) for x in master_nodes}!={key(x) for x in local_master} or len(master_nodes)!=92:
            raise ValueError('Snapshot coordinator harus mempertahankan tepat 92 simpul bawaan yang sama.')
        clean_custom=[]; seen={key(x) for x in local_master}
        for raw in custom_nodes:
            normalized=_normalize_custom_node(raw,local_master); identity=key(normalized)
            if not normalized or identity in seen: raise ValueError('Simpul tambahan coordinator tidak valid/duplikat atau tidak menyebut jenis fasilitas transportasi.')
            clean_custom.append(normalized); seen.add(identity)
        expected=_active_node_names(local_master,clean_custom)
        if len(expected)>292 or {key(x) for x in expected}!={key(x) for x in nodes} or len(nodes)!=len(expected):
            raise ValueError('Snapshot coordinator berbeda dengan gabungan 92 simpul bawaan dan simpul tambahan.')
        by_key={key(x):x for x in expected}
        if any(not isinstance(x,str) or key(x) not in by_key for x in priority+critical):
            raise ValueError('Daftar prioritas coordinator berisi simpul di luar registry aktif.')
        if len({key(x) for x in priority})!=len(priority) or len({key(x) for x in critical})!=len(critical):
            raise ValueError('Daftar prioritas/critical coordinator berisi duplikasi.')
        checked_aliases={}
        for alias,canonical in aliases.items():
            if not isinstance(alias,str) or not isinstance(canonical,str) or key(canonical) not in by_key or key(alias)==key(canonical):
                raise ValueError('Alias coordinator tidak valid atau target tidak ada.')
            checked_aliases[alias]=by_key[key(canonical)]
        local_revision=int(cfg.get('registry_change_id') or 0)
        if cfg.get('registry_source_pc')==coordinator_pc and change_id<local_revision:
            return {'applied':False,'reason':'older_revision','change_id':local_revision}
        cfg['master_nodes']=local_master; cfg['custom_nodes']=clean_custom; cfg['nodes']=expected
        cfg['archived_nodes']=list(payload.get('archived_nodes') or [])
        cfg['priority']=[by_key[key(x)] for x in priority]
        cfg['critical']=[by_key[key(x)] for x in critical]
        cfg['aliases']=checked_aliases
        cfg['registry_revision']='master-92-plus-custom-v1'
        cfg['registry_change_id']=change_id; cfg['registry_source_pc']=coordinator_pc
        _save_node_config(cfg,bump_revision=False)
    return {'applied':True,'change_id':change_id,'priority_count':len(priority),
            'registered_nodes':len(expected),'master_node_count':92,'custom_node_count':len(clean_custom),
            'source_pc':coordinator_pc}

def lookup(cfg):
    """Return canonical base/custom rows and aliases resolving into the active registry."""
    names=[]; by_key={}
    for value in cfg.get('nodes') or []:
        identity=key(value)
        if identity and identity not in by_key:
            by_key[identity]=value
            names.append(value)
    result=dict(by_key)
    for alias, canonical in (cfg.get('aliases') or {}).items():
        target=by_key.get(key(canonical))
        if key(alias) and target:
            result[key(alias)]=target
    return names,result



def _search_phrase(value):
    raw=str(value or '').casefold().replace('&',' and ')
    return ' '.join(re.findall(r'[a-z0-9]+',raw))


def registered_nodes_in_text(text, cfg=None):
    """Match all master nodes in one compound title, ordered by first appearance."""
    cfg=cfg or config()
    names, _ = lookup(cfg)
    haystack=' '+_search_phrase(text)+' '
    found=[]
    for master_index, canonical in enumerate(names):
        variants=[canonical]
        variants.extend(alias for alias,target in (cfg.get('aliases') or {}).items() if key(target)==key(canonical))
        try:
            from .site_identity import points
            variants.extend(points(canonical))
        except Exception:
            pass
        positions=[]
        for variant in variants:
            phrase=_search_phrase(variant)
            if len(phrase)<5:
                continue
            position=haystack.find(' '+phrase+' ')
            if position >= 0:
                positions.append(position)
            if phrase.startswith('pelabuhan '):
                short=phrase[len('pelabuhan '):]
                position=haystack.find(' '+short+' ')
                if position >= 0: positions.append(position)
            if phrase.startswith('pel '):
                expanded=' pelabuhan '+phrase[len('pel '):]+' '
                position=haystack.find(expanded)
                if position >= 0: positions.append(position)
        if positions:
            found.append((min(positions), master_index, canonical))
    found.sort(key=lambda item:(item[0], item[1]))
    return [item[2] for item in found]



def _event_nodes(primary, contexts, cfg, aliases):
    values=[]
    direct=aliases.get(key(primary)) if primary else None
    if direct: values.append(direct)
    values.extend(registered_nodes_in_text(' '.join(str(v or '') for v in contexts),cfg))
    return list(dict.fromkeys(values))


def _video_source_link(video_row, meta):
    for field in ('webpage_url','original_url','source_url','watch_url','youtube_url','url'):
        value=str(meta.get(field) or '').strip()
        if value.startswith(('https://','http://')): return value
    video_id=str(meta.get('youtube_video_id') or meta.get('video_id') or meta.get('youtube_id') or '').strip()
    if video_id and re.fullmatch(r'[A-Za-z0-9_-]{6,20}',video_id):
        return 'https://www.youtube.com/watch?v='+video_id
    ident=video_row.get('id')
    return f'/api/videos/{int(ident)}/stream' if ident is not None else ''


def canonical_node_key(value, cfg=None):
    """Normalize aliases to the exact registered master node for queue fairness."""
    name=str(value or '').strip()
    if not name:
        return ''
    try:
        _, aliases=lookup(cfg or config())
        canonical=aliases.get(key(name))
        return key(canonical) if canonical else key(name)
    except Exception:
        return key(name)


def registered_node_key(value, cfg=None):
    """Return a canonical key only when the name belongs to the master registry."""
    name=str(value or '').strip()
    if not name:
        return ''
    try:
        _, aliases=lookup(cfg or config())
        canonical=aliases.get(key(name))
        return key(canonical) if canonical else ''
    except Exception:
        return ''

def registered_nodes_for_values(*values, cfg=None):
    """Return every canonical master node represented by one or more source fields.

    Video/project titles can name several transport nodes. Do not collapse such
    records to the first display name: all matched nodes participate in hourly
    cooldown and worker reservations.
    """
    cfg = cfg or config()
    names, aliases = lookup(cfg)
    found = []
    for value in values:
        raw = str(value or '').strip()
        if not raw:
            continue
        direct = aliases.get(key(raw))
        if direct and direct in names:
            found.append(direct)
        found.extend(registered_nodes_in_text(raw, cfg))
    seen = set()
    result = []
    for name in found:
        k = key(name)
        if k and k not in seen:
            seen.add(k)
            result.append(name)
    return result


def priority_rank_for_values(*values, cfg=None):
    """Return the best persisted priority rank across all source identity fields.

    Critical nodes rank first, then the operator's priority-list order. Nonpriority
    and unknown nodes receive 999. Aliases and compound titles resolve to the same
    canonical identity used by the monitoring dashboard.
    """
    cfg = cfg or config()
    critical = {key(n) for n in cfg.get('critical', []) if key(n)}
    priority_order = {key(n): index for index, n in enumerate(cfg.get('priority', [])) if key(n)}
    nodes = registered_nodes_for_values(*values, cfg=cfg)
    ranks = []
    for node in nodes:
        node_key = key(node)
        if node_key in critical:
            ranks.append(0)
        elif node_key in priority_order:
            ranks.append(priority_order[node_key] + 1)
    return min(ranks) if ranks else 999


def priority_sql_order_clause(json_column='payload_json', cfg=None):
    """Build a bounded SQLite ORDER BY expression for durable source-job queues.

    PostgreSQL/one-shot job payloads store the already-normalized physical node at
    ``report_metadata.location``; the Strategy inbox stores it at ``event.location``.
    The SQL expression is deliberately exact and parameterized. Python-side
    ``priority_rank_for_values`` remains the authority for compound titles and
    aliases when a job is first created.
    """
    if json_column not in {'payload', 'payload_json'}:
        raise ValueError('Unsupported priority payload column.')
    cfg = cfg or config()
    path = '$.event.location' if json_column == 'payload' else '$.report_metadata.location'
    location_expr = f"lower(trim(COALESCE(CASE WHEN json_valid({json_column}) THEN json_extract({json_column}, '{path}') END, '')))"
    clauses = []
    params = []

    def normalized_variants(value):
        result = []
        candidates = [value]
        # The inbox may retain an operator-entered alias even though the worker's
        # Python matcher resolves it to a canonical node. Include a small bounded
        # alias set in SQL so critical rows are not hidden behind the queue LIMIT.
        for alias, target in (cfg.get('aliases') or {}).items():
            if key(target) == key(value):
                candidates.append(alias)
                if len(candidates) >= 2:
                    break
        for candidate in candidates:
            try:
                normalized = normalize_transport_node_name(str(candidate or '')).strip().casefold()
            except Exception:
                normalized = str(candidate or '').strip().casefold()
            if normalized and normalized not in result:
                result.append(normalized)
        return result

    critical_nodes = list(cfg.get('critical') or [])
    critical_keys = {key(node) for node in critical_nodes}
    critical = [(rank, value) for rank, node in enumerate(critical_nodes)
                for value in normalized_variants(node)]
    priority = [(rank, value) for rank, node in enumerate(
                    [n for n in (cfg.get('priority') or []) if key(n) not in critical_keys], start=1)
                for value in normalized_variants(node)]
    for _rank, value in critical:
        clauses.append(f'WHEN {location_expr}=? THEN 0')
        params.append(value)
    for rank, value in priority:
        clauses.append(f'WHEN {location_expr}=? THEN {rank}')
        params.append(value)
    if not clauses:
        return '999', []
    return 'CASE ' + ' '.join(clauses) + ' ELSE 999 END', params


def event_dt(d,t,tz,default_tz):
    try:
        zone={'WIB':'Asia/Jakarta','WITA':'Asia/Makassar','WIT':'Asia/Jayapura'}.get(str(tz).upper(),tz or default_tz)
        raw_date=str(d or '').strip()
        raw_time=str(t or '').strip()
        # Source metadata may provide a complete ISO timestamp (published_at /
        # recorded_at) without a separate event_time. Do not append "TNone".
        if 'T' in raw_date or (len(raw_date)>10 and ' ' in raw_date):
            dt=datetime.fromisoformat(raw_date.replace('Z','+00:00'))
        else:
            if not raw_date or not raw_time:
                return None
            dt=datetime.fromisoformat(raw_date+'T'+raw_time.replace('.',':'))
        return dt.replace(tzinfo=ZoneInfo(zone)) if dt.tzinfo is None else dt
    except (ValueError,TypeError,KeyError): return None

def dashboard(day=None, now=None, year=None, month=None):
    cfg=config(); zone=ZoneInfo(cfg['timezone']); now=now or datetime.now(zone)
    now=now.replace(tzinfo=zone) if now.tzinfo is None else now.astimezone(zone)
    selected_year=None; selected_month=None
    if month is not None:
        if year is None or day is not None: raise ValueError("Bulan memerlukan tahun tanpa tanggal individual")
        try: selected_month=int(month)
        except (TypeError,ValueError): raise ValueError("Bulan harus 1–12")
        if not 1 <= selected_month <= 12: raise ValueError("Bulan harus 1–12")
    if year is not None:
        selected_year=validate_calendar_year(year)
        day=date(selected_year,selected_month or 1,1)
    else:
        day=validate_calendar_date(day if day else now.date())
    def in_period(stamp):
        return (stamp.year==selected_year and (selected_month is None or stamp.month==selected_month)) if selected_year is not None else (stamp.date() if isinstance(stamp,datetime) else stamp)==day
    names,aliases=lookup(cfg); priority={key(n) for n in cfg['priority']}; critical={key(n) for n in cfg.get('critical',[])}
    legacy_keys=set()
    rows={n:{'name':n,'priority':key(n) in priority,'critical':key(n) in critical,
             'legacy_retained':key(n) in legacy_keys,
             'hours':[0]*24,'exported_hours':[0]*24,'reported_hours':[0]*24,'links_by_hour':[[] for _ in range(24)],
             'reported_total':0,'reported_future_total':0,'total':0,'exported':0,'latest':None,'failures':0,
             'unknown_time':0,'discovered':0} for n in names}
    unknown=0; failures=[]; seen={}
    reported_hour_keys=set()
    active_live_nodes=set()
    active_live_starts=[]
    # One physical video may represent several monitoring nodes. Resolve every
    # explicit master/alias hit from location, filename, project metadata, and
    # canonical/raw title. Each matched node receives one slot for this source.
    # The operator sees one selected date at a time. Restrict the source-video
    # projection to that date (or month/year), rather than reading the full media
    # archive on every 30-second UI refresh. The indexed event_date columns keep
    # this bounded as the archive grows. Older records may store event identity on
    # location_groups, so retain that fallback in both SELECT and WHERE clauses.
    if selected_year is None:
        period_start=day.isoformat()
        period_end=(day+timedelta(days=1)).isoformat() if day < date.max else '10000-01-01'
    elif selected_month is not None:
        period_start=date(selected_year,selected_month,1).isoformat()
        next_month=(date(selected_year+1,1,1) if selected_year < 9999 else None) if selected_month==12 else date(selected_year,selected_month+1,1)
        period_end=next_month.isoformat() if next_month else '10000-01-01'
    else:
        period_start=date(selected_year,1,1).isoformat()
        period_end=date(selected_year+1,1,1).isoformat() if selected_year < 9999 else '10000-01-01'
    query = """SELECT v.id,v.path,v.filename,v.location_name,
      COALESCE(NULLIF(v.event_date,''),NULLIF(g.event_date,'')) AS event_date,
      COALESCE(NULLIF(v.event_time,''),NULLIF(g.event_time,'')) AS event_time,
      v.source_meta_json,v.metadata_json,p.name AS project_name,p.location_name AS project_location,
      EXISTS(SELECT 1 FROM final_videos f JOIN export_jobs e ON e.final_video_id=f.id WHERE f.source_video_id=v.id AND e.kind='final' AND e.status='done') exported,
      EXISTS(SELECT 1 FROM batch_items i WHERE i.video_id=v.id AND i.status IN ('failed','error')) failed,
      EXISTS(SELECT 1 FROM final_videos f JOIN export_jobs e ON e.final_video_id=f.id WHERE f.source_video_id=v.id AND e.kind='final' AND e.status='failed' AND NOT EXISTS(SELECT 1 FROM export_jobs e2 WHERE e2.final_video_id=f.id AND e2.id>e.id AND e2.kind='final')) export_failed
      FROM source_videos v
      LEFT JOIN location_groups g ON g.id=v.location_group_id
      LEFT JOIN projects p ON p.id=v.project_id
      WHERE ((v.event_date>=? AND v.event_date<?)
         OR ((v.event_date IS NULL OR v.event_date='') AND g.event_date>=? AND g.event_date<?))
      ORDER BY v.id"""
    for v in db.query(query,(period_start,period_end,period_start,period_end)):
        meta={}
        for k in ('metadata','source_meta'):
            try:
                x=v.get(k) or v.get(k+'_json') or {}
                x=json.loads(x) if isinstance(x,str) else x
                if isinstance(x,dict): meta.update(x)
            except (ValueError,TypeError):
                pass
        title_context=' '.join(str(meta.get(field) or '') for field in (
            'title','source_title_raw','canonical_title','original_title','project_name','node_name','node_names'
        ))
        title_context+=' '+str(v.get('filename') or '')+' '+str(v.get('project_name') or '')+' '+str(v.get('project_location') or '')
        node_names=_event_nodes(v.get('location_name'),[title_context],cfg,aliases)
        if not node_names:
            unknown+=1
            continue
        dt=event_dt(v.get('event_date'),v.get('event_time'),meta.get('timezone'),cfg['timezone'])
        if dt is None:
            raw_day=str(v.get('event_date') or '')[:10]
            try:
                unknown_day=date.fromisoformat(raw_day)
                if in_period(unknown_day):
                    for name in node_names: rows[name]['unknown_time']+=1
            except ValueError:
                pass
            continue
        dt=dt.astimezone(zone)
        base_ident=meta.get('youtube_video_id') or meta.get('video_id') or os.path.normcase(os.path.abspath(v.get('path') or str(v['id'])))
        link=_video_source_link(v,meta)
        for name in node_names:
            ident=(key(name),str(base_ident),dt.isoformat())
            prev=seen.get(ident)
            if prev:
                prev['exported']|=bool(v['exported'])
                prev['failed']|=bool(v['failed'] or v['export_failed'])
                if link and not prev.get('url'): prev['url']=link
                continue
            seen[ident]={'name':name,'dt':dt,'exported':bool(v['exported']),
                         'failed':bool(v['failed'] or v['export_failed']),
                         'url':link,'filename':str(v.get('filename') or v.get('path') or 'Video sumber')}
    for v in seen.values():
        r=rows[v['name']]; dt=v['dt']
        if dt<=now and (not r['latest'] or dt.isoformat()>r['latest']): r['latest']=dt.isoformat()
        reported_hour_keys.add((key(v['name']),dt.date().isoformat(),dt.hour))
        if not in_period(dt): continue
        r['hours'][dt.hour]+=1; r['total']+=1
        if v['exported']: r['exported_hours'][dt.hour]+=1; r['exported']+=1
        elif v['failed']: r['failures']+=1
        if v.get('url'):
            bucket=r['links_by_hour'][dt.hour]
            if not any(item.get('url')==v['url'] for item in bucket):
                bucket.append({'url':v['url'],'label':v.get('filename') or 'Video sumber'})
                del bucket[5:]
    # Discovery/download failures from existing persistent downloader history.
    from ..downloader.config import load_settings
    history=load_settings().history_dir
    for p in history.glob('*.json'):
        try:
            if p.stat().st_size>16*1024**2: continue
            batch=json.loads(p.read_text(encoding='utf8'))
            for j in batch.get('jobs',[]):
                if j.get('status')!='failed': continue
                m=j.get('metadata') or {}; name=aliases.get(key(m.get('location') or m.get('location_name') or m.get('node_name')))
                stamp=event_dt(m.get('event_date') or m.get('date'),m.get('event_time') or m.get('time'),m.get('timezone'),cfg['timezone'])
                if name and stamp and in_period(stamp.astimezone(zone)): failures.append({'node':name,'stage':'download','id':str(j.get('id'))})
        except (OSError,ValueError,TypeError): continue
    for f in failures: rows[f['node']]['failures']+=1
    # Discovery is distinct from registered/finished media. A newly discovered
    # video cannot be counted as an exported result; accepted source identity only.
    source_errors=[]; discovered=set()
    try:
        from ..api import routes_sources
        src=routes_sources._config()
        yt=src.get('youtube') or {}
        # Reuse only the existing accepted source-identity decision. No GIS,
        # coordinates, title inference, or additional discovery work is run.
        for video in yt.get('videos') or []:
            if not isinstance(video,dict) or not video.get('video_id'):
                continue
            meta=video.get('monitoring_metadata') or {}
            if not isinstance(meta,dict):
                meta={}
            identity=video.get('node_identity') or meta.get('node_identity') or {}
            if not isinstance(identity,dict):
                identity={}
            try:
                accepted=(identity.get('status')=='identified'
                          and float(identity.get('confidence') or 0)>=float(identity.get('threshold') or .85)
                          and not identity.get('ambiguous'))
            except (TypeError,ValueError):
                accepted=False
            node_name=(identity.get('node_name') or identity.get('canonical_node_name') or '') if accepted else ''
            source_title=(video.get('title') or meta.get('source_title_raw') or meta.get('canonical_title') or '')
            matched_names=_event_nodes(node_name,[source_title,meta.get('node_names'),meta.get('project_name')],cfg,aliases)
            if not matched_names:
                continue
            # A confirmed live stream is a valid report even while YouTube is
            # still building its replay and downloading must remain deferred.
            is_live=bool(
                video.get('is_live_now') or video.get('live_status') == 'is_live'
                or video.get('download_status') == 'live_in_progress_waiting_archive'
            )
            event_date=meta.get('event_date') or meta.get('recorded_at') or video.get('published_at')
            event_time=meta.get('event_time') or meta.get('recorded_time')
            dt=event_dt(event_date,event_time,meta.get('timezone'),cfg['timezone'])
            if not dt:
                continue
            dt=dt.astimezone(zone)
            rid=str(video['video_id'])
            source_url=str(video.get('webpage_url') or video.get('url') or f'https://www.youtube.com/watch?v={rid}')
            for name in matched_names:
                r=rows[name]
                if is_live:
                    active_live_nodes.add(key(name)); active_live_starts.append((key(name),dt))
                reported_hour_keys.add((key(name),dt.date().isoformat(),dt.hour))
                if dt<=now and (not r['latest'] or dt.isoformat()>r['latest']): r['latest']=dt.isoformat()
                if in_period(dt) and (name,rid) not in discovered:
                    r['discovered']+=1; discovered.add((name,rid))
                    bucket=r['links_by_hour'][dt.hour]
                    if not any(item.get('url')==source_url for item in bucket):
                        bucket.append({'url':source_url,'label':str(video.get('title') or 'YouTube video')[:180]})
                        del bucket[5:]
        for source in yt.get('sources',[]):
            # WhatsApp parser registers durable Streams/playlist containers with
            # the report's event identity. Count that report before its replay
            # has been downloaded into source_videos.
            report_meta=source.get("report_metadata") or {}
            if not isinstance(report_meta,dict):
                report_meta={}
            report_primary=(source.get("canonical_node_name") or source.get("node_master_name")
                            or source.get("location_label") or report_meta.get("location"))
            report_nodes=_event_nodes(report_primary,[report_meta.get('title'),report_meta.get('source_title_raw'),
                source.get('title'),source.get('label'),source.get('name')],cfg,aliases)
            report_dt=event_dt(
                report_meta.get("date") or source.get("report_date"),
                report_meta.get("time") or source.get("report_time"),
                report_meta.get("timezone") or source.get("report_timezone"),
                cfg['timezone'],
            )
            if report_nodes and report_dt:
                report_dt=report_dt.astimezone(zone)
                report_url=next((str(source.get(field) or report_meta.get(field) or '').strip()
                                 for field in ('webpage_url','source_url','video_url','original_url','youtube_url','url')
                                 if str(source.get(field) or report_meta.get(field) or '').strip().startswith(('https://','http://'))),'')
                for report_node in report_nodes:
                    reported_hour_keys.add((key(report_node),report_dt.date().isoformat(),report_dt.hour))
                    if in_period(report_dt) and report_url:
                        bucket=rows[report_node]['links_by_hour'][report_dt.hour]
                        if not any(item.get('url')==report_url for item in bucket):
                            bucket.append({'url':report_url,'label':str(source.get('title') or report_meta.get('title') or 'Tautan laporan sumber')[:180]})
                            del bucket[5:]
            if source.get("enabled") and source.get("last_error"):
                for name in report_nodes:
                    source_errors.append({'node':name,'stage':'source_discovery','source_id':str(source.get('source_id'))})

        # Single-video WhatsApp report intake is persisted separately from the
        # public source inventory. Reconcile report metadata on every cycle so
        # a queued report is not mislabeled as missing while discovery runs.
        try:
            report_jobs=routes_sources._report_video_jobs()
            job_rows=report_jobs.values() if isinstance(report_jobs,dict) else (report_jobs or [])
            for job in job_rows:
                if not isinstance(job,dict):
                    continue
                report_meta=job.get("report_metadata") or {}
                if not isinstance(report_meta,dict):
                    report_meta={}
                report_primary=report_meta.get("location") or job.get("location_label")
                report_nodes=_event_nodes(report_primary,[report_meta.get('title'),report_meta.get('source_title_raw'),
                    job.get('title'),job.get('filename'),job.get('raw_text')],cfg,aliases)
                stamp=event_dt(
                    report_meta.get("date") or job.get("report_date"),
                    report_meta.get("time") or job.get("report_time"),
                    report_meta.get("timezone") or job.get("report_timezone"),
                    cfg['timezone'],
                )
                if report_nodes and stamp:
                    stamp=stamp.astimezone(zone)
                    report_url=next((str(job.get(field) or report_meta.get(field) or '').strip()
                                     for field in ('webpage_url','source_url','video_url','original_url','youtube_url','url')
                                     if str(job.get(field) or report_meta.get(field) or '').strip().startswith(('https://','http://'))),'')
                    for name in report_nodes:
                        reported_hour_keys.add((key(name),stamp.date().isoformat(),stamp.hour))
                        if in_period(stamp) and report_url:
                            bucket=rows[name]['links_by_hour'][stamp.hour]
                            if not any(item.get('url')==report_url for item in bucket):
                                bucket.append({'url':report_url,'label':str(job.get('title') or job.get('filename') or 'Laporan video WhatsApp')[:180]})
                                del bucket[5:]
                job_status=str(job.get("status") or "").lower()
                if job_status == "failed":
                    for name in report_nodes:
                        source_errors.append({"node":name,"stage":"whatsapp_report_intake",
                                              "job_id":str(job.get("job_id") or "")})
                elif job_status == "pending_identity_review":
                    for name in report_nodes:
                        source_errors.append({"node":name,"stage":"whatsapp_identity_review",
                                              "job_id":str(job.get("job_id") or "")})
        except Exception:
            pass
    except Exception: pass
    # PostgreSQL Strategi is mirrored into this local SQLite inbox by its own
    # 60-second reader. Project that durable mirror into hourly report coverage
    # without making each dashboard refresh depend on a live PostgreSQL socket.
    # A PostgreSQL-origin report is still only a report: it must not be labelled
    # as a local source file until the downloader materializes it in source_videos.
    try:
        strategy_rows = db.query("""SELECT source_id,video_id,event_date,event_time,timezone,
            location_normalized,location_raw,title,link_live,deleted
            FROM uaip_strategy_source_records WHERE COALESCE(deleted,0)=0
              AND event_date IS NOT NULL AND event_date!=''
              AND event_date>=? AND event_date<?""", (period_start, period_end))
        for record in strategy_rows:
            location = str(record.get('location_normalized') or record.get('location_raw') or '').strip()
            report_nodes = _event_nodes(location, [record.get('title')], cfg, aliases)
            stamp = event_dt(record.get('event_date'), record.get('event_time'),
                             record.get('timezone'), cfg['timezone'])
            if not report_nodes or not stamp:
                continue
            stamp = stamp.astimezone(zone)
            report_url = str(record.get('link_live') or '').strip()
            video_id = str(record.get('video_id') or '').strip()
            if not report_url and re.fullmatch(r'[A-Za-z0-9_-]{6,20}', video_id):
                report_url = 'https://www.youtube.com/watch?v=' + video_id
            for report_node in report_nodes:
                reported_hour_keys.add((key(report_node), stamp.date().isoformat(), stamp.hour))
                if stamp <= now and (not rows[report_node]['latest'] or stamp.isoformat() > rows[report_node]['latest']):
                    rows[report_node]['latest'] = stamp.isoformat()
                if in_period(stamp) and report_url:
                    bucket = rows[report_node]['links_by_hour'][stamp.hour]
                    if not any(item.get('url') == report_url for item in bucket):
                        bucket.append({'url': report_url,
                                       'label': str(record.get('title') or 'Laporan PostgreSQL Strategi')[:180]})
                        del bucket[5:]
    except Exception:
        # The Strategy schema may not have been created yet or its optional
        # source reader may be disconnected. Local monitoring remains available.
        log.debug('Mirror laporan PostgreSQL belum tersedia; monitoring lokal tetap berjalan.', exc_info=True)
    alerts=[]
    hourly_monitoring={"enabled":False,"grace_minutes":int(cfg.get("hourly_grace_minutes",20)),
                       "checked_hour":None,"missing_nodes":[],"active_live_nodes":0}
    if selected_year is None and day==now.date():
        for r in rows.values():
            latest=datetime.fromisoformat(r['latest']) if r['latest'] else None
            if (r['priority'] or r['critical']) and ((latest is None and now.hour*60+now.minute>=int(cfg['grace_minutes'])) or (latest is not None and now-latest>timedelta(hours=float(cfg['stale_hours'])))): alerts.append({'node':r['name'],'type':'no_recent_video'})
            for source_error in source_errors:
                if source_error['node'] != r['name']:
                    continue
                stage=source_error.get('stage')
                if stage == 'whatsapp_report_intake':
                    alerts.append({'node':r['name'],'type':'report_intake_failure','stage':stage})
                elif stage == 'whatsapp_identity_review':
                    alerts.append({'node':r['name'],'type':'report_identity_review','stage':stage})
                else:
                    alerts.append({'node':r['name'],'type':'source_discovery_failure','stage':stage})
            if r['failures']: alerts.append({'node':r['name'],'type':'pipeline_failure','count':r['failures']})

        grace=max(5,min(60,int(cfg.get("hourly_grace_minutes",20))))
        # Check the last fully completed clock-hour only after its grace period.
        # Example: at 12:20 WIB, evaluate the 11:00–12:00 WIB reporting window.
        if now.minute>=grace:
            window_end=now.replace(minute=0,second=0,microsecond=0)
            window_start=window_end-timedelta(hours=1)
            eligible_nodes=names if cfg.get("hourly_monitor_all_nodes",True) else [
                n for n in names if key(n) in priority or key(n) in critical
            ]
            missing=[]
            for name in eligible_nodes:
                identity=(key(name),window_start.date().isoformat(),window_start.hour)
                # A live broadcast that started before the completed window and
                # is still active now spans that hour even if its start timestamp
                # belongs to an earlier hour.
                live_covers_window=any(
                    node_key==key(name) and live_start<window_end
                    for node_key,live_start in active_live_starts
                )
                if identity in reported_hour_keys or live_covers_window:
                    continue
                missing.append(name)
                alerts.append({
                    "node":name,"type":"hourly_missing_video",
                    "event_date":window_start.date().isoformat(),
                    "hour":window_start.hour,
                    "window_start":window_start.isoformat(timespec="minutes"),
                    "window_end":window_end.isoformat(timespec="minutes"),
                    "due_at":(window_end+timedelta(minutes=grace)).isoformat(timespec="minutes"),
                    "grace_minutes":grace,
                })
            hourly_monitoring={"enabled":True,"grace_minutes":grace,
                               "checked_hour":window_start.strftime("%Y-%m-%d %H:00"),
                               "window_start":window_start.isoformat(timespec="minutes"),
                               "window_end":window_end.isoformat(timespec="minutes"),
                               "missing_nodes":missing,"active_live_nodes":len(active_live_nodes),
                               "monitored_nodes":len(eligible_nodes)}
    # The compact operator table measures report/capture coverage, not completed
    # analyses or exports. One canonical node-hour is one expected video slot; a
    # matching DB row, accepted YouTube item, WhatsApp report, or live report marks
    # that slot once. This avoids inflating totals when the same report is later
    # materialized as a local source_videos row.
    available_dates={now.date().isoformat()} if MIN_DATE <= now.date() <= MAX_DATE else set()
    # Keep the date dropdown populated independently of the currently selected
    # day; this lightweight indexed distinct-date query avoids restoring a full
    # source_videos scan just to build the selector.
    try:
        date_rows=db.query("""SELECT DISTINCT substr(event_day,1,10) AS event_day FROM (
                SELECT v.event_date AS event_day FROM source_videos v WHERE v.event_date IS NOT NULL AND v.event_date!=''
                UNION ALL
                SELECT g.event_date AS event_day FROM location_groups g
                WHERE g.event_date IS NOT NULL AND g.event_date!=''
                  AND NOT EXISTS (SELECT 1 FROM source_videos v2 WHERE v2.location_group_id=g.id
                                  AND v2.event_date IS NOT NULL AND v2.event_date!='')
            ) WHERE event_day IS NOT NULL AND length(event_day)>=10
              AND substr(event_day,1,10)>=? AND substr(event_day,1,10)<=?
              ORDER BY event_day DESC LIMIT 5000""",(MIN_DATE.isoformat(),MAX_DATE.isoformat()))
        for date_row in date_rows:
            value=str(date_row.get('event_day') or '')[:10]
            try: available_dates.add(validate_calendar_date(value).isoformat())
            except ValueError: pass
    except Exception:
        log.debug('Tanggal arsip tidak dapat dimuat untuk dropdown monitoring.',exc_info=True)
    # Keep the local calendar responsive and self-contained. The 92 canonical
    # monitoring nodes are loaded from config/monitoring_nodes.json above; an
    # optional PostgreSQL connection must not gate the node list or date view.
    row_by_key={key(name): name for name in rows}
    for node_name, event_day, event_hour in reported_hour_keys:
        try:
            event_day_obj=date.fromisoformat(str(event_day))
        except (TypeError,ValueError):
            continue
        if MIN_DATE <= event_day_obj <= MAX_DATE:
            available_dates.add(event_day_obj.isoformat())
        canonical=row_by_key.get(node_name)
        if canonical and in_period(event_day_obj):
            rows[canonical]['reported_hours'][int(event_hour)]+=1
            rows[canonical]['reported_total']+=1
            if event_day_obj>now.date():
                rows[canonical]['reported_future_total']+=1
    registered_nodes=len(rows)
    operational_max=min(24,registered_nodes)
    operational_min=min(20,operational_max)
    return {'date':day.isoformat() if selected_year is None else None,'year':selected_year,'month':selected_month,'period':'month' if selected_month is not None else 'year' if selected_year is not None else 'day','available_years':sorted({int(value[:4]) for value in available_dates if len(value)>=4 and value[:4].isdigit() and 2000<=int(value[:4])<=2050} | ({now.year} if 2000<=now.year<=2050 else set())),'available_dates':sorted(available_dates,reverse=True),'timezone':cfg['timezone'],'rows':list(rows.values()),'alerts':alerts,'hourly_monitoring':hourly_monitoring,'unknown_location_rows':unknown,'download_failures':failures,'source_errors':source_errors,'semantics':'reported_hours is a deduplicated node-calendar-date-hour coverage projection across registered source_videos, accepted YouTube identities, WhatsApp report intake and active-live coverage. Each canonical node-hour contributes at most one to avoid double counting after report-to-download materialization. hours remains source_videos inventory; exported_hours remains completed final export. Missing/unknown timestamps are excluded.','targets':{'trimmer_analysis_nodes_hour_min':operational_min,'trimmer_analysis_nodes_hour_max':operational_max,'registered_master_nodes':registered_nodes,'archived_nodes':len(cfg.get('archived_nodes',[])),'requested_upper_bound':24,'deep_analysis_nodes_per_2_to_6_hours':[20,operational_max]}}


def throughput(now=None):
    """Rolling 60-minute throughput by canonical, registered transport node.

    The production target is one successful video per unique node per hour, with
    24 distinct nodes as the default cluster target. Analysis completion and final
    export remain separate metrics; no inference/QA quality setting is reduced.
    """
    global _THROUGHPUT_CACHE, _THROUGHPUT_CACHE_AT, _THROUGHPUT_CACHE_KEY
    cache_key=str(paths.database)
    if now is None:
        cached_at=time.monotonic()
        with _THROUGHPUT_LOCK:
            if (_THROUGHPUT_CACHE is not None and _THROUGHPUT_CACHE_KEY==cache_key
                    and cached_at-_THROUGHPUT_CACHE_AT < _THROUGHPUT_TTL_SECONDS):
                return copy.deepcopy(_THROUGHPUT_CACHE)
    cfg=config()
    zone=ZoneInfo(cfg.get('timezone') or 'Asia/Jakarta')
    local_now=datetime.now(zone) if now is None else (now.replace(tzinfo=zone) if now.tzinfo is None else now.astimezone(zone))
    # analysis_jobs/export_jobs timestamps are written by db.now_iso() as
    # system-local naive ISO strings; compare in that same clock domain.
    db_now=datetime.now() if now is None else (now.astimezone().replace(tzinfo=None) if now.tzinfo is not None else now)
    cutoff=(db_now-timedelta(minutes=60)).isoformat(timespec='seconds')
    try:
        ingested_rows=db.query("""SELECT DISTINCT v.location_name,v.source_origin,
                p.name AS project_name,p.location_name AS project_location
            FROM source_videos v JOIN projects p ON p.id=v.project_id
            WHERE v.uploaded_at>=?""",(cutoff,))
    except Exception:
        ingested_rows=[]
    try:
        downloaded_rows=db.query("""SELECT DISTINCT v.location_name,v.source_origin,
                p.name AS project_name,p.location_name AS project_location
            FROM source_videos v JOIN projects p ON p.id=v.project_id
            WHERE v.uploaded_at>=? AND lower(COALESCE(v.source_origin,'')) NOT IN ('upload','path','')""",(cutoff,))
    except Exception:
        downloaded_rows=[]
    try:
        analysed_rows=db.query("""SELECT DISTINCT v.location_name,p.name AS project_name,p.location_name AS project_location
            FROM analysis_jobs a JOIN source_videos v ON v.id=a.video_id
            JOIN projects p ON p.id=v.project_id
            WHERE a.status='done' AND a.finished_at>=?""",(cutoff,))
    except Exception:
        analysed_rows=[]
    try:
        exported_rows=db.query("""SELECT DISTINCT f.location_name,p.name AS project_name,p.location_name AS project_location
            FROM export_jobs e JOIN final_videos f ON f.id=e.final_video_id
            JOIN projects p ON p.id=f.project_id
            WHERE e.status='done' AND e.kind='final' AND e.finished_at>=?""",(cutoff,))
    except Exception:
        exported_rows=[]
    try:
        from . import multipc
        allow=multipc.allows
    except Exception:
        allow=lambda *args: True
    registered,aliases=lookup(cfg)
    def _unique_registered(rows):
        nodes={}
        for row in rows:
            name=(row.get('location_name') or row.get('project_location') or row.get('project_name') or '').strip()
            if not name or not allow(name,row.get('project_name'),row.get('project_location')):
                continue
            canonical_name=aliases.get(key(name))
            if not canonical_name:
                continue
            ident=key(canonical_name)
            if ident:
                nodes.setdefault(ident,canonical_name)
        return nodes
    ingested=_unique_registered(ingested_rows)
    downloaded=_unique_registered(downloaded_rows)
    analysed=_unique_registered(analysed_rows)
    exported=_unique_registered(exported_rows)
    count=len(analysed); registered_count=len(registered)
    # The requested target is always 24. If fewer than 24 nodes are registered,
    # report the gap instead of silently lowering the success target.
    target_max=24
    # 20 is the operational warning threshold; it is not the success target.
    target_min=20
    result={'window_minutes':60,'unique_nodes_processed':count,
            'unique_nodes_ingested':len(ingested),'unique_nodes_downloaded':len(downloaded),
            'unique_nodes_analysed':count,'unique_nodes_exported':len(exported),
            'registered_master_nodes':registered_count,
            'minimum_target_nodes':target_min,'target_nodes':target_max,
            'max_possible_nodes':min(24,registered_count),'requested_upper_bound':24,
            'remaining_to_target':max(0,target_max-count),
            'minimum_target_reached':bool(target_min and count>=target_min),'target_reached':bool(target_max and count>=target_max),
            'target_reachable':bool(target_min and registered_count>=target_min),
            'target_note':('Target tetap 24 simpul unik per jam; target belum dapat dicapai sampai master memuat 24 simpul canonical.' if registered_count<24 else 'Target operasional tepat 24 simpul unik per jam.'),
            'ingest_basis':'distinct registered canonical transport nodes with source_videos.uploaded_at in the last 60 minutes; includes manual and automated source registration',
            'download_basis':'distinct registered canonical transport nodes with non-manual source_origin and source_videos.uploaded_at in the last 60 minutes; source_origin upload/path excluded',
            'basis':'distinct registered canonical transport nodes with analysis_jobs.status=done in the last 60 minutes (1 hour); aliases are merged; unknown locations excluded',
            'export_basis':'distinct registered canonical transport nodes with final export_jobs.status=done in the last 60 minutes (1 hour)',
            'timezone':cfg.get('timezone') or 'Asia/Jakarta','measured_at':local_now.isoformat(timespec='seconds')}
    if now is None:
        with _THROUGHPUT_LOCK:
            _THROUGHPUT_CACHE=copy.deepcopy(result)
            _THROUGHPUT_CACHE_AT=time.monotonic()
            _THROUGHPUT_CACHE_KEY=cache_key
    return result

def csv_report(result, field='hours'):
    out=io.StringIO(); w=csv.writer(out); w.writerow(['Lokasi Pantau Drone','Total']+[f'{h:02d}-{h+1:02d}' for h in range(24)])
    for r in result['rows']:
        name=r['name']; name="'"+name if name.lstrip().startswith(('=','+','-','@')) else name
        w.writerow([name,sum(r[field]),*r[field]])
    return out.getvalue()

def _loop():
    while not _STOP.is_set():
        try:
            from .telegram_alerts import reconcile
            from .multipc import owned_monitoring
            reconcile(owned_monitoring(dashboard()))
        except Exception: log.warning('Monitoring cycle deferred',exc_info=True)
        finally: db.close_thread_conn()
        _STOP.wait(300)

def start_worker():
    global _THREAD
    if _THREAD and _THREAD.is_alive(): return
    _STOP.clear(); _THREAD=threading.Thread(target=_loop,name='monitoring-dashboard',daemon=True); _THREAD.start()

def stop_worker(): _STOP.set()
