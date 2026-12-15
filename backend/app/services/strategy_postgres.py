"""Read-only Strategi import. Bounded rolling date scan, local durable inbox.
No credentials in SQLite, snapshots, API output or logs. One coordinator reader.
"""
from __future__ import annotations
import base64, hashlib, json, os, re, threading, time, uuid, logging, sqlite3, ipaddress
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit, parse_qs
from ..core.config import paths
from ..core.calendar_bounds import validate_calendar_date
from ..database import db

_LOG=logging.getLogger(__name__)
_LOCK=threading.Lock(); _STOP=threading.Event(); _WAKE=threading.Event(); _THREAD=None
_STATE={}; _NEXT=0; _FAILURES=0; _DB_HEALTH_CACHE={}; _DB_HEALTH_AT=0.0
_EVENT_DATE_CACHE=[]; _EVENT_DATE_CACHE_AT=0.0
_SCHEMA_CACHE_LOCK=threading.RLock(); _SCHEMA_CACHE={}; _SCHEMA_CACHE_TTL_SECONDS=1800.0
POLL_INTERVAL_SECONDS=60  # bounded read-only delta discovery every minute
FULL_RECONCILE_SECONDS=86400
FALLBACK_RECONCILE_SECONDS=300
DELTA_OVERLAP_SECONDS=120
# Application defaults for the Strategi read-only source. The password is
# intentionally never embedded in source, UI defaults, environment examples or logs.
DEFAULT_CONFIG = {
    "host": "192.168.59.128",
    "port": 5432,
    "database": "strategidb",
    "username": "nusantarahub",
    "sslmode": "require",
    "allow_unencrypted": False,
    "interval": POLL_INTERVAL_SECONDS,
    "days": 7,
    "future_days": 7,  # also discover scheduled events up to seven days ahead
    "date_from": "",
    "date_to": "",
    "enabled": False,
    "rights_confirmed": False,
}
MASTER_REFRESH_SECONDS=1200  # facility master is refreshed every 20 minutes
MAX_HISTORICAL_DAYS=366
PAGE_LIMIT=500
MAX_PAGES_PER_SYNC=2
LOCAL_IMPORT_CHUNK_SIZE=250
VIDEO_ID=re.compile(r'[A-Za-z0-9_-]{11}\Z')
MASTER_SQL='SELECT id, nama_lokasi, latitude, longitude FROM public.mst_lokasi_livestreaming ORDER BY id LIMIT 1001'
VIDEO_SQL='''SELECT s.id, s.tanggal, s.jam, s.waktu, s.upt, s.link_live, s.lokasi,
 s.video_id, left(s.video_title,500) AS video_title, s.video_channel_id,
 s.video_status_live, left(s.kondisi_cuaca,500) AS kondisi_cuaca,
 left(s.kondisi_lalu_lintas,200) AS kondisi_lalu_lintas,
 left(s.rekayasa_lalu_lintas,500) AS rekayasa_lalu_lintas,
 s.id_lokasi_livestreaming, s.deleted_at, l.nama_lokasi,
 to_jsonb(s) AS source_record, to_jsonb(l) AS location_record
 FROM public.mst_live_streaming s LEFT JOIN public.mst_lokasi_livestreaming l
 ON s.id_lokasi_livestreaming=l.id
 WHERE s.tanggal >= %s AND s.tanggal < %s'''
# Discover the actual public schema instead of assuming every deployment uses
# the same optional Indonesian column labels. Required identity/date fields are
# validated; traffic/weather/title fields are selected from known aliases.
SCHEMA_SQL = """SELECT table_name, column_name, data_type, udt_name
FROM information_schema.columns
WHERE table_schema='public' AND table_name IN ('mst_live_streaming','mst_lokasi_livestreaming')
ORDER BY table_name, ordinal_position"""

def _qident(value):
    return '"' + str(value).replace('"', '""') + '"'

def _discover_schema(con):
    # psycopg connections perform live information_schema discovery. Lightweight
    # adapters/mocks retain the exact supplied institutional DDL contract.
    if not con.__class__.__module__.startswith('psycopg'):
        return {'columns': {'mst_live_streaming': [], 'mst_lokasi_livestreaming': []},
                'column_types': {'mst_live_streaming': {}, 'mst_lokasi_livestreaming': {}},
                'indexed_columns': set(),
                'index_health': {'updated_at_index': False, 'created_at_index': False, 'event_date_index': False},
                'mapping': {'id':'id','tanggal':'tanggal','jam':'jam','waktu':'waktu','upt':'upt',
                    'link_live':'link_live','lokasi':'lokasi','video_id':'video_id','video_title':'video_title',
                    'video_channel_id':'video_channel_id','video_status_live':'video_status_live',
                    'kondisi_cuaca':'kondisi_cuaca','kondisi_lalu_lintas':'kondisi_lalu_lintas',
                    'rekayasa_lalu_lintas':'rekayasa_lalu_lintas','id_lokasi_livestreaming':'id_lokasi_livestreaming',
                    'time_zone':'time_zone','category':'category','description':'description',
                    'person_in_charge':'person_in_charge','created_at':'created_at','updated_at':'updated_at',
                    'eselon_terkait':'eselon_terkait','id_akun_livestreaming':'id_akun_livestreaming',
                    'video_description':'video_description','video_published_at':'video_published_at',
                    'video_streaming_schedule':'video_streaming_schedule','is_download':'is_download',
                    'file_upload':'file_upload','deleted_at':'deleted_at',
                    'master_id':'id','master_name':'nama_lokasi','latitude':'latitude','longitude':'longitude'},
                'master_sql': MASTER_SQL, 'video_sql': VIDEO_SQL, 'master_ready': True, 'discovered': False}
    rows=con.execute(SCHEMA_SQL).fetchall()
    index_defs=[]
    try:
        index_rows=con.execute("SELECT indexdef FROM pg_indexes WHERE schemaname='public' AND tablename='mst_live_streaming'").fetchall()
        index_defs=[str(row.get('indexdef') or '') for row in index_rows]
    except Exception:
        index_defs=[]
    indexed_columns=set()
    for definition in index_defs:
        match=re.search(r'USING\s+\w+\s*\(([^)]*)\)',definition,re.I)
        indexed_part=match.group(1) if match else definition
        for column in ('updated_at','created_at','tanggal','id'):
            if re.search(rf'(?<![A-Za-z0-9_]){re.escape(column)}(?![A-Za-z0-9_])',indexed_part,re.I):
                indexed_columns.add(column.lower())
    columns={'mst_live_streaming':[], 'mst_lokasi_livestreaming':[]}
    column_types={'mst_live_streaming':{}, 'mst_lokasi_livestreaming':{}}
    for row in rows:
        table=str(row.get('table_name') or '')
        column=str(row.get('column_name') or '')
        if table in columns and column:
            columns[table].append(column)
            column_types[table][column]=str(row.get('data_type') or row.get('udt_name') or '').lower()
    def choose(table, aliases, required=False):
        lookup={x.casefold():x for x in columns[table]}
        found=next((lookup[a.casefold()] for a in aliases if a.casefold() in lookup),None)
        if required and not found:
            raise StrategyConfigError('schema_contract_invalid',
                f"Kolom wajib tidak ditemukan pada public.{table}: salah satu dari {', '.join(aliases)}")
        return found
    v='mst_live_streaming'; l='mst_lokasi_livestreaming'
    mapping={
        'id':choose(v,('id',),True), 'tanggal':choose(v,('tanggal','event_date','tanggal_pemantauan'),True),
        'jam':choose(v,('jam','event_time','waktu_mulai','jam_pemantauan')),
        'waktu':choose(v,('waktu','event_timestamp','event_datetime','recorded_at','tanggal_waktu','timestamp_event')),
        'upt':choose(v,('upt','nama_upt','unit_pelaksana_teknis')),
        'link_live':choose(v,('link_live','live_url','url_live','link_video','url_video')),
        'lokasi':choose(v,('lokasi','nama_lokasi','lokasi_nama','nama_simpul','location_name')),
        'video_id':choose(v,('video_id','youtube_video_id','youtube_id','id_video_youtube')),
        'video_title':choose(v,('video_title','judul_video','title','judul')),
        'video_channel_id':choose(v,('video_channel_id','channel_id','id_channel')),
        'video_status_live':choose(v,('video_status_live','status_live','live_status','status_video')),
        'kondisi_cuaca':choose(v,('kondisi_cuaca','cuaca','weather_condition','weather')),
        'kondisi_lalu_lintas':choose(v,('kondisi_lalu_lintas','kondisi_lalin','kondisi_traffic','traffic_condition','traffic','status_lalu_lintas','keterangan_lalu_lintas','kondisi_arus_lalu_lintas')),
        'rekayasa_lalu_lintas':choose(v,('rekayasa_lalu_lintas','rekayasa_lalin','traffic_management','traffic_engineering')),
        'id_lokasi_livestreaming':choose(v,('id_lokasi_livestreaming','lokasi_livestreaming_id','mst_lokasi_livestreaming_id','lokasi_id','location_id','mst_lokasi_id','location_master_id')),
        'time_zone':choose(v,('time_zone','timezone','zona_waktu','utc_offset')),
        'category':choose(v,('category','kategori')),
        'description':choose(v,('description','deskripsi')),
        'person_in_charge':choose(v,('person_in_charge','pic','penanggung_jawab')),
        'created_at':choose(v,('created_at','created_on')),
        'updated_at':choose(v,('updated_at','updated_on')),
        'eselon_terkait':choose(v,('eselon_terkait','eselon')),
        'id_akun_livestreaming':choose(v,('id_akun_livestreaming','akun_livestreaming_id','account_id')),
        'video_description':choose(v,('video_description','deskripsi_video')),
        'video_published_at':choose(v,('video_published_at','published_at')),
        'video_streaming_schedule':choose(v,('video_streaming_schedule','streaming_schedule','jadwal_streaming')),
        'is_download':choose(v,('is_download','downloaded','sudah_diunduh')),
        'file_upload':choose(v,('file_upload','uploaded_file')),
        'deleted_at':choose(v,('deleted_at','deleted_on','tanggal_hapus')),
    }
    mapping['master_id']=choose(l,('id',),False)
    mapping['master_name']=choose(l,('nama_lokasi','lokasi','nama_simpul','location_name'),False)
    mapping['latitude']=choose(l,('latitude','lat','lintang'),False)
    mapping['longitude']=choose(l,('longitude','lon','lng','bujur'),False)
    mapping['master_category']=choose(l,('kategori','category','jenis_lokasi'),False)
    mapping['master_order']=choose(l,('order_simpul','urutan','sort_order'),False)
    mapping['master_created_at']=choose(l,('created_at','created_on'),False)
    mapping['master_created_by']=choose(l,('created_by','creator_id'),False)
    mapping['master_updated_at']=choose(l,('updated_at','updated_on'),False)
    mapping['master_updated_by']=choose(l,('updated_by','updater_id'),False)
    # Name resolution and coordinate master import are separate capabilities.
    # A deployment without coordinates must still join its location name by ID;
    # otherwise valid source rows become invalid_identity just because GIS fields
    # are absent from the institutional master table.
    location_join_ready=bool(mapping['master_id'] and mapping['master_name'] and mapping['id_lokasi_livestreaming'])
    master_ready=all(mapping[k] for k in ('master_id','master_name','latitude','longitude'))
    def expr(alias, col, out, cast=None):
        if not col:return f'NULL AS {_qident(out)}'
        value=f'{alias}.{_qident(col)}'
        if cast:value=f'left(({value})::text,{cast})'
        return f'{value} AS {_qident(out)}'
    master_sql=None
    if master_ready:
        master_select=[f'l.{_qident(mapping["master_id"])} AS id',
                       f'l.{_qident(mapping["master_name"])} AS nama_lokasi',
                       f'l.{_qident(mapping["latitude"])} AS latitude',
                       f'l.{_qident(mapping["longitude"])} AS longitude']
        for key,out in (('master_category','kategori'),('master_order','order_simpul'),
                        ('master_created_at','created_at'),('master_created_by','created_by'),
                        ('master_updated_at','updated_at'),('master_updated_by','updated_by')):
            col=mapping.get(key)
            master_select.append(f'l.{_qident(col)} AS {_qident(out)}' if col else f'NULL AS {_qident(out)}')
        master_select.append('to_jsonb(l) AS source_record')
        master_sql=(f'SELECT {", ".join(master_select)} '
                    f'FROM public.{_qident(l)} l ORDER BY l.{_qident(mapping["master_id"])} LIMIT 1001')
    select=[f's.{_qident(mapping["id"])} AS id',f's.{_qident(mapping["tanggal"])} AS tanggal']
    for key,limit in (('jam',None),('waktu',None),('upt',128),('link_live',2000),('lokasi',200),('video_id',64),('video_title',500),('video_channel_id',128),('video_status_live',128),('kondisi_cuaca',500),('kondisi_lalu_lintas',200),('rekayasa_lalu_lintas',500),('id_lokasi_livestreaming',None),('time_zone',None),('category',None),('description',2000),('person_in_charge',255),('created_at',None),('updated_at',None),('eselon_terkait',255),('id_akun_livestreaming',None),('video_description',4000),('video_published_at',None),('video_streaming_schedule',None),('is_download',None),('file_upload',2000),('deleted_at',None)):
        select.append(expr('s',mapping[key],key,limit))
    join=''; location_select="NULL AS nama_lokasi, '{}'::jsonb AS location_record"
    if location_join_ready:
        join=(f' LEFT JOIN public.{_qident(l)} l ON s.{_qident(mapping["id_lokasi_livestreaming"])} = l.{_qident(mapping["master_id"])}')
        location_select=f'l.{_qident(mapping["master_name"])} AS nama_lokasi, to_jsonb(l) AS location_record'
    video_sql=(f'SELECT {", ".join(select)}, {location_select}, to_jsonb(s) AS source_record '
               f'FROM public.{_qident(v)} s{join} WHERE s.{_qident(mapping["tanggal"])} >= %s '
               f'AND s.{_qident(mapping["tanggal"])} < %s')
    index_health={
        'updated_at_index':bool(mapping.get('updated_at') and str(mapping.get('updated_at')).lower() in indexed_columns),
        'created_at_index':bool(mapping.get('created_at') and str(mapping.get('created_at')).lower() in indexed_columns),
        'event_date_index':bool(mapping.get('tanggal') and str(mapping.get('tanggal')).lower() in indexed_columns),
        'definitions':index_defs[:12],
    }
    return {'columns':columns,'column_types':column_types,'indexed_columns':indexed_columns,
            'index_health':index_health,'mapping':mapping,'master_sql':master_sql,
            'video_sql':video_sql,'master_ready':master_ready,'location_join_ready':location_join_ready,'discovered':True}


class StrategyConfigError(ValueError):
    """Only fixed, non-secret messages constructed by this module may cross the API."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code=code


def _file(): return paths.data/'secrets'/'strategy.dpapi.json'

def _crypt(value:bytes,protect:bool)->bytes:
    if os.name!='nt': raise StrategyConfigError('dpapi_unavailable','Penyimpanan password memerlukan Windows DPAPI CurrentUser')
    import ctypes
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_=[('cbData',wintypes.DWORD),('pbData',ctypes.POINTER(ctypes.c_ubyte))]
    buf=(ctypes.c_ubyte*len(value)).from_buffer_copy(value); src=Blob(len(value),buf); dst=Blob()
    fn=ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    fn.argtypes=[ctypes.POINTER(Blob),ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,wintypes.DWORD,ctypes.POINTER(Blob)]
    fn.restype=wintypes.BOOL
    try:
        if not fn(ctypes.byref(src),None,None,None,None,1,ctypes.byref(dst)):raise StrategyConfigError('dpapi_failed','DPAPI gagal; gunakan akun Windows yang sama')
        return ctypes.string_at(dst.pbData,dst.cbData)
    finally:
        ctypes.memset(buf,0,len(value))
        if dst.pbData:
            ctypes.memset(dst.pbData,0,dst.cbData)
            free=ctypes.windll.kernel32.LocalFree;free.argtypes=[ctypes.c_void_p];free.restype=ctypes.c_void_p;free(dst.pbData)

def _read():
    p=_file()
    if not p.exists():return {}
    try:
        if p.stat().st_size>32768:raise ValueError()
        data=json.loads(p.read_text(encoding='utf8'))
        if not isinstance(data,dict):raise ValueError()
    except (ValueError,UnicodeError) as exc:
        raise StrategyConfigError('config_corrupt','File konfigurasi lokal rusak. Isi kembali konfigurasi dan password baru.') from None
    except OSError:
        raise StrategyConfigError('config_read_failed','Konfigurasi lokal tidak dapat dibaca. Periksa izin folder data.') from None
    # Rev135.80 migration: preserve encrypted credentials while reducing indexed delta discovery
    # to a one-minute cadence. Facility master remains on its independent slower cadence.
    try:
        if int(data.get('interval',POLL_INTERVAL_SECONDS)) != POLL_INTERVAL_SECONDS:
            data['interval']=POLL_INTERVAL_SECONDS
    except (TypeError,ValueError):
        data['interval']=POLL_INTERVAL_SECONDS
    return data

def _validate(d):
    host=str(d.get('host',DEFAULT_CONFIG['host'])).strip(); user=str(d.get('username',DEFAULT_CONFIG['username'])).strip(); name=str(d.get('database',DEFAULT_CONFIG['database'])).strip()
    if not re.fullmatch(r'[A-Za-z0-9.-]{1,253}',host) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}',user) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}',name):raise StrategyConfigError('invalid_identity','Host, database atau username tidak valid (IPv4/DNS)')
    try:
        port=int(d.get('port',5432)); interval=int(d.get('interval',POLL_INTERVAL_SECONDS))
        days=int(d.get('days',7)); future_days=int(d.get('future_days',DEFAULT_CONFIG['future_days']))
    except (ValueError,TypeError):raise StrategyConfigError('invalid_number','Port/interval/cakupan hari tidak valid')
    if (not 1<=port<=65535 or interval!=POLL_INTERVAL_SECONDS
            or not 1<=days<=31 or not 0<=future_days<=31):
        raise StrategyConfigError('invalid_rolling','Port 1–65535, interval pemeriksaan otomatis tetap 60 detik, histori rolling 1–31 hari, dan horizon mendatang 0–31 hari')
    ssl=str(d.get('sslmode','require'))
    if ssl not in ('require','verify-full','disable'):raise StrategyConfigError('invalid_tls','SSL mode tidak valid')
    if ssl=='disable' and d.get('allow_unencrypted') is not True:raise StrategyConfigError('tls_consent_required','Koneksi tanpa TLS memerlukan persetujuan eksplisit')
    def date_text(value):
        value=str(value or '').strip()
        m=re.fullmatch(r'(\d{2})/(\d{2})/(\d{4})',value)
        return f'{m[3]}-{m[2]}-{m[1]}' if m else value
    start=date_text(d.get('date_from')); end=date_text(d.get('date_to'))
    if start or end:
        try:
            a=validate_calendar_date(date.fromisoformat(start),label='Tanggal mulai historis')
            b=validate_calendar_date(date.fromisoformat(end),label='Tanggal akhir historis')
            if a.isoformat()!=start or b.isoformat()!=end: raise ValueError()
        except ValueError:raise StrategyConfigError('invalid_dates','Isi kedua tanggal historis yang valid dalam rentang 2000–2050 (dd/mm/yyyy atau yyyy-mm-dd).')
        if b<a:raise StrategyConfigError('date_order','Tanggal akhir historis tidak boleh sebelum tanggal mulai.')
        if (b-a).days+1>MAX_HISTORICAL_DAYS:raise StrategyConfigError('historical_limit',f'Rentang historis maksimal {MAX_HISTORICAL_DAYS} hari inklusif per permintaan.')
    return dict(host=host,port=port,database=name,username=user,sslmode=ssl,allow_unencrypted=ssl=='disable',
                interval=interval,days=days,future_days=future_days,date_from=start,date_to=end,
                enabled=d.get('enabled') is True,rights_confirmed=d.get('rights_confirmed') is True)

def _credentials(d=None):
    raw=(d or {}).get('password')
    try:old=_read()
    except StrategyConfigError as exc:
        if exc.code!='config_corrupt' or not isinstance(raw,str) or not raw:raise
        old={}  # explicit replacement with new credentials only
    cfg=_validate(d if d is not None else old)
    if raw is not None and not isinstance(raw,str):raise StrategyConfigError('invalid_password','Password tidak valid')
    if raw:
        if len(raw)>1024 or '\x00' in raw:raise StrategyConfigError('invalid_password','Password tidak valid')
        return cfg,raw
    if not old.get('encrypted_password') or any(cfg[k]!=old.get(k) for k in ('host','port','database','username')):raise StrategyConfigError('password_required','Isi password untuk koneksi baru')
    try:
        return cfg,_crypt(base64.b64decode(old['encrypted_password'],validate=True),False).decode('utf8')
    except (ValueError,TypeError) as exc:
        if isinstance(exc,StrategyConfigError):raise
        raise StrategyConfigError('credential_corrupt','Password tersimpan tidak dapat dibaca. Isi password kembali pada akun Windows ini.') from None

def store_delegated_config(config,password):
    """Persist an explicitly provisioned shadow credential using this PC's DPAPI.

    The password is received only after target-key decryption in coordinator_lease;
    it is immediately DPAPI-protected and is never written in plaintext to disk.
    """
    cfg=_validate({**dict(config or {}),'enabled':True,'rights_confirmed':True})
    if not isinstance(password,str) or not password or len(password)>1024 or '\x00' in password:
        raise StrategyConfigError('invalid_password','Credential bayangan tidak valid.')
    protected=base64.b64encode(_crypt(password.encode('utf8'),True)).decode('ascii')
    p=_file();tmp=p.with_name('.strategy-shadow-'+uuid.uuid4().hex+'.partial')
    try:
        p.parent.mkdir(parents=True,exist_ok=True)
        with tmp.open('x',encoding='utf8') as f:
            json.dump({**cfg,'encrypted_password':protected,'delegated_from_coordinator':True,'delegated_at':time.time()},f)
            f.flush();os.fsync(f.fileno())
        os.replace(tmp,p)
    except OSError as exc:
        raise StrategyConfigError('config_write_failed','Credential bayangan tidak dapat disimpan dengan DPAPI lokal.') from exc
    finally:
        try:tmp.unlink(missing_ok=True)
        except OSError:pass
    _NEXT=0;_FAILURES=0;_STATE.clear();_STOP.clear();_WAKE.set()
    if _THREAD is None or not _THREAD.is_alive():start()
    return {'saved':True,'delegated':True,'password_protected_by':'Windows DPAPI CurrentUser'}


def save(d):
    global _NEXT,_FAILURES
    if not _LOCK.acquire(False):raise StrategyConfigError('busy','Sinkronisasi sedang berlangsung; coba kembali')
    try:
        cfg,pw=_credentials(d); cfg['encrypted_password']=base64.b64encode(_crypt(pw.encode(),True)).decode()
        # Verify local database before publishing the new config. Avoid false
        # save failure after an irreversible filesystem replacement.
        try:
            c=db.get_conn();_schema(c);c.execute('UPDATE uaip_strategy_cursor SET master_at=0 WHERE source=?',(_source(cfg),))
        except Exception as exc:
            failure=_failure(exc,'local_import')
            raise StrategyConfigError(failure['reason'],failure['message']) from None
        p=_file();tmp=p.with_name('.strategy-'+uuid.uuid4().hex+'.partial')
        try:
            p.parent.mkdir(parents=True,exist_ok=True)
            with tmp.open('x',encoding='utf8') as f:json.dump(cfg,f);f.flush();os.fsync(f.fileno())
            os.replace(tmp,p)
        except OSError:
            raise StrategyConfigError('config_write_failed','Konfigurasi tidak dapat ditulis. Periksa izin folder data dan ruang disk.') from None
        finally:
            try:tmp.unlink(missing_ok=True)
            except OSError:pass
        _NEXT=0;_FAILURES=0;_STATE.clear();_STOP.clear();_WAKE.set()
        if _THREAD is None or not _THREAD.is_alive(): start()
        return {'saved':True,'enabled':cfg['enabled'],'message':'Konfigurasi lokal tersimpan. Uji koneksi diperlukan untuk memastikan akses PostgreSQL.'}
    finally:_LOCK.release()

def disconnect(timeout: float = 18.0):
    """Stop the Strategi poller, wait for an in-flight read, then erase credentials.

    The stop signal is raised before waiting for the connection lock so a long poll
    cannot cause repeated confirmation dialogs or a silent no-op. Local imported
    traffic rows, inbox, revisions and queued jobs are intentionally preserved.
    """
    global _NEXT,_FAILURES,_THREAD
    _STOP.set();_WAKE.set()
    thread=_THREAD
    if thread and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=max(1.0,min(30.0,float(timeout))))
        if thread.is_alive():
            raise StrategyConfigError('busy','Sinkronisasi PostgreSQL belum berhenti. Tunggu beberapa detik lalu ulangi pemutusan koneksi; data lokal tetap aman.')
    acquired=_LOCK.acquire(timeout=max(1.0,min(10.0,float(timeout))))
    if not acquired:
        raise StrategyConfigError('busy','Operasi Strategi masih menyelesaikan transaksi lokal. Coba kembali setelah beberapa detik.')
    cluster_revocation={'revoked':False,'reason':'not_cluster_primary'}
    try:
        try:
            from . import coordinator_lease
            cluster_revocation=coordinator_lease.revoke_shadow_credentials()
        except Exception as exc:
            cluster_revocation={'revoked':False,'error_type':type(exc).__name__}
        path=_file()
        try: path.unlink(missing_ok=True)
        except OSError: raise StrategyConfigError('config_write_failed','File kredensial tidak dapat dihapus. Periksa izin folder secrets.') from None
        _NEXT=0;_FAILURES=0;_STATE.clear();_STATE.update({'ok':False,'reason':'disconnected','stage':'connection','message':'Koneksi PostgreSQL Strategi diputus oleh operator.'})
        if _THREAD is thread and (thread is None or not thread.is_alive()): _THREAD=None
    finally:
        _LOCK.release()
    return {'disconnected':True,'enabled':False,'password_removed':True,'local_history_preserved':True,
            'traffic_cache_preserved':True,'queued_jobs_preserved':True,'poller_stopped':True,'cluster_credential_revocation':cluster_revocation,
            'message':'Koneksi PostgreSQL Strategi diputus. Password lokal dihapus; cache kondisi lalu lintas, inbox, histori, revisi, dan antrean yang sudah tersimpan tetap dipertahankan. Credential bayangan dicabut melalui revocation envelope jika folder cluster tersedia.'}


def available_event_dates(limit=5000):
    """Read event dates from the durable local mirror, never from PostgreSQL.

    The coordinator already imports accepted source rows into
    ``uaip_strategy_source_records``. The local mirror remains readable even
    after the remote connection is disabled or unavailable, so historical
    dates remain visible without taking the synchronization lock.
    """
    global _EVENT_DATE_CACHE,_EVENT_DATE_CACHE_AT
    bounded_limit=max(1,min(int(limit),5000))
    try:
        rows=db.query(
            "SELECT DISTINCT event_date FROM uaip_strategy_source_records "
            "WHERE event_date IS NOT NULL AND event_date<>'' "
            "AND substr(event_date,1,10)>=? AND substr(event_date,1,10)<=? "
            "ORDER BY event_date DESC LIMIT ?",('2000-01-01','2050-12-31',bounded_limit))
        values=[]
        for row in rows:
            raw=str(row.get('event_date') or '')[:10]
            try: values.append(date.fromisoformat(raw).isoformat())
            except ValueError: continue
        _EVENT_DATE_CACHE=sorted(set(values),reverse=True)
        _EVENT_DATE_CACHE_AT=time.monotonic()
        return list(_EVENT_DATE_CACHE[:bounded_limit])
    except Exception:
        _LOG.debug('Tanggal historis Strategi tidak dapat dibaca dari mirror lokal.',exc_info=True)
        return list(_EVENT_DATE_CACHE[:bounded_limit])


def cached_event_dates(limit=5000):
    """Return event dates from the local SQLite mirror.

    The previous implementation scheduled a remote-reader thread because this
    selector could block behind PostgreSQL. It now reads only the indexed local
    mirror, so the first request can include Strategy dates immediately.
    """
    bounded_limit=max(1,min(int(limit),5000))
    now=time.monotonic()
    if now-_EVENT_DATE_CACHE_AT < 300:
        return list(_EVENT_DATE_CACHE[:bounded_limit])
    return available_event_dates(bounded_limit)


def is_reader():
    from . import multipc, coordinator_lease
    c=multipc.configuration()
    if c['mode']=='independent':return True
    if c['mode']=='offline':return c['self']==c['manifest']['coordinator']
    return coordinator_lease.is_authority(c)

def _source(cfg): return hashlib.sha256(json.dumps([cfg[k] for k in ('host','port','database','username')]).encode()).hexdigest()

def _schema(c):
    c.execute('CREATE TABLE IF NOT EXISTS uaip_strategy_locations (site TEXT PRIMARY KEY, payload TEXT NOT NULL, active INTEGER NOT NULL)')
    c.execute('''CREATE TABLE IF NOT EXISTS uaip_strategy_traffic_conditions (
        source TEXT NOT NULL, source_id TEXT NOT NULL, location TEXT NOT NULL, location_key TEXT NOT NULL,
        event_date TEXT NOT NULL, event_time TEXT, traffic_raw TEXT, traffic_normalized TEXT NOT NULL,
        traffic_management TEXT, deleted INTEGER NOT NULL DEFAULT 0, updated REAL NOT NULL,
        PRIMARY KEY(source,source_id))''')
    c.execute('CREATE INDEX IF NOT EXISTS ix_strategy_traffic_lookup ON uaip_strategy_traffic_conditions(location_key,event_date,event_time,deleted)')
    c.execute('CREATE TABLE IF NOT EXISTS uaip_strategy_inbox (source TEXT NOT NULL, source_id TEXT NOT NULL, video_id TEXT, payload TEXT NOT NULL, state TEXT NOT NULL, updated REAL NOT NULL, payload_hash TEXT, dispatch_checked_at REAL, PRIMARY KEY(source,source_id))')
    inbox_columns={row[1] for row in c.execute('PRAGMA table_info(uaip_strategy_inbox)').fetchall()}
    if 'payload_hash' not in inbox_columns:
        c.execute('ALTER TABLE uaip_strategy_inbox ADD COLUMN payload_hash TEXT')
    if 'dispatch_checked_at' not in inbox_columns:
        c.execute('ALTER TABLE uaip_strategy_inbox ADD COLUMN dispatch_checked_at REAL')
    c.execute('CREATE TABLE IF NOT EXISTS uaip_strategy_inbox_revisions (source TEXT NOT NULL, source_id TEXT NOT NULL, payload_hash TEXT NOT NULL, payload TEXT NOT NULL, first_seen REAL NOT NULL, PRIMARY KEY(source,source_id,payload_hash))')
    c.execute('CREATE INDEX IF NOT EXISTS ix_uaip_strategy_inbox_revisions_source ON uaip_strategy_inbox_revisions(source,source_id)')
    c.execute('CREATE INDEX IF NOT EXISTS ix_uaip_strategy_inbox_source_updated ON uaip_strategy_inbox(source,updated DESC)')
    c.execute('CREATE INDEX IF NOT EXISTS ix_uaip_strategy_inbox_source_video ON uaip_strategy_inbox(source,video_id)')
    c.execute('CREATE INDEX IF NOT EXISTS ix_uaip_strategy_inbox_source_state ON uaip_strategy_inbox(source,state,dispatch_checked_at)')
    c.execute('CREATE INDEX IF NOT EXISTS ix_uaip_strategy_inbox_dispatch_due ON uaip_strategy_inbox(source,state,dispatch_checked_at,updated DESC)')
    c.execute('CREATE TABLE IF NOT EXISTS uaip_strategy_master_revisions (source TEXT NOT NULL, payload_hash TEXT NOT NULL, payload TEXT NOT NULL, first_seen REAL NOT NULL, PRIMARY KEY(source,payload_hash))')
    c.execute('CREATE TABLE IF NOT EXISTS uaip_strategy_master_seq (epoch TEXT PRIMARY KEY, seq INTEGER NOT NULL)')
    c.execute('CREATE TABLE IF NOT EXISTS uaip_strategy_cursor (source TEXT PRIMARY KEY, window TEXT NOT NULL, cursor_date TEXT, cursor_id TEXT, master_at REAL NOT NULL DEFAULT 0, last_sync REAL, full_scan_complete_at REAL NOT NULL DEFAULT 0, full_reconcile_at REAL NOT NULL DEFAULT 0, scan_max_updated_at TEXT, delta_updated_at TEXT, delta_cursor_updated_at TEXT, delta_cursor_id TEXT)')
    cursor_columns={row[1] for row in c.execute('PRAGMA table_info(uaip_strategy_cursor)').fetchall()}
    for column, declaration in (
        ('full_scan_complete_at','REAL NOT NULL DEFAULT 0'),
        ('full_reconcile_at','REAL NOT NULL DEFAULT 0'),
        ('scan_max_updated_at','TEXT'),
        ('delta_updated_at','TEXT'),
        ('delta_cursor_updated_at','TEXT'),
        ('delta_cursor_id','TEXT'),
    ):
        if column not in cursor_columns:
            c.execute(f'ALTER TABLE uaip_strategy_cursor ADD COLUMN {column} {declaration}')
    # Queryable mirror of known institution fields; JSON snapshots retain every source column.
    c.execute("""CREATE TABLE IF NOT EXISTS uaip_strategy_source_records (
        source TEXT NOT NULL, source_id TEXT NOT NULL, video_id TEXT,
        event_date TEXT, event_time TEXT, timezone TEXT, timezone_offset INTEGER,
        location_id TEXT, location_raw TEXT, location_normalized TEXT,
        upt TEXT, category TEXT, person_in_charge TEXT, eselon_terkait TEXT,
        title TEXT, description TEXT, video_description TEXT, link_live TEXT,
        channel_id TEXT, video_status TEXT, video_published_at TEXT, video_schedule TEXT,
        weather_raw TEXT, traffic_raw TEXT, traffic_normalized TEXT, traffic_management TEXT,
        is_download TEXT, deleted INTEGER NOT NULL DEFAULT 0,
        source_record_json TEXT NOT NULL, location_record_json TEXT NOT NULL,
        normalized_payload_json TEXT NOT NULL, updated REAL NOT NULL,
        PRIMARY KEY(source,source_id))""")
    c.execute('CREATE INDEX IF NOT EXISTS ix_strategy_source_records_event ON uaip_strategy_source_records(location_normalized,event_date,event_time)')
    c.execute('CREATE INDEX IF NOT EXISTS ix_strategy_source_records_event_date ON uaip_strategy_source_records(event_date DESC)')
    c.execute('CREATE INDEX IF NOT EXISTS ix_strategy_source_records_video ON uaip_strategy_source_records(video_id)')
    c.execute("""CREATE TABLE IF NOT EXISTS uaip_strategy_duplicate_reviews (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL, candidate_source_id TEXT NOT NULL,
        existing_source_id TEXT NOT NULL, candidate_video_id TEXT,
        existing_video_id TEXT, node_name TEXT NOT NULL,
        event_date TEXT NOT NULL, event_time TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        evidence_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL, reviewed_at REAL, reviewer_note TEXT,
        UNIQUE(source,candidate_source_id))""")
    c.execute('CREATE INDEX IF NOT EXISTS ix_strategy_duplicate_reviews_status ON uaip_strategy_duplicate_reviews(status,created_at)')
    c.execute("""CREATE TABLE IF NOT EXISTS uaip_strategy_location_records (
        source TEXT NOT NULL, location_id TEXT NOT NULL, name_raw TEXT NOT NULL,
        name_normalized TEXT NOT NULL, category TEXT, latitude REAL, longitude REAL,
        order_simpul INTEGER, created_at TEXT, created_by TEXT, updated_at TEXT, updated_by TEXT,
        source_record_json TEXT NOT NULL, updated REAL NOT NULL,
        PRIMARY KEY(source,location_id))""")
    c.execute('CREATE INDEX IF NOT EXISTS ix_strategy_location_records_name ON uaip_strategy_location_records(name_normalized)')

def _name_key(name):
    from .site_identity import key
    k=key(name)
    return {'pelabuhan bbj bojonegara':'pelabuhan bbj bojonegara','pelabuhan bbj bojongnegara':'pelabuhan bbj bojonegara'}.get(k,k)

def normalize_master(rows):
    bykey={}; collisions=set()
    for r in rows:
        try:
            name=str(r['nama_lokasi']).strip(); x=float(r['longitude']);y=float(r['latitude']);ident=int(r['id']);k=_name_key(name)
            if not k or len(name)>200 or ident<1 or not (95<=x<=142 and -12<=y<=7):continue
            a={'name':name,'lon':x,'lat':y,'location_id':ident}
            if k in bykey and bykey[k]!=a:collisions.add(k)
            else:bykey[k]=a
        except (ValueError,TypeError,KeyError,OverflowError):continue
    return [a for k,a in bykey.items() if k not in collisions]

def validate_master(rows):
    if not isinstance(rows,list) or len(rows)>1000:raise ValueError('Master lokasi tidak valid')
    converted=[]
    for a in rows:
        if not isinstance(a,dict) or set(a)!={'name','lat','lon','location_id'} or not isinstance(a['name'],str) or not 1<=len(a['name'])<=200 or type(a['location_id']) is not int or type(a['lon']) not in (float,int) or type(a['lat']) not in (float,int):raise ValueError('Titik master tidak valid')
        converted.append(dict(id=a['location_id'],nama_lokasi=a['name'],longitude=a['lon'],latitude=a['lat']))
    clean=normalize_master(converted)
    if len(clean)!=len(rows):raise ValueError('Titik master ambigu/tidak valid')
    return clean

def apply_master(c,rows):
    rows=validate_master(rows);_schema(c)
    c.execute('UPDATE uaip_strategy_locations SET active=0 WHERE active=1')
    for a in rows:c.execute('INSERT INTO uaip_strategy_locations VALUES(?,?,1) ON CONFLICT(site) DO UPDATE SET payload=excluded.payload,active=1',(_name_key(a['name']),json.dumps(a)))

def receive_master(c,rows,epoch,seq):
    _schema(c)
    old=c.execute('SELECT seq FROM uaip_strategy_master_seq WHERE epoch=?',(epoch,)).fetchone()
    if old and old[0]>=seq:return
    apply_master(c,rows)
    c.execute('INSERT OR REPLACE INTO uaip_strategy_master_seq VALUES(?,?)',(epoch,seq))

def master_rows(c=None):
    c=c or db.get_conn();_schema(c)
    return [json.loads(r[0]) for r in c.execute('SELECT payload FROM uaip_strategy_locations WHERE active=1 ORDER BY site LIMIT 1000')]

def _connect(cfg,pw):
    try:
        import psycopg
        from psycopg.rows import dict_row
    except (ImportError,OSError,RuntimeError) as exc:
        raise StrategyConfigError('driver_missing','Driver psycopg/libpq tidak dapat dimuat. Klik Pasang / retry driver.') from None
    return psycopg.connect(host=cfg['host'],port=cfg['port'],dbname=cfg['database'],user=cfg['username'],password=pw,sslmode=cfg['sslmode'],connect_timeout=5,options='-c default_transaction_read_only=on -c statement_timeout=8000 -c lock_timeout=2000',application_name='DroneVideoPlatform-Strategy',row_factory=dict_row)

def _error(exc):
    # Never return raw libpq errors. Login errors often have no SQLSTATE.
    if isinstance(exc,ImportError):return 'driver_missing'
    if isinstance(exc,StrategyConfigError):return exc.code
    code=getattr(exc,'sqlstate',None)
    known={'28P01':'authentication_failed','28000':'access_denied','3D000':'database_not_found','42501':'select_permission_denied','42P01':'table_not_found','42703':'column_not_found','57014':'query_timeout','55P03':'lock_timeout','53300':'server_busy','57P03':'server_unavailable'}
    if code in known:return known[code]
    # Only fixed categories are returned; never expose the matched text.
    msg=str(exc).lower()
    if 'password authentication failed' in msg:return 'authentication_failed'
    if 'no pg_hba.conf entry' in msg:return 'access_denied'
    if 'database ' in msg and 'does not exist' in msg:return 'database_not_found'
    if any(x in msg for x in ('certificate verify failed','certificate verification failed','root certificate','does not match host name')):return 'tls_certificate_failed'
    if any(x in msg for x in ('server does not support ssl','ssl is required','ssl error','tls error','ssl handshake')):return 'tls_failed'
    if 'connection refused' in msg:return 'connection_refused'
    if any(x in msg for x in ('timeout expired','connection timed out','timeout connecting')):return 'connection_timeout'
    if any(x in msg for x in ('could not translate host name','name or service not known','getaddrinfo failed')):return 'dns_failed'
    if any(x in msg for x in ('network is unreachable','no route to host')):return 'network_unreachable'
    if isinstance(exc,ValueError):return 'configuration_or_data_invalid'
    return 'connection_or_query_failed'

_ERROR_HELP={
 'driver_missing':'Driver psycopg/libpq tidak dapat dimuat. Klik Pasang / retry driver, lalu uji kembali.',
 'authentication_failed':'Autentikasi ditolak. Periksa username dan password PostgreSQL; isi ulang password bila perlu.',
 'access_denied':'Akses koneksi ditolak. Minta DBA memeriksa pg_hba.conf, IP klien dan izin akun.',
 'database_not_found':'Database tidak ditemukan. Konfirmasi nama database kepada DBA.',
 'select_permission_denied':'Akun belum memiliki hak SELECT pada tabel sumber. Minta DBA memberikan hak read-only yang diperlukan.',
 'table_not_found':'Tabel sumber tidak ditemukan. Konfirmasi schema dan nama tabel kepada DBA.',
 'column_not_found':'Struktur kolom sumber berbeda dari kontrak aplikasi. Konfirmasi schema kepada DBA.',
 'query_timeout':'Query melebihi batas waktu. Coba periode lebih pendek; minta DBA memeriksa performa query.',
 'lock_timeout':'Query menunggu lock terlalu lama. Coba kembali setelah operasi database selesai.',
 'server_busy':'Server kehabisan koneksi. Coba lagi atau hubungi DBA.',
 'server_unavailable':'Server belum siap menerima koneksi.',
 'tls_certificate_failed':'Validasi sertifikat TLS gagal. Periksa CA dan nama host dengan DBA.',
 'tls_failed':'Negosiasi TLS gagal. Konfirmasi dukungan TLS server; jangan menonaktifkan TLS tanpa izin admin.',
 'connection_refused':'Port PostgreSQL menolak koneksi. Periksa layanan, port dan firewall kantor.',
 'connection_timeout':'Koneksi PostgreSQL timeout. Periksa jaringan kantor/VPN, firewall, dan alamat server.',
 'dns_failed':'Nama host tidak dapat di-resolve. Periksa DNS atau IP server.',
 'network_unreachable':'Jaringan server tidak dapat dijangkau. Periksa jaringan kantor/VPN.',
 'read_only_failed':'Transaksi tidak terverifikasi read-only. Impor dihentikan untuk keamanan.',
 'configuration_or_data_invalid':'Format konfigurasi atau data sumber tidak sesuai kontrak aplikasi.',
 'schema_contract_invalid':'Struktur tabel PostgreSQL tidak memenuhi kolom identitas/tanggal wajib. Lihat hasil schema discovery dan konfirmasi DBA.',
 'connection_or_query_failed':'Operasi gagal. Periksa tahap diagnostik, jaringan, TLS dan kontrak schema.',
 'local_db_failed':'Penyimpanan SQLite lokal gagal. Periksa Application Doctor dan izin folder data.',
 'local_db_busy':'SQLite lokal sedang dipakai transaksi lain. Siklus Strategi akan mencoba kembali tanpa menghapus inbox.',
 'local_db_readonly':'Database SQLite lokal hanya-baca. Periksa atribut file, izin folder data, dan proses lain yang membuka database.',
 'local_db_corrupt':'Pemeriksaan integritas SQLite gagal. Data tidak dihapus otomatis; pulihkan dari backup setelah diagnosis.',
 'local_db_full':'Ruang disk/database SQLite tidak mencukupi. Kosongkan ruang tanpa menghapus evidence sumber.',
 'local_db_permission':'Windows menolak akses tulis ke database SQLite. Periksa izin folder data dan antivirus.',
 'local_import_failed':'Impor metadata ke SQLite gagal karena kesalahan internal proses, bukan kegagalan koneksi PostgreSQL. Periksa traceback dan diagnostic.error_type pada log Strategi.',
 'busy':'Operasi Strategi sedang berlangsung. Tunggu siklus aktif selesai.',
 'coordinator_only':'Hanya PC independent atau koordinator yang dapat mengakses PostgreSQL.',
 'shutdown':'Aplikasi sedang dihentikan.'}

def _failure(exc,stage):
    reason=_error(exc)
    if stage=='local_import' and isinstance(exc,sqlite3.Error):
        code=getattr(exc,'sqlite_errorcode',None);name=str(getattr(exc,'sqlite_errorname','') or '').upper();msg=str(exc).lower()
        if code in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED) or 'locked' in msg or 'busy' in msg: reason='local_db_busy'
        elif code==sqlite3.SQLITE_READONLY or 'readonly' in msg or 'read-only' in msg: reason='local_db_readonly'
        elif code==sqlite3.SQLITE_FULL or 'disk is full' in msg or 'database or disk is full' in msg: reason='local_db_full'
        elif code==sqlite3.SQLITE_CORRUPT or code==sqlite3.SQLITE_NOTADB or 'malformed' in msg: reason='local_db_corrupt'
        elif code==sqlite3.SQLITE_PERM or code==sqlite3.SQLITE_CANTOPEN or 'unable to open' in msg or 'permission' in msg: reason='local_db_permission'
        else: reason='local_db_failed'
    elif stage=='local_import' and not isinstance(exc,StrategyConfigError): reason='local_import_failed'
    message=str(exc) if isinstance(exc,StrategyConfigError) else _ERROR_HELP.get(reason,_ERROR_HELP['connection_or_query_failed'])
    diagnostic={'error_type':type(exc).__name__}
    if isinstance(exc,sqlite3.Error):
        diagnostic.update(sqlite_error_code=getattr(exc,'sqlite_errorcode',None),sqlite_error_name=getattr(exc,'sqlite_errorname',None))
    try:
        diagnostic['database_health']=db.health_check()
    except Exception: pass
    return {'ok':False,'reason':reason,'stage':stage,'message':message,'diagnostic':diagnostic}

def _verify_read_only(con):
    con.read_only=True
    read=con.execute('SHOW transaction_read_only').fetchone()
    if not read or read['transaction_read_only']!='on':
        raise StrategyConfigError('read_only_failed',_ERROR_HELP['read_only_failed'])

def test_connection(d):
    if not is_reader():return {'ok':False,'reason':'coordinator_only','message':_ERROR_HELP['coordinator_only']}
    if not _LOCK.acquire(False):return {'ok':False,'reason':'busy','message':_ERROR_HELP['busy']}
    stage='configuration';checks=[]
    try:
        cfg,pw=_credentials(d);checks.append('configuration')
        stage='connection'
        with _connect(cfg,pw) as con:
            checks.append('connection');stage='read_only';_verify_read_only(con);checks.append('read_only')
            stage='schema_discovery';schema=_discover_schema(con)
            if schema.get('discovered'): checks.append(stage)
            stage='master_select'
            locations=con.execute(schema['master_sql']).fetchall() if schema['master_sql'] else []
            checks.append(stage)
            stage='video_select';a,b=_window(cfg)
            sample=con.execute(schema['video_sql']+' ORDER BY tanggal DESC, id DESC LIMIT 5',_window_query_args(schema,a,b)).fetchall();checks.append(stage)
        traffic_column=schema['mapping'].get('kondisi_lalu_lintas')
        traffic_samples=sum(1 for row in sample if row.get('kondisi_lalu_lintas') not in (None,''))
        traffic_preview=[]
        for row in sample:
            try:
                item=normalize_video(row)
                traffic_preview.append({'source_id':item.get('source_id'),'video_id':item.get('video_id'),
                    'location':item.get('event',{}).get('location'),'event_date':item.get('event',{}).get('date'),
                    'event_time':item.get('event',{}).get('time'),'timezone':item.get('event',{}).get('timezone'),
                    'traffic_raw':item.get('event',{}).get('traffic_raw'),
                    'traffic_normalized':item.get('event',{}).get('traffic_normalized')})
            except Exception as sample_exc:
                traffic_preview.append({'source_id':str(row.get('id') or ''),'normalization_error':type(sample_exc).__name__})
        return {'ok':True,'read_only':True,'checks':checks,'locations_valid':len(normalize_master(locations)),'master_truncated':len(locations)>1000,'sample_count':len(sample),'date_from':a.date().isoformat(),'date_to':(b-timedelta(days=1)).isoformat(),'schema':{'video_table':'public.mst_live_streaming','location_table':'public.mst_lokasi_livestreaming','video_columns':schema['columns']['mst_live_streaming'],'location_columns':schema['columns']['mst_lokasi_livestreaming'],'mapped_columns':schema['mapping'],'traffic_column_found':bool(traffic_column),'traffic_values_in_sample':traffic_samples,'location_master_available':schema['master_ready'],'postgres_index_health':schema.get('index_health') or {},'incremental_timestamp_available':bool(_incremental_timestamp_column(schema))},'sample_preview':traffic_preview,'message':'Koneksi read-only, schema discovery, dan SELECT berhasil. Uji ini tidak menyimpan password atau membuat job.'}
    except Exception as e:
        result={**_failure(e,stage),'checks':checks}
        if result['reason']=='driver_missing' and _DRIVER_STATE=='not_checked':
            result['driver_repair']=install_driver()
        return result
    finally:_LOCK.release()

def _window(cfg):
    """Return a half-open event-date window in Asia/Jakarta calendar time.

    Explicit historical dates are exact. Rolling mode includes the configured
    lookback *and* upcoming scheduled streams; the old implementation stopped
    at today and silently excluded tomorrow's events.
    """
    if cfg.get('date_from'):
        a=date.fromisoformat(cfg['date_from']); b=date.fromisoformat(cfg['date_to'])
        last_day=b
    else:
        today=datetime.now(ZoneInfo('Asia/Jakarta')).date()
        a=today-timedelta(days=max(1,int(cfg.get('days',7)))-1)
        last_day=today+timedelta(days=max(0,int(cfg.get('future_days',DEFAULT_CONFIG['future_days']))))
    return datetime.combine(a,datetime.min.time()),datetime.combine(last_day+timedelta(days=1),datetime.min.time())


def _window_query_args(schema, start, end):
    """Adapt date bounds to the actual PostgreSQL type and WIB calendar."""
    mapping=schema.get('mapping') or {}
    types=(schema.get('column_types') or {}).get('mst_live_streaming') or {}
    date_column=mapping.get('tanggal') or 'tanggal'
    data_type=str(types.get(date_column) or '').lower()
    if data_type == 'date':
        return (start.date(),end.date())
    if 'timestamp with time zone' in data_type or data_type == 'timestamptz':
        zone=ZoneInfo('Asia/Jakarta')
        return (start.replace(tzinfo=zone),end.replace(tzinfo=zone))
    return (start,end)


def _keyset_date_value(value, data_type='date'):
    """Serialize the complete source key; never truncate timestamp columns to a day."""
    if str(data_type).lower() == 'date' and isinstance(value,datetime):
        return value.date().isoformat()
    if isinstance(value,(datetime,date)):
        return value.isoformat()
    raw=str(value or '').strip()
    if not raw:
        raise ValueError('Tanggal keyset kosong pada baris terakhir.')
    if 'timestamp' in str(data_type).lower() or str(data_type).lower()=='timestamptz':
        try:return datetime.fromisoformat(raw.replace('Z','+00:00')).isoformat()
        except ValueError:raise ValueError('Timestamp keyset PostgreSQL tidak valid.') from None
    try:return date.fromisoformat(raw[:10]).isoformat()
    except ValueError:raise ValueError('Tanggal keyset PostgreSQL tidak valid.') from None


def _keyset_date_parameter(value, data_type='date'):
    raw=str(value or '').strip()
    if 'timestamp' in str(data_type).lower() or str(data_type).lower()=='timestamptz':
        try:return datetime.fromisoformat(raw.replace('Z','+00:00'))
        except ValueError:raise ValueError('Cursor timestamp tersimpan tidak valid.') from None
    try:return date.fromisoformat(raw[:10])
    except ValueError:raise ValueError('Cursor tanggal tersimpan tidak valid.') from None




def _timestamp_parameter(value, data_type='timestamp with time zone'):
    """Restore a typed timestamp parameter from the durable SQLite cursor."""
    if isinstance(value,datetime):
        return value
    raw=str(value or '').strip()
    if not raw:
        raise ValueError('Cursor timestamp kosong.')
    try:
        parsed=datetime.fromisoformat(raw.replace('Z','+00:00'))
    except ValueError:
        raise ValueError('Cursor timestamp tersimpan tidak valid.') from None
    if 'without time zone' in str(data_type).lower() and parsed.tzinfo is not None:
        # Keep the wall-clock value for timestamp-without-time-zone columns.
        return parsed.replace(tzinfo=None)
    return parsed

def _keyset_id_parameter(value, data_type='text'):
    raw=str(value or '').strip()
    kind=str(data_type or '').lower()
    if kind in {'smallint','integer','bigint','int2','int4','int8'}:
        return int(raw)
    if kind in {'uuid'}:
        return uuid.UUID(raw)
    if kind in {'numeric','decimal','real','double precision'}:
        from decimal import Decimal
        return Decimal(raw)
    return raw

def _schema_cache_get(source):
    key=(str(paths.database),str(source))
    now=time.monotonic()
    with _SCHEMA_CACHE_LOCK:
        cached=_SCHEMA_CACHE.get(key)
        if cached and now-cached[0]<_SCHEMA_CACHE_TTL_SECONDS:
            return cached[1]
    return None


class _CachedReadOnlyResult:
    def fetchone(self):
        return {"transaction_read_only":"on"}


class _CachedReadOnlyConnection:
    """No-network connection shim for a cached idle cycle with no remote reads."""
    read_only=False
    def __enter__(self): return self
    def __exit__(self,*_args): return False
    def execute(self,sql,args=()):
        if str(sql).strip().lower()=="show transaction_read_only":
            return _CachedReadOnlyResult()
        raise RuntimeError("Unexpected PostgreSQL statement in cached idle cycle")


def _schema_for_sync(con, source):
    """Cache PostgreSQL metadata/index discovery while keeping data reads live."""
    key=(str(paths.database),str(source))
    now=time.monotonic()
    cached=_schema_cache_get(source)
    if cached is not None:
        return cached,True
    schema=_discover_schema(con)
    with _SCHEMA_CACHE_LOCK:
        _SCHEMA_CACHE[key]=(now,schema)
        if len(_SCHEMA_CACHE)>32:
            oldest=sorted(_SCHEMA_CACHE.items(),key=lambda item:item[1][0])[:8]
            for old_key,_value in oldest:
                _SCHEMA_CACHE.pop(old_key,None)
    return schema,False


def _incremental_timestamp_column(schema):
    """Choose a timestamp that cannot hide updates to existing source rows.

    ``created_at`` is a safe insert watermark only when the source has no
    ``updated_at`` column at all. If updated_at exists but is unindexed or has an
    unsupported type, falling back to created_at would silently miss edits to
    existing rows. In that case use the bounded full-reconcile path instead.
    """
    mapping = schema.get("mapping") or {}
    types = (schema.get("column_types") or {}).get("mst_live_streaming") or {}
    indexed = schema.get("indexed_columns") or set()
    updated_column = mapping.get("updated_at")
    if updated_column:
        data_type = str(types.get(updated_column) or "").lower()
        if updated_column in indexed and ("timestamp" in data_type or data_type == "timestamptz"):
            return "updated_at", updated_column, data_type
        return None
    created_column = mapping.get("created_at")
    if created_column:
        data_type = str(types.get(created_column) or "").lower()
        if created_column in indexed and ("timestamp" in data_type or data_type == "timestamptz"):
            return "created_at", created_column, data_type
    return None


def _cursor_timestamp(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time()).isoformat()
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).isoformat()
    except ValueError:
        try:
            return datetime.combine(date.fromisoformat(raw[:10]), datetime.min.time()).isoformat()
        except ValueError:
            return raw


def _timestamp_overlap(value):
    raw = _cursor_timestamp(value)
    if not raw:
        return (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return (parsed - timedelta(seconds=DELTA_OVERLAP_SECONDS)).isoformat()
    except ValueError:
        return raw


def _select_delta_pages(con, schema, timestamp_key, timestamp_column, old, timestamp_type="timestamp with time zone", base_args=()):
    """Read only rows changed since the durable timestamp watermark.

    A tuple cursor prevents a burst containing many equal timestamps from
    repeatedly returning the same first page. Completed cycles retain a small
    overlap so rows committed concurrently with the previous poll are seen.
    """
    mapping = schema.get("mapping") or {}
    id_column = mapping.get("id") or "id"
    qualified_ts = f's.{_qident(timestamp_column)}'
    qualified_id = f's.{_qident(id_column)}'
    cursor_ts = old.get("delta_cursor_updated_at") if old else None
    cursor_id = old.get("delta_cursor_id") if old else None
    types=(schema.get("column_types") or {}).get("mst_live_streaming") or {}
    id_type=types.get(id_column,"text")
    base_args=list(base_args or ())
    if cursor_ts and cursor_id:
        where = f" AND ({qualified_ts},{qualified_id}) > (%s,%s)"
        args = [*base_args,_timestamp_parameter(cursor_ts,timestamp_type),_keyset_id_parameter(cursor_id,id_type)]
    else:
        watermark = (old.get("delta_updated_at") or old.get("scan_max_updated_at")) if old else None
        where = f" AND {qualified_ts} >= %s"
        args = [*base_args,_timestamp_parameter(_timestamp_overlap(watermark),timestamp_type)]
    rows = []
    pages = 0
    last_cursor = None
    max_timestamp = None
    complete = False
    for _page in range(MAX_PAGES_PER_SYNC):
        page = con.execute(
            schema["video_sql"] + where +
            f" ORDER BY {qualified_ts} ASC, {qualified_id} ASC LIMIT {PAGE_LIMIT}",
            args,
        ).fetchall()
        pages += 1
        rows.extend(page)
        for row in page:
            value = _cursor_timestamp(row.get(timestamp_key))
            if value and (max_timestamp is None or value > max_timestamp):
                max_timestamp = value
        if len(page) < PAGE_LIMIT:
            complete = True
            last_cursor = None
            break
        last = page[-1]
        last_value = _cursor_timestamp(last.get(timestamp_key))
        if not last_value:
            complete = True
            last_cursor = None
            break
        last_cursor = (last_value, str(last.get("id")))
        where = f" AND ({qualified_ts},{qualified_id}) > (%s,%s)"
        args = [*base_args,_timestamp_parameter(last.get(timestamp_key),timestamp_type),
                _keyset_id_parameter(last.get("id"),id_type)]
    if pages == 0:
        complete = True
    if complete:
        # Advance the watermark to the PostgreSQL server clock even when the
        # change set is empty. Otherwise the same final page would be fetched
        # again on every poll because the overlap watermark never moved.
        clock_sql = ("SELECT LOCALTIMESTAMP AS current_timestamp"
                     if "without time zone" in str(timestamp_type).lower()
                     else "SELECT CURRENT_TIMESTAMP AS current_timestamp")
        try:
            clock_row = con.execute(clock_sql).fetchone()
            clock_value = _cursor_timestamp(clock_row.get("current_timestamp")) if clock_row else None
            if clock_value and (max_timestamp is None or clock_value > max_timestamp):
                max_timestamp = clock_value
        except Exception:
            pass
        if last_cursor is None and cursor_ts and max_timestamp is None:
            max_timestamp = cursor_ts
    return rows, pages, complete, last_cursor, max_timestamp


def _trusted_internal_video_host(host):
    """Recognize local/private playback hosts or an explicit operator allowlist."""
    value = str(host or '').strip().strip('[]').casefold().rstrip('.')
    if not value:
        return False
    if value in {'localhost', 'localhost.localdomain'} or value.endswith(('.local', '.lan', '.internal', '.intranet', '.corp')):
        return True
    try:
        address = ipaddress.ip_address(value)
        return bool(address.is_private or address.is_loopback or address.is_link_local)
    except ValueError:
        pass
    allowed = {x.strip().casefold().rstrip('.') for x in os.getenv('DVP_STRATEGY_INTERNAL_VIDEO_HOSTS', '').split(',') if x.strip()}
    return value in allowed


def _video_id(row):
    """Prefer a valid institutional video_id and safely validate link_live.

    A non-YouTube playback URL is accepted alongside a valid ID only for local/
    private hosts or domains explicitly allowlisted in DVP_STRATEGY_INTERNAL_VIDEO_HOSTS.
    Arbitrary public hosts remain rejected. A recognized YouTube URL that explicitly
    conflicts with the stored ID fails closed to prevent downloading the wrong video.
    """
    ident=str(row.get('video_id') or '').strip()
    if ident and not VIDEO_ID.fullmatch(ident):
        return None
    url=str(row.get('link_live') or '').replace('\\','').strip()
    from_url=''
    if url:
        try:
            p=urlsplit(url);host=(p.hostname or '').lower();parts=p.path.strip('/').split('/')
            if p.scheme not in ('http','https') or p.username or p.password or not host:
                return None
            if host in ('youtube.com','www.youtube.com','m.youtube.com'):
                from_url=parse_qs(p.query).get('v',[''])[0] if p.path=='/watch' else (parts[1] if len(parts)==2 and parts[0] in ('live','shorts','embed') else '')
            elif host=='youtu.be' and len(parts)==1:
                from_url=parts[0]
            elif ident and _trusted_internal_video_host(host):
                from_url=''
            else:
                return None
        except ValueError:
            return None
    if from_url and not VIDEO_ID.fullmatch(from_url):
        return None
    if ident and from_url and ident!=from_url:
        return None
    return ident or from_url or None

def _first_record_value(record, names):
    if not isinstance(record,dict):return None
    indexed={str(k).casefold():v for k,v in record.items()}
    for name in names:
        value=indexed.get(name.casefold())
        if value is not None and str(value).strip() not in ('','-','—','null','None'):
            if name.casefold() in ('penumpang','kendaraan') and not re.search(r'\d',str(value)):continue
            return value
    return None


def normalize_video(r):
    raw_ident=r.get('id'); vid=_video_id(r)
    if raw_ident is None or isinstance(raw_ident,(dict,list,tuple,bytes,bytearray,memoryview)):
        raise ValueError('id sumber kosong atau bukan scalar')
    ident=str(raw_ident).strip()
    if not ident or len(ident)>256 or any(ord(ch)<32 for ch in ident):
        raise ValueError('id sumber tidak valid')
    # Institutional deployments use UUID, integer/bigint and text primary keys.
    # source_id is stored as TEXT locally, so preserve the exact scalar instead
    # of rejecting every valid non-UUID PostgreSQL row.
    if isinstance(raw_ident,uuid.UUID):
        ident=str(raw_ident)
    location_record=r.get('location_record') if isinstance(r.get('location_record'),dict) else {}
    location_raw=str(r.get('nama_lokasi') or location_record.get('nama_lokasi') or r.get('lokasi') or '').strip()[:200]
    try:
        from .metadata_normalization import normalize_location_name
        loc=normalize_location_name(location_raw)[:200]
    except Exception:
        loc=re.sub(r'\s+',' ',location_raw).strip()[:200]
    source_record=r.get('source_record') if isinstance(r.get('source_record'),dict) else {}
    location_record=r.get('location_record') if isinstance(r.get('location_record'),dict) else {}
    passenger_fields=('jumlah_penumpang','jumlah_penumpang_total','total_penumpang','penumpang_total','jml_penumpang','passenger_count','total_passengers','jumlah_orang','penumpang')
    vehicle_fields=('jumlah_kendaraan','jumlah_kendaraan_total','total_kendaraan','kendaraan_total','jml_kendaraan','vehicle_count','total_vehicles','vehicle_total','kendaraan')
    passenger_count=_first_record_value(source_record,passenger_fields)
    vehicle_count=_first_record_value(source_record,vehicle_fields)
    if passenger_count is None:passenger_count=_first_record_value(location_record,passenger_fields)
    if vehicle_count is None:vehicle_count=_first_record_value(location_record,vehicle_fields)
    # PostgreSQL DATE is already a calendar date. If the institution stores
    # `tanggal` as TIMESTAMP/TIMESTAMPTZ, derive its calendar day in WIB rather
    # than accidentally taking the UTC date near midnight.
    raw_day=r['tanggal'];day=raw_day
    if isinstance(raw_day,datetime):
        day=raw_day.astimezone(ZoneInfo('Asia/Jakarta')).date() if raw_day.tzinfo is not None else raw_day.date()
    elif isinstance(raw_day,str):
        text_day=raw_day.strip()
        if 'T' in text_day or ' ' in text_day:
            try:
                parsed_day=datetime.fromisoformat(text_day.replace('Z','+00:00'))
                day=parsed_day.astimezone(ZoneInfo('Asia/Jakarta')).date() if parsed_day.tzinfo is not None else parsed_day.date()
            except ValueError:
                raise ValueError('tanggal') from None
        else:
            try: day=date.fromisoformat(text_day[:10])
            except ValueError: raise ValueError('tanggal') from None
    if not isinstance(day,date):raise ValueError('tanggal')
    jam=r.get('jam'); instant=r.get('waktu');zone=None
    if isinstance(jam,str):
        try: jam=datetime.strptime(jam.strip()[:8],'%H:%M:%S').time() if len(jam.strip())>=8 else datetime.strptime(jam.strip()[:5],'%H:%M').time()
        except ValueError: jam=None
    if isinstance(instant,str):
        try: instant=datetime.fromisoformat(instant.replace('Z','+00:00'))
        except ValueError: instant=None
    # Supplied Strategi schema uses UTC offsets 7/8/9 for WIB/WITA/WIT.
    tz_raw=r.get('time_zone')
    try: tz_offset=int(str(tz_raw).strip()) if tz_raw not in (None,'') else None
    except (TypeError,ValueError): tz_offset=None
    zone={7:'WIB',8:'WITA',9:'WIT'}.get(tz_offset)
    if zone is None and jam and isinstance(instant,datetime) and instant.tzinfo:
        for z,label in [('Asia/Jakarta','WIB'),('Asia/Makassar','WITA'),('Asia/Jayapura','WIT')]:
            local=instant.astimezone(ZoneInfo(z))
            if local.date()==day and local.strftime('%H:%M')==jam.strftime('%H:%M'):zone=label;break
    title=str(r.get('video_title') or '')[:500]
    match=re.search(r'\b(WITA|WIB|WIT)\b',title,re.I)
    if zone is None and match:zone=match.group(1).upper()
    traffic_raw=(r.get('kondisi_lalu_lintas') or _first_record_value(source_record,('kondisi_lalu_lintas','kondisi_lalin','kondisi_traffic','traffic_condition','traffic','status_lalu_lintas','keterangan_lalu_lintas','kondisi_arus_lalu_lintas')))
    weather_raw=(r.get('kondisi_cuaca') or _first_record_value(source_record,('kondisi_cuaca','cuaca','weather_condition','weather')))
    management_raw=(r.get('rekayasa_lalu_lintas') or _first_record_value(source_record,('rekayasa_lalu_lintas','rekayasa_lalin','traffic_management','traffic_engineering')))
    from .metadata_normalization import normalize_traffic_condition
    traffic_raw_text=str(traffic_raw or '').strip()[:200] or None
    traffic_normalized=normalize_traffic_condition(traffic_raw_text)
    event={'location':loc,'date':day.isoformat(),'time':jam.strftime('%H:%M') if hasattr(jam,'strftime') else (str(jam)[:5] if jam else None),'timezone':zone,
           'traffic':traffic_raw_text,'traffic_raw':traffic_raw_text,'traffic_normalized':traffic_normalized,
           'weather':str(weather_raw or '').strip()[:500] or None,
           'traffic_engineering':str(management_raw or '').strip()[:500] or None}
    # Use the very same naming/identity contract as the WA and YouTube worker.
    # Preserve raw title and structured fields; do not manufacture title evidence.
    from ..api.routes_sources import _apply_canonical_youtube_identity
    candidate={'title':title,'video_id':vid,'report_metadata':event,'report_date':event['date'],
               'report_time':event['time'],'report_timezone':event['timezone']}
    _apply_canonical_youtube_identity(candidate,{'report_metadata':event,'source_origin':'strategy_postgresql'})
    # DB values are authoritative; blank metadata may be recovered from the YouTube title parser.
    monitoring=candidate.get('monitoring_metadata') or {}
    if not event['location']:
        event['location']=str(monitoring.get('location') or (candidate.get('node_identity') or {}).get('node_name') or '').strip()[:200]
    if not event['time'] and monitoring.get('time'): event['time']=monitoring.get('time')
    if not event['timezone'] and monitoring.get('timezone'): event['timezone']=monitoring.get('timezone')
    if event['traffic_normalized']=='Tidak Teridentifikasi' and monitoring.get('traffic_condition'):
        event['traffic_normalized']=normalize_traffic_condition(monitoring.get('traffic_condition'))
    naming={k:candidate.get(k) for k in ('canonical_title','standard_filename','standard_filename_status','node_identity','metadata_completeness_status','monitoring_metadata')}
    def json_safe(value):
        # Preserve the complete PostgreSQL source row without leaking credentials
        # from unknown future columns: JSONB is already a data record, and scalar
        # driver values are converted deterministically for SQLite revision history.
        if value is None or isinstance(value,(str,int,float,bool)):
            return value
        if isinstance(value,(bytes,bytearray,memoryview)):
            return {'binary_omitted':True,'size_bytes':len(value)}
        if isinstance(value,dict):
            sensitive=('password','passwd','token','secret','api_key','apikey','authorization','cookie','credential')
            return {str(k):json_safe(v) for k,v in value.items() if not any(term in str(k).lower() for term in sensitive)}
        if isinstance(value,(list,tuple)):
            return [json_safe(v) for v in value]
        if isinstance(value,(date,datetime)):
            return value.isoformat()
        return str(value)
    if passenger_count is not None:event['passengers']=json_safe(passenger_count)
    if vehicle_count is not None:event['vehicles']=json_safe(vehicle_count)
    if passenger_count is not None or vehicle_count is not None:
        event['official_statistics']={k:json_safe(v) for k,v in (('passengers',passenger_count),('vehicles',vehicle_count)) if v is not None}
    payload={'event':event,'naming':naming,'video_id':vid,'source_id':ident,
        'location_id':json_safe(r.get('id_lokasi_livestreaming')),
        'source_location':location_raw, 'location_normalized':loc, 'title':title,
        'description':json_safe(r.get('description')), 'video_description':json_safe(r.get('video_description')),
        'category':json_safe(r.get('category')), 'person_in_charge':json_safe(r.get('person_in_charge')),
        'eselon_terkait':json_safe(r.get('eselon_terkait')), 'account_id':json_safe(r.get('id_akun_livestreaming')),
        'channel_id':str(r.get('video_channel_id') or '')[:128], 'upt':str(r.get('upt') or '')[:128],
        'live_status':json_safe(r.get('video_status_live')), 'video_published_at':json_safe(r.get('video_published_at')),
        'video_streaming_schedule':json_safe(r.get('video_streaming_schedule')), 'time_zone_offset':tz_offset,
        'is_download':json_safe(r.get('is_download')), 'file_upload':json_safe(r.get('file_upload')),
        'created_at':json_safe(r.get('created_at')), 'updated_at':json_safe(r.get('updated_at')),
        'weather':str(r.get('kondisi_cuaca') or '')[:500],
        'reported_traffic':str(traffic_raw or '')[:200],
        'traffic_management':str(management_raw or '')[:500],
        'link_live':str(r.get('link_live') or '')[:2000],
        'event_instant':instant.isoformat() if isinstance(instant,datetime) else json_safe(instant),
        'deleted':r.get('deleted_at') is not None,
        'source_record':json_safe(r.get('source_record') or {}),
        'location_record':json_safe(r.get('location_record') or {})}
    return payload

def has_video(c,vid):
    # Both downloader metadata generations and explicit imported video IDs.
    fields=('video_id','youtube_video_id','source_video_id','youtube_id')
    expressions=[f"CASE WHEN json_valid({column}) THEN json_extract({column},'$.{field}') END=?" for column in ('source_meta_json','metadata_json') for field in fields]
    return bool(c.execute('SELECT 1 FROM source_videos WHERE '+' OR '.join(expressions)+' LIMIT 1',(vid,)*len(expressions)).fetchone())

def _strategy_event_identity(value):
    """Return strict canonical (node,date,HH:MM); incomplete evidence is not guessed."""
    event=(value or {}).get('event') or {}
    node=str(event.get('location') or '').strip()
    day=str(event.get('date') or '')[:10]
    clock=str(event.get('time') or '')
    try:
        date.fromisoformat(day)
    except (TypeError,ValueError):
        return None
    match=re.search(r'(?<!\d)([01]?\d|2[0-3])[:.]([0-5]\d)(?!\d)',clock)
    if not node or not match:
        return None
    key=_name_key(node)
    if not key:
        return None
    return key,day,f"{int(match.group(1)):02d}:{match.group(2)}"


def _find_strategy_event_duplicate(c,p,source):
    identity=_strategy_event_identity(p)
    if not identity:
        return None
    node_key,event_date,event_time=identity
    rows=c.execute("""SELECT source_id,video_id,location_raw,location_normalized,title,updated
        FROM uaip_strategy_source_records
        WHERE source=? AND event_date=? AND substr(COALESCE(event_time,''),1,5)=?
          AND deleted=0 AND source_id<>?
        ORDER BY updated DESC LIMIT 500""",
        (source,event_date,event_time,str(p.get('source_id') or ''))).fetchall()
    for row in rows:
        existing_key=_name_key(row['location_normalized'] or row['location_raw'] or '')
        if existing_key==node_key and str(row['video_id'] or '') != str(p.get('video_id') or ''):
            return dict(row)
    return None


def _hold_strategy_duplicate(c,p,source,existing,identity):
    _schema(c)
    now=time.time();event=(p.get('event') or {})
    evidence={
        'candidate_source_id':str(p.get('source_id') or ''),
        'existing_source_id':str(existing.get('source_id') or ''),
        'candidate_video_id':str(p.get('video_id') or ''),
        'existing_video_id':str(existing.get('video_id') or ''),
        'node':event.get('location'),'date':identity[1],'time':identity[2],
        'weekday':date.fromisoformat(identity[1]).strftime('%A'),
        'policy':'Same canonical node + local calendar date + HH:MM; candidate is held before source download job creation.'}
    c.execute("""INSERT OR IGNORE INTO uaip_strategy_duplicate_reviews
        (source,candidate_source_id,existing_source_id,candidate_video_id,existing_video_id,node_name,event_date,event_time,status,evidence_json,created_at)
        VALUES(?,?,?,?,?,?,?,?,'pending',?,?)""",
        (source,str(p.get('source_id') or ''),str(existing.get('source_id') or ''),str(p.get('video_id') or ''),
         str(existing.get('video_id') or ''),str(event.get('location') or ''),identity[1],identity[2],
         json.dumps(evidence,ensure_ascii=False),now))
    row=c.execute("SELECT id,status FROM uaip_strategy_duplicate_reviews WHERE source=? AND candidate_source_id=?",
                  (source,str(p.get('source_id') or ''))).fetchone()
    return {'decision':'hold' if row and row['status']=='pending' else (row['status'] if row else 'hold'),
            'review_id':int(row['id']) if row else None,
            'existing_source_id':str(existing.get('source_id') or ''),
            'existing_video_id':str(existing.get('video_id') or '')}


def list_duplicate_reviews(limit=200):
    c=db.get_conn();_schema(c);limit=max(1,min(1000,int(limit)))
    rows=c.execute("""SELECT r.*,c.title AS candidate_title,e.title AS existing_title,
        c.location_raw AS candidate_location,e.location_raw AS existing_location
        FROM uaip_strategy_duplicate_reviews r
        LEFT JOIN uaip_strategy_source_records c ON c.source=r.source AND c.source_id=r.candidate_source_id
        LEFT JOIN uaip_strategy_source_records e ON e.source=r.source AND e.source_id=r.existing_source_id
        ORDER BY CASE r.status WHEN 'pending' THEN 0 ELSE 1 END,r.created_at DESC LIMIT ?""",(limit,)).fetchall()
    counts={row['status']:int(row['n']) for row in c.execute(
        "SELECT status,COUNT(*) n FROM uaip_strategy_duplicate_reviews GROUP BY status").fetchall()}
    result=[]
    for row in rows:
        item=dict(row)
        try:item['evidence']=json.loads(item.pop('evidence_json') or '{}')
        except (TypeError,ValueError):item['evidence']={}
        result.append(item)
    return {'items':result,'counts':counts,
            'policy':'Exact canonical node + source-local date + HH:MM; held before video source discovery/download.'}


def decide_duplicate_review(review_id,decision,note=''):
    decision=str(decision or '').strip().lower()
    if decision not in {'approve','reject'}:raise ValueError('Keputusan harus approve atau reject.')
    from . import multipc
    if not is_reader():raise PermissionError('Hanya coordinator/reader Strategi aktif yang dapat memutuskan review sumber DB.')
    c=db.get_conn();_schema(c)
    review=c.execute('SELECT * FROM uaip_strategy_duplicate_reviews WHERE id=?',(int(review_id),)).fetchone()
    if not review:raise FileNotFoundError('Review duplikat sumber DB tidak ditemukan.')
    if review['status']!='pending':return {'review_id':int(review_id),'status':review['status'],'unchanged':True}
    scheduled=[];dispatch_state='rejected'
    with db.transaction() as conn:
        current=conn.execute('SELECT * FROM uaip_strategy_duplicate_reviews WHERE id=?',(int(review_id),)).fetchone()
        if not current or current['status']!='pending':
            return {'review_id':int(review_id),'status':current['status'] if current else 'missing','unchanged':True}
        if decision=='approve':
            source_row=conn.execute('SELECT normalized_payload_json FROM uaip_strategy_source_records WHERE source=? AND source_id=?',
                                    (current['source'],current['candidate_source_id'])).fetchone()
            if not source_row:raise FileNotFoundError('Payload sumber tidak tersedia; review tidak diubah.')
            payload=json.loads(source_row['normalized_payload_json'] or '{}')
            cfg,_pw=_credentials()
            dispatch_state=_dispatch(conn,payload,cfg,scheduled,allow_event_duplicate=True)
            if dispatch_state not in {'queued','existing_job','existing_video'}:
                raise RuntimeError(f'Kandidat tidak dapat dilepas ke pipeline: {dispatch_state}')
            status='approved'
            conn.execute('UPDATE uaip_strategy_inbox SET state=?,updated=? WHERE source=? AND source_id=?',
                         (dispatch_state,time.time(),current['source'],current['candidate_source_id']))
        else:
            status='rejected'
            conn.execute('UPDATE uaip_strategy_inbox SET state=?,updated=? WHERE source=? AND source_id=?',
                         ('duplicate_rejected',time.time(),current['source'],current['candidate_source_id']))
        conn.execute("UPDATE uaip_strategy_duplicate_reviews SET status=?,reviewed_at=?,reviewer_note=? WHERE id=? AND status='pending'",
                     (status,time.time(),str(note or '')[:1000],int(review_id)))
    if scheduled:
        try:
            from ..api.routes_sources import _schedule_report_video_job
            for job_id in scheduled:_schedule_report_video_job(job_id)
        except Exception:
            _LOG.exception('Strategi duplicate review: job tersimpan tetapi penjadwalan langsung gagal; recovery akan mengambil job persisten.')
    try:
        from . import telegram_alerts
        action='disetujui untuk tetap diunduh/diproses' if decision=='approve' else 'ditolak sebagai duplikat (data sumber tetap disimpan)'
        telegram_alerts.enqueue_message(
            f"[KEPUTUSAN DUPLIKAT SUMBER DB] {review['node_name']} · {review['event_date']} · {review['event_time']}\n"
            f"Video kandidat {review['candidate_video_id']} dibandingkan dengan {review['existing_video_id']}: {action}.\n"
            f"Catatan: {note or '—'}",dedupe_key=f"strategy-duplicate-review-{review_id}-{status}")
    except Exception:pass
    return {'review_id':int(review_id),'status':status,'decision':decision,'dispatch_state':dispatch_state,
            'candidate_video_id':review['candidate_video_id'],'existing_video_id':review['existing_video_id']}


def _strategy_priority_details(payload, registry=None):
    event = (payload or {}).get('event') or {}
    naming = (payload or {}).get('naming') or {}
    values = [event.get('location'), (payload or {}).get('source_location'),
              (payload or {}).get('title'), naming.get('canonical_title'),
              naming.get('standard_filename')]
    try:
        from . import monitoring_dashboard
        registry = registry or monitoring_dashboard.config()
        rank = int(monitoring_dashboard.priority_rank_for_values(*values, cfg=registry))
        matched = monitoring_dashboard.registered_nodes_for_values(*values, cfg=registry)
        critical_keys = {monitoring_dashboard.key(x) for x in registry.get('critical', [])}
        priority_keys = {monitoring_dashboard.key(x) for x in registry.get('priority', [])}
        critical_nodes = [x for x in matched if monitoring_dashboard.key(x) in critical_keys]
        priority_nodes = [x for x in matched if monitoring_dashboard.key(x) in priority_keys]
        tier = 'critical' if rank == 0 else 'priority' if rank < 999 else 'normal'
        selected = critical_nodes or priority_nodes
        return {'priority_rank': rank, 'priority_tier': tier,
                'priority_nodes': selected[:8], 'matched_nodes': matched[:12]}
    except Exception:
        return {'priority_rank': 999, 'priority_tier': 'normal',
                'priority_nodes': [], 'matched_nodes': []}


def _dispatch(c,p,cfg,scheduled_job_ids=None,allow_event_duplicate=False,priority_cfg=None):
    if p['deleted']:return 'source_deleted'
    if not p['video_id'] or not p['event']['location']:return 'invalid_identity'
    if not cfg['rights_confirmed']:return 'metadata_only'
    from . import multipc
    vid=p['video_id'];e=p['event']
    if c.execute('SELECT 1 FROM source_video_jobs WHERE video_id=? LIMIT 1',(vid,)).fetchone():return 'existing_job'
    if has_video(c,vid):return 'existing_video'
    # Apply event-level duplicate admission at the coordinator before handing
    # a candidate to another PC; otherwise an exact duplicate could be offered
    # to a remote owner before the shared source registry catches it.
    if not allow_event_duplicate:
        identity=_strategy_event_identity({'event':e})
        existing=_find_strategy_event_duplicate(c,p,_source(cfg))
        if existing and identity:
            held=_hold_strategy_duplicate(c,p,_source(cfg),existing,identity)
            if held.get('decision')=='hold':
                try:
                    from . import telegram_alerts
                    telegram_alerts.enqueue_message(
                        f"[REVIEW DUPLIKAT SUMBER DB] {e.get('location')} · {identity[1]} · {identity[2]}\n"
                        f"Video kandidat {vid} sama identitas kejadian dengan data sumber {held.get('existing_source_id')} / video {held.get('existing_video_id')}.\n"
                        "Job unduhan belum dibuat. Tidak ada data yang dihapus. Review tersedia di AI Analysis → Duplikasi → Review sumber DB.",
                        dedupe_key=f"strategy-db-event-duplicate-{p.get('source_id')}-{held.get('existing_source_id')}")
                except Exception:pass
                return 'duplicate_review_pending'
            if held.get('decision')=='rejected':return 'duplicate_rejected'
    if not multipc.allows(e['location']):
        return 'offered' if multipc.offer(vid,e,True) else 'ownership_conflict'
    jid='strategy_'+hashlib.sha256(vid.encode()).hexdigest()[:24];stamp=datetime.now(timezone.utc).isoformat()
    priority=_strategy_priority_details(p,priority_cfg)
    row=dict(job_id=jid,video_id=vid,report_metadata=e,report_date=e['date'],rights_confirmed=True,download_quality=1080,max_channel_playlists=0,source='strategy_postgresql',source_origin='strategy_postgresql',source_manager_type='strategy_postgresql',strategy_source_id=p['source_id'],strategy_title=p.get('title'),strategy_naming=p.get('naming'),strategy_source_record=p.get('source_record') or {},strategy_location_record=p.get('location_record') or {},official_statistics=e.get('official_statistics') or {},**priority,created_from_report=True,status='queued_source_discovery',stage='Strategi: verifikasi metadata video berizin',created_at=stamp,updated_at=stamp)
    cur=c.execute('INSERT OR IGNORE INTO source_video_jobs(job_id,video_id,status,payload_json,created_at,updated_at) VALUES(?,?,?,?,?,?)',(jid,vid,row['status'],json.dumps(row,ensure_ascii=False),stamp,stamp))
    if cur.rowcount and scheduled_job_ids is not None: scheduled_job_ids.append(jid)
    return 'queued' if cur.rowcount else 'existing_job'

def _dispatch_pending_local_inbox(c, src, cfg, scheduled_job_ids=None, limit=100, priority_cfg=None):
    """Resume locally persisted Strategy candidates after rights/ownership changes.

    This path does not need to reconnect to PostgreSQL. It is intentionally
    bounded so a large historical inbox cannot monopolize the SQLite writer.
    """
    if not cfg.get("rights_confirmed"):
        return {}
    retry_before=time.time()-300.0
    try:
        from . import monitoring_dashboard
        priority_cfg = priority_cfg or monitoring_dashboard.config()
        priority_order, priority_params = monitoring_dashboard.priority_sql_order_clause('payload', priority_cfg)
    except Exception:
        priority_cfg = {'nodes': [], 'priority': [], 'critical': [], 'aliases': {}}
        priority_order, priority_params = '999', []
    try:
        rows=c.execute(
            "SELECT source_id,payload FROM uaip_strategy_inbox WHERE source=? "
            "AND state IN ('metadata_only','offered','ownership_conflict') "
            "AND COALESCE(dispatch_checked_at,0)<=? "
            f"ORDER BY {priority_order}, COALESCE(dispatch_checked_at,0) ASC,updated DESC LIMIT ?",
            (src,retry_before,*priority_params,max(1,min(int(limit),500)))
        ).fetchall()
    except sqlite3.Error:
        return {}
    counts={}
    for row in rows:
        try:
            payload=json.loads(row["payload"] or "{}")
            state=_dispatch(c,payload,cfg,scheduled_job_ids)
            c.execute("UPDATE uaip_strategy_inbox SET dispatch_checked_at=? WHERE source=? AND source_id=?",
                      (time.time(),src,str(row["source_id"])))
            counts[state]=counts.get(state,0)+1
        except (TypeError,ValueError,KeyError):
            counts["invalid_local_candidate"]=counts.get("invalid_local_candidate",0)+1
    return counts


def sync_once():
    global _NEXT,_FAILURES,_EVENT_DATE_CACHE_AT
    sync_started=time.monotonic()
    timings={}
    if not is_reader():return {'ok':False,'reason':'coordinator_only','message':_ERROR_HELP['coordinator_only']}
    from . import multipc
    cluster_cfg=multipc.configuration();initial_authority=None
    if cluster_cfg['mode']=='folder':
        from . import coordinator_lease
        initial_authority=coordinator_lease.current(cluster_cfg)
        if initial_authority.get('owner')!=cluster_cfg['self'] or initial_authority.get('state')!='active':
            return {'ok':False,'reason':'coordinator_only','message':_ERROR_HELP['coordinator_only']}
    if not _LOCK.acquire(False):return {'ok':False,'reason':'busy','message':_ERROR_HELP['busy']}
    stage='configuration'
    try:
        local_prepare_started=time.monotonic()
        cfg,pw=_credentials();src=_source(cfg);a,b=_window(cfg);win=a.isoformat()+'|'+b.isoformat()+'|keyset-ascending-v2';stage='local_import';c=db.get_conn();_schema(c)
        old=c.execute('SELECT * FROM uaip_strategy_cursor WHERE source=?',(src,)).fetchone()
        old_state=dict(old) if old else {}
        same_window=bool(old_state and old_state.get('window')==win)
        timings['local_prepare_ms']=round((time.monotonic()-local_prepare_started)*1000,1)
        master_due=not old_state or time.time()-float(old_state.get('master_at') or 0)>=MASTER_REFRESH_SECONDS
        rows=[]; scan_complete=False; page_cursor=None; queued_job_ids=[]
        pages_read=0; sync_mode='full_scan'; incremental_info=None
        scan_max_updated_at=(old_state.get('scan_max_updated_at') if same_window else None)
        delta_cursor=None; delta_max_updated_at=None
        stage='connection'
        postgres_started=time.monotonic()
        cached_schema=_schema_cache_get(src)
        cached_incremental=_incremental_timestamp_column(cached_schema) if cached_schema else None
        cached_full_scan_complete=bool(same_window and float(old_state.get('full_scan_complete_at') or 0)>0)
        cached_full_reconcile_at=float(old_state.get('full_reconcile_at') or 0) if same_window else 0.0
        skip_remote_cycle=bool(
            cached_schema is not None and cached_full_scan_complete and not cached_incremental
            and not master_due and time.time()-cached_full_reconcile_at<FALLBACK_RECONCILE_SECONDS
        )
        connect_started=time.monotonic()
        connection_context=_CachedReadOnlyConnection() if skip_remote_cycle else _connect(cfg,pw)
        with connection_context as con:
            timings['connect_ms']=round((time.monotonic()-connect_started)*1000,1)
            timings['connection_skipped_cached_idle']=skip_remote_cycle
            stage='read_only';_verify_read_only(con)
            schema_started=time.monotonic();stage='schema_discovery';schema,schema_cache_hit=_schema_for_sync(con,src)
            timings['schema_discovery_ms']=round((time.monotonic()-schema_started)*1000,1)
            timings['schema_cache_hit']=schema_cache_hit
            incremental_info=_incremental_timestamp_column(schema)
            timings['postgres_index_health']=schema.get('index_health') or {}
            if not incremental_info and schema.get('discovered'):
                candidate_timestamp=(schema.get('mapping') or {}).get('updated_at') or (schema.get('mapping') or {}).get('created_at')
                if candidate_timestamp:
                    timings['postgres_index_recommendation']=(
                        f'Tinjau indeks B-tree pada public.mst_live_streaming '
                        f'({candidate_timestamp}, id); tanpa indeks timestamp, sinkronisasi memakai rekonsiliasi penuh berkala.'
                    )
                else:
                    timings['postgres_index_recommendation']=(
                        'Tidak ditemukan kolom timestamp perubahan yang cocok; sinkronisasi memakai rekonsiliasi penuh berkala.'
                    )
            now_epoch=time.time()
            full_scan_complete=bool(same_window and float(old_state.get('full_scan_complete_at') or 0)>0)
            delta_incomplete=bool(same_window and old_state.get('delta_cursor_updated_at') and old_state.get('delta_cursor_id'))
            full_reconcile_at=float(old_state.get('full_reconcile_at') or 0) if same_window else 0.0
            reconcile_interval=FULL_RECONCILE_SECONDS if incremental_info else FALLBACK_RECONCILE_SECONDS
            if full_scan_complete and delta_incomplete and incremental_info:
                sync_mode='incremental'
            elif full_scan_complete and now_epoch-full_reconcile_at<reconcile_interval:
                if incremental_info:
                    sync_mode='incremental'
                else:
                    sync_mode='idle_cached'
            else:
                sync_mode='full_scan'
                page_cursor=(old_state if same_window and not full_scan_complete else None)
                scan_max_updated_at=(old_state.get('scan_max_updated_at') if page_cursor else None)
            master_started=time.monotonic();stage='master_select'
            master=con.execute(schema['master_sql']).fetchall() if master_due and schema['master_sql'] else ([] if master_due else None)
            timings['master_select_ms']=round((time.monotonic()-master_started)*1000,1)
            if master is not None and len(master)>1000:raise ValueError('Master lebih dari 1000')
            video_started=time.monotonic();stage='video_select'
            window_args=_window_query_args(schema,a,b)
            if sync_mode=='full_scan':
                mapping=schema.get('mapping') or {}
                date_col=mapping.get('tanggal') or 'tanggal'; id_col=mapping.get('id') or 'id'
                types=(schema.get('column_types') or {}).get('mst_live_streaming') or {}
                date_type=types.get(date_col,'date'); id_type=types.get(id_col,'text')
                qualified_date=f's.{_qident(date_col)}'; qualified_id=f's.{_qident(id_col)}'
                for _page in range(MAX_PAGES_PER_SYNC):
                    sql=schema['video_sql'];args=list(window_args)
                    if page_cursor and page_cursor.get('cursor_date') is not None:
                        cursor_date=_keyset_date_parameter(page_cursor['cursor_date'],date_type)
                        cursor_id=_keyset_id_parameter(page_cursor.get('cursor_id'),id_type)
                        sql+=f' AND ({qualified_date},{qualified_id}) > (%s,%s)';args.extend([cursor_date,cursor_id])
                    page=con.execute(sql+f' ORDER BY {qualified_date} ASC, {qualified_id} ASC LIMIT {PAGE_LIMIT}',args).fetchall()
                    pages_read+=1;rows.extend(page)
                    if incremental_info:
                        timestamp_key=incremental_info[0]
                        for item in page:
                            value=_cursor_timestamp(item.get(timestamp_key))
                            if value and (scan_max_updated_at is None or value>scan_max_updated_at):
                                scan_max_updated_at=value
                    if len(page)<PAGE_LIMIT:
                        scan_complete=True
                        break
                    last=page[-1]
                    page_cursor={'cursor_date':_keyset_date_value(last.get('tanggal'),date_type),
                                 'cursor_id':str(last.get('id'))}
            elif sync_mode=='incremental' and incremental_info:
                timestamp_key,timestamp_column,_timestamp_type=incremental_info
                rows,pages_read,scan_complete,delta_cursor,delta_max_updated_at = _select_delta_pages(
                    con,schema,timestamp_key,timestamp_column,old_state if same_window else {},
                    timestamp_type=_timestamp_type,base_args=window_args
                )
            else:
                scan_complete=True
            timings['video_select_ms']=round((time.monotonic()-video_started)*1000,1)
            timings['sync_mode']=sync_mode
            timings['pages_read']=pages_read
        timings['postgres_total_ms']=round((time.monotonic()-postgres_started)*1000,1)
        if _STOP.is_set():return {'ok':False,'reason':'shutdown','timings_ms':{**timings,'total_ms':round((time.monotonic()-sync_started)*1000,1)}}
        # A lease can change while the read-only PostgreSQL SELECT is running.
        # Recheck the same coordinator fencing term before any local import/dispatch.
        if not is_reader():return {'ok':False,'reason':'authority_changed','stage':'local_import','message':'Lease koordinator berubah selama pembacaan; hasil SELECT dibuang dan akan dibaca ulang oleh authority aktif.'}
        if initial_authority is not None:
            current_authority=coordinator_lease.current(cluster_cfg)
            if current_authority.get('owner')!=cluster_cfg['self'] or int(current_authority.get('fence') or 0)!=int(initial_authority.get('fence') or 0):
                return {'ok':False,'reason':'authority_changed','stage':'local_import','message':'Fencing token berubah selama pembacaan; tidak ada metadata yang ditulis.'}
        # CPU-heavy title normalization must not hold SQLite's writer lock or Multi-PC lock.
        stage='normalize'
        normalized=[]; rejected=0; unchanged_rows=0; changed_event_dates=set(); rejected_reasons={}
        timings['source_rows_received']=len(rows)
        timings['query_window']={'date_from':a.date().isoformat(),'date_to_inclusive':(b-timedelta(days=1)).date().isoformat(),
                                 'future_days':int(cfg.get('future_days',DEFAULT_CONFIG['future_days'])) if not cfg.get('date_from') else 0}
        schema_types=(schema.get('column_types') or {}).get('mst_live_streaming') or {}
        timings['postgres_source_key_types']={'id':schema_types.get((schema.get('mapping') or {}).get('id') or 'id'),
                                               'tanggal':schema_types.get((schema.get('mapping') or {}).get('tanggal') or 'tanggal')}
        normalize_started=time.monotonic()
        for r in rows:
            if _STOP.is_set():return {'ok':False,'reason':'shutdown'}
            try:normalized.append(normalize_video(r))
            except (ValueError,TypeError,KeyError,AttributeError,OverflowError) as exc:
                rejected+=1
                reason=f'{type(exc).__name__}: {str(exc)[:100]}'
                rejected_reasons[reason]=rejected_reasons.get(reason,0)+1
        timings['normalize_ms']=round((time.monotonic()-normalize_started)*1000,1)
        node_cfg = None
        try:
            from . import monitoring_dashboard
            node_cfg = monitoring_dashboard.config()
            normalized.sort(key=lambda item: (
                monitoring_dashboard.priority_rank_for_values(
                    (item.get('event') or {}).get('location'), item.get('source_location'), item.get('title'),
                    (item.get('naming') or {}).get('canonical_title'),
                    (item.get('naming') or {}).get('standard_filename'), cfg=node_cfg),
                str((item.get('event') or {}).get('date') or ''),
                str((item.get('event') or {}).get('time') or ''),
                str(item.get('source_id') or '')))
        except Exception:
            node_cfg = {'nodes': [], 'priority': [], 'critical': [], 'aliases': {}}
        timings['normalized_rows']=len(normalized)
        timings['rows_with_video_id']=sum(1 for item in normalized if item.get('video_id'))
        timings['rows_without_video_id']=max(0,len(normalized)-timings['rows_with_video_id'])
        if rejected_reasons:timings['rejected_metadata_reasons']=rejected_reasons
        # Recheck authority after the potentially long normalization phase.
        if not is_reader():return {'ok':False,'reason':'authority_changed','stage':'local_import'}
        if initial_authority is not None:
            current_authority=coordinator_lease.current(cluster_cfg)
            if current_authority.get('owner')!=cluster_cfg['self'] or int(current_authority.get('fence') or 0)!=int(initial_authority.get('fence') or 0):
                return {'ok':False,'reason':'authority_changed','stage':'local_import'}
        # Only local writes after read-only transaction has closed. Persist page before dispatch.
        stage='local_import'
        local_import_started=time.monotonic()
        multipc._LOCK.acquire() # same lock order as snapshot/offer
        lock_held=True
        try:
            c.execute('BEGIN IMMEDIATE')
        except BaseException:
            multipc._LOCK.release();raise
        try:
            if master is not None:
                master_stamp=time.time()
                normalized_master=normalize_master(master)
                for location_row in master:
                    try:
                        from .metadata_normalization import normalize_location_name
                        raw_name=str(location_row.get('nama_lokasi') or '').strip()
                        normalized_name=normalize_location_name(raw_name)
                        location_id=str(location_row.get('id'))
                        source_record=location_row.get('source_record') if isinstance(location_row.get('source_record'),dict) else {}
                        def _loc_scalar(value):
                            if value is None:return None
                            if isinstance(value,(dict,list,tuple)):return json.dumps(value,ensure_ascii=False,default=str)
                            return str(value)[:500]
                        c.execute('''INSERT INTO uaip_strategy_location_records
                            (source,location_id,name_raw,name_normalized,category,latitude,longitude,order_simpul,
                             created_at,created_by,updated_at,updated_by,source_record_json,updated)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                            ON CONFLICT(source,location_id) DO UPDATE SET name_raw=excluded.name_raw,
                             name_normalized=excluded.name_normalized,category=excluded.category,latitude=excluded.latitude,
                             longitude=excluded.longitude,order_simpul=excluded.order_simpul,created_at=excluded.created_at,
                             created_by=excluded.created_by,updated_at=excluded.updated_at,updated_by=excluded.updated_by,
                             source_record_json=excluded.source_record_json,updated=excluded.updated''',
                            (src,location_id,raw_name,normalized_name,_loc_scalar(location_row.get('kategori')),
                             float(location_row['latitude']) if location_row.get('latitude') is not None else None,
                             float(location_row['longitude']) if location_row.get('longitude') is not None else None,
                             int(location_row['order_simpul']) if location_row.get('order_simpul') is not None else None,
                             _loc_scalar(location_row.get('created_at')),_loc_scalar(location_row.get('created_by')),
                             _loc_scalar(location_row.get('updated_at')),_loc_scalar(location_row.get('updated_by')),
                             json.dumps(source_record,ensure_ascii=False,default=str),master_stamp))
                    except (TypeError,ValueError,OverflowError):
                        continue
                master_payload=json.dumps(normalized_master,ensure_ascii=False,sort_keys=True,separators=(',',':'))
                master_hash=hashlib.sha256(master_payload.encode('utf8')).hexdigest()
                c.execute('INSERT OR IGNORE INTO uaip_strategy_master_revisions(source,payload_hash,payload,first_seen) VALUES(?,?,?,?)',(src,master_hash,master_payload,time.time()))
                apply_master(c,normalized_master)
            counts={'invalid_metadata':rejected} if rejected else {}
            for index,p in enumerate(normalized):
                if index and index % LOCAL_IMPORT_CHUNK_SIZE == 0:
                    # Commit bounded chunks so daily reads and unrelated local
                    # writers are not held behind a single 2,500-row transaction.
                    c.execute('COMMIT')
                    multipc._LOCK.release();lock_held=False
                    multipc._LOCK.acquire();lock_held=True
                    if not is_reader():
                        raise StrategyConfigError('authority_changed','Lease koordinator berubah saat impor bertahap; chunk yang sudah commit aman dan cursor belum dimajukan.')
                    if initial_authority is not None:
                        current_authority=coordinator_lease.current(cluster_cfg)
                        if current_authority.get('owner')!=cluster_cfg['self'] or int(current_authority.get('fence') or 0)!=int(initial_authority.get('fence') or 0):
                            raise StrategyConfigError('authority_changed','Fencing token berubah saat impor bertahap; chunk yang sudah commit aman dan cursor belum dimajukan.')
                    c.execute('BEGIN IMMEDIATE')
                stamp_now=time.time()
                dispatch_state=_dispatch(c,p,cfg,queued_job_ids,priority_cfg=node_cfg);counts[dispatch_state]=counts.get(dispatch_state,0)+1
                payload_json=json.dumps(p,ensure_ascii=False,sort_keys=True,separators=(',',':'))
                payload_hash=hashlib.sha256(payload_json.encode('utf8')).hexdigest()
                previous=c.execute('SELECT state,payload_hash FROM uaip_strategy_inbox WHERE source=? AND source_id=?',(src,p['source_id'])).fetchone()
                # Dispatch is still evaluated for every candidate so a rights
                # change or recovered missing job can be handled. Unchanged source
                # payloads, however, do not rewrite revisions/inbox/traffic rows.
                if previous and previous['payload_hash']==payload_hash:
                    unchanged_rows+=1
                    continue
                event=p.get('event') or {}
                location=str(event.get('location') or '').strip()[:200]
                event_date=str(event.get('date') or '')[:10]
                if re.fullmatch(r'\d{4}-\d{2}-\d{2}',event_date):
                    changed_event_dates.add(event_date)
                event_time=str(event.get('time') or '')[:5] or None
                raw_traffic=str(event.get('traffic') or '').strip()[:200] or None
                if location and re.fullmatch(r'\d{4}-\d{2}-\d{2}',event_date):
                    from .metadata_normalization import normalize_traffic_condition
                    normalized_traffic=normalize_traffic_condition(raw_traffic)
                    c.execute('''INSERT INTO uaip_strategy_traffic_conditions
                        (source,source_id,location,location_key,event_date,event_time,traffic_raw,traffic_normalized,traffic_management,deleted,updated)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(source,source_id) DO UPDATE SET location=excluded.location,location_key=excluded.location_key,
                        event_date=excluded.event_date,event_time=excluded.event_time,traffic_raw=excluded.traffic_raw,
                        traffic_normalized=excluded.traffic_normalized,traffic_management=excluded.traffic_management,
                        deleted=excluded.deleted,updated=excluded.updated''',
                        (src,p['source_id'],location,_name_key(location),event_date,event_time,raw_traffic,normalized_traffic,
                         str(event.get('traffic_engineering') or '')[:500] or None,int(bool(p.get('deleted'))),stamp_now))
                c.execute('INSERT OR IGNORE INTO uaip_strategy_inbox_revisions(source,source_id,payload_hash,payload,first_seen) VALUES(?,?,?,?,?)',(src,p['source_id'],payload_hash,payload_json,stamp_now))
                # Dispatch state is the first-ingest decision and is immutable.
                stable_state=previous['state'] if previous else dispatch_state
                c.execute('''INSERT INTO uaip_strategy_inbox
                    (source,source_id,video_id,payload,state,updated,payload_hash)
                    VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(source,source_id) DO UPDATE SET video_id=excluded.video_id,
                    payload=excluded.payload,updated=excluded.updated,payload_hash=excluded.payload_hash''',
                    (src,p['source_id'],p['video_id'],payload_json,stable_state,stamp_now,payload_hash))
                ev=p.get('event') or {}; sr=p.get('source_record') or {}; lr=p.get('location_record') or {}
                def _scalar(v):
                    if v is None:return None
                    if isinstance(v,(dict,list,tuple)):return json.dumps(v,ensure_ascii=False,default=str)
                    return str(v)[:4000]
                cols=('source','source_id','video_id','event_date','event_time','timezone','timezone_offset','location_id','location_raw','location_normalized','upt','category','person_in_charge','eselon_terkait','title','description','video_description','link_live','channel_id','video_status','video_published_at','video_schedule','weather_raw','traffic_raw','traffic_normalized','traffic_management','is_download','deleted','source_record_json','location_record_json','normalized_payload_json','updated')
                vals=(src,p['source_id'],p.get('video_id'),ev.get('date'),ev.get('time'),ev.get('timezone'),p.get('time_zone_offset'),_scalar(p.get('location_id')),p.get('source_location'),p.get('location_normalized'),p.get('upt'),_scalar(p.get('category')),_scalar(p.get('person_in_charge')),_scalar(p.get('eselon_terkait')),p.get('title'),_scalar(p.get('description')),_scalar(p.get('video_description')),p.get('link_live'),p.get('channel_id'),_scalar(p.get('live_status')),_scalar(p.get('video_published_at')),_scalar(p.get('video_streaming_schedule')),p.get('weather'),p.get('reported_traffic'),ev.get('traffic_normalized'),p.get('traffic_management'),_scalar(p.get('is_download')),int(bool(p.get('deleted'))),json.dumps(sr,ensure_ascii=False,default=str),json.dumps(lr,ensure_ascii=False,default=str),payload_json,stamp_now)
                placeholders=','.join('?' for _ in cols)
                updates=','.join(f'{col}=excluded.{col}' for col in cols if col not in ('source','source_id'))
                c.execute(f"INSERT INTO uaip_strategy_source_records ({','.join(cols)}) VALUES ({placeholders}) ON CONFLICT(source,source_id) DO UPDATE SET {updates}",vals)
            # Retry locally persisted metadata_only/offered/ownership_conflict rows
            # on every cycle, not only on an empty PostgreSQL page. Otherwise a
            # continuously changing source can starve old candidates indefinitely.
            pending_counts=_dispatch_pending_local_inbox(c,src,cfg,queued_job_ids,limit=100,priority_cfg=node_cfg)
            for state,count in pending_counts.items():
                counts[state]=counts.get(state,0)+count
            cursor_now=time.time()
            master_at=cursor_now if master is not None else float(old_state.get('master_at') or 0)
            cursor_date=cursor_id=None
            full_scan_complete_at=float(old_state.get('full_scan_complete_at') or 0) if same_window else 0.0
            full_reconcile_at=float(old_state.get('full_reconcile_at') or 0) if same_window else 0.0
            persisted_scan_max=old_state.get('scan_max_updated_at') if same_window else None
            delta_updated_at=old_state.get('delta_updated_at') if same_window else None
            delta_cursor_updated_at=old_state.get('delta_cursor_updated_at') if same_window else None
            delta_cursor_id=old_state.get('delta_cursor_id') if same_window else None
            if sync_mode=='full_scan':
                if scan_complete:
                    full_scan_complete_at=cursor_now
                    full_reconcile_at=cursor_now
                    persisted_scan_max=None
                    cursor_date=cursor_id=None
                    if incremental_info:
                        delta_updated_at=(scan_max_updated_at or delta_updated_at or
                            (datetime.now(timezone.utc)-timedelta(days=1)).isoformat())
                    delta_cursor_updated_at=delta_cursor_id=None
                else:
                    full_scan_complete_at=0.0
                    persisted_scan_max=scan_max_updated_at
                    cursor_date=page_cursor.get('cursor_date') if page_cursor else None
                    cursor_id=str(page_cursor.get('cursor_id')) if page_cursor else None
                    delta_cursor_updated_at=delta_cursor_id=None
            elif sync_mode=='incremental':
                if scan_complete:
                    if delta_max_updated_at:
                        delta_updated_at=delta_max_updated_at
                    delta_cursor_updated_at=delta_cursor_id=None
                elif delta_cursor:
                    delta_cursor_updated_at,delta_cursor_id=delta_cursor
            c.execute("""INSERT INTO uaip_strategy_cursor
                (source,window,cursor_date,cursor_id,master_at,last_sync,full_scan_complete_at,
                 full_reconcile_at,scan_max_updated_at,delta_updated_at,delta_cursor_updated_at,delta_cursor_id)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(source) DO UPDATE SET window=excluded.window,cursor_date=excluded.cursor_date,
                 cursor_id=excluded.cursor_id,master_at=excluded.master_at,last_sync=excluded.last_sync,
                 full_scan_complete_at=excluded.full_scan_complete_at,full_reconcile_at=excluded.full_reconcile_at,
                 scan_max_updated_at=excluded.scan_max_updated_at,delta_updated_at=excluded.delta_updated_at,
                 delta_cursor_updated_at=excluded.delta_cursor_updated_at,delta_cursor_id=excluded.delta_cursor_id""",
                (src,win,cursor_date,cursor_id,master_at,cursor_now,full_scan_complete_at,full_reconcile_at,
                 persisted_scan_max,delta_updated_at,delta_cursor_updated_at,delta_cursor_id))
            c.execute('COMMIT')
        except BaseException:
            if c.in_transaction:
                c.execute('ROLLBACK')
            raise
        finally:
            if lock_held:
                multipc._LOCK.release()
        timings['local_import_ms']=round((time.monotonic()-local_import_started)*1000,1)
        if len(normalized)>unchanged_rows or master is not None:
            _EVENT_DATE_CACHE_AT=0.0
            from .metadata_normalization import invalidate_traffic_cache
            invalidate_traffic_cache()
            if changed_event_dates:
                try:
                    from .monitoring_refresh import notify_monitoring_change
                    notify_monitoring_change(sorted(changed_event_dates), source='strategy_postgresql')
                except Exception:
                    _LOG.debug('Invalidasi proyeksi monitoring PostgreSQL ditunda; poll berikutnya tetap merekonsiliasi.',exc_info=True)
        # Handoff immediately into the exact per-video parser/YouTube downloader
        # worker used by WhatsApp report intake. The DB commit above must complete
        # before the worker is scheduled so it can read its durable job payload.
        scheduled_count=0; scheduling_errors=[]
        dispatch_started=time.monotonic()
        if queued_job_ids:
            try:
                from ..api.routes_sources import _schedule_report_video_job
                for job_id in queued_job_ids:
                    try: scheduled_count += int(bool(_schedule_report_video_job(job_id)))
                    except Exception as exc:
                        scheduling_errors.append({'job_id':job_id,'error_type':type(exc).__name__})
                        _LOG.exception('Strategi: worker video tidak dapat dijadwalkan untuk %s',job_id)
            except Exception as exc:
                scheduling_errors.append({'error_type':type(exc).__name__})
                _LOG.exception('Strategi: adapter parser sumber tidak tersedia; job tetap persisten untuk recovery')
        timings['job_dispatch_ms']=round((time.monotonic()-dispatch_started)*1000,1)
        timings['total_ms']=round((time.monotonic()-sync_started)*1000,1)
        next_poll=min(cfg['interval'],20) if not scan_complete else cfg['interval']
        _FAILURES=0;_NEXT=time.monotonic()+next_poll;result={'ok':True,'rows':len(rows),'pages':pages_read or 0,'sync_mode':sync_mode,'unchanged_rows':unchanged_rows,'states':counts,'scheduled_jobs':scheduled_count,'queued_jobs':len(queued_job_ids),'deferred_jobs':max(0,len(queued_job_ids)-scheduled_count),'scheduling_errors':scheduling_errors,'master_count':int(c.execute('SELECT COUNT(*) FROM uaip_strategy_locations WHERE active=1').fetchone()[0]),'scan_complete':scan_complete,'invalid_metadata':rejected,'timings_ms':timings,'last_sync':time.time(),'next_poll_seconds':next_poll};_STATE.clear();_STATE.update(result);return result
    except Exception as e:
        timings['total_ms']=round((time.monotonic()-sync_started)*1000,1)
        _FAILURES+=1;_NEXT=time.monotonic()+min(900,60*2**min(_FAILURES-1,4));result={**_failure(e,stage),'retry_seconds':max(0,int(_NEXT-time.monotonic())),'timings_ms':timings};_STATE.clear();_STATE.update(result);return result
    finally:_LOCK.release()

def _local_pipeline_status(c, downloaded_path):
    """Resolve a Strategy download to the shared Trimmer and export records."""
    path=str(downloaded_path or '').strip()
    if not path:
        return {}
    try:
        row=c.execute(
            "SELECT sv.id AS source_video_id, sv.path, bi.id AS batch_item_id, bi.status AS trimmer_status, "
            "bi.stage AS trimmer_stage, bi.progress AS trimmer_progress, bj.id AS batch_id, bj.status AS batch_status "
            "FROM source_videos sv LEFT JOIN batch_items bi ON bi.video_id=sv.id "
            "LEFT JOIN batch_jobs bj ON bj.id=bi.batch_id WHERE sv.path = ? COLLATE NOCASE "
            "ORDER BY bi.id DESC LIMIT 1", (path,)).fetchone()
        if not row:
            return {"source_path":path,"trimmer_status":"not_registered"}
        result=dict(row)
        if result.get('source_video_id'):
            export=c.execute(
                "SELECT e.status AS export_status,e.output_path,e.id AS export_job_id "
                "FROM final_videos f JOIN export_jobs e ON e.final_video_id=f.id "
                "WHERE f.source_video_id=? AND e.kind='final' ORDER BY e.id DESC LIMIT 1",
                (int(result['source_video_id']),)).fetchone()
            if export:
                result.update(dict(export))
        result['source_path']=path
        return result
    except Exception:
        return {"source_path":path,"trimmer_status":"status_unavailable"}


def pipeline_progress(c,src):
    """Compute full-inbox progress in SQL without loading/parsing every job JSON."""
    try:
        registered = int(c.execute(
            "SELECT COUNT(*) FROM (SELECT DISTINCT source_id,video_id FROM uaip_strategy_inbox "
            "WHERE source=? AND video_id IS NOT NULL AND video_id<>'')", (src,)
        ).fetchone()[0] or 0)
    except sqlite3.OperationalError:
        return {'registered':0,'downloaded':0,'processing':0,'failed':0,'review':0,'waiting':0,
                'download_percent':None,'schema_warning':'strategy_inbox_unavailable'}
    counts={'registered':registered,'downloaded':0,'processing':0,'failed':0,'review':0,'waiting':0}
    if not registered:
        counts['download_percent']=None
        return counts
    try:
        rows=c.execute("""
            WITH inbox_videos AS (
                SELECT DISTINCT source_id,video_id FROM uaip_strategy_inbox
                WHERE source=? AND video_id IS NOT NULL AND video_id<>''
            ), ranked AS (
                SELECT j.video_id,j.status,
                       ROW_NUMBER() OVER (
                           PARTITION BY j.video_id, CASE WHEN json_valid(j.payload_json) THEN json_extract(j.payload_json,'$.strategy_source_id') END
                           ORDER BY COALESCE(j.updated_at,'') DESC,j.job_id DESC
                       ) AS rn
                FROM source_video_jobs j
                JOIN inbox_videos i ON i.video_id=j.video_id
                  AND i.source_id=CASE WHEN json_valid(j.payload_json) THEN json_extract(j.payload_json,'$.strategy_source_id') END
                WHERE json_valid(j.payload_json)
                  AND json_extract(j.payload_json,'$.source')='strategy_postgresql'
            )
            SELECT status,COUNT(*) AS total
            FROM ranked WHERE rn=1 GROUP BY status
        """,(src,)).fetchall()
    except sqlite3.OperationalError:
        counts['waiting']=registered
        counts['download_percent']=0.0
        counts['schema_warning']='source_video_jobs_unavailable'
        return counts
    seen=0
    for row in rows:
        status=str(row['status'] or '')
        total=int(row['total'] or 0)
        seen+=total
        if status=='downloaded':counts['downloaded']+=total
        elif status in ('failed','rejected_visual','cancelled'):counts['failed']+=total
        elif status in ('needs_review','pending_identity_review','awaiting_rights'):counts['review']+=total
        elif status in ('downloading','source_discovery','title_metadata_check'):counts['processing']+=total
        else:counts['waiting']+=total
    counts['waiting']+=max(0,registered-seen)
    counts['download_percent']=round(100*counts['downloaded']/registered,1) if registered else None
    return counts


def _local_db_health():
    global _DB_HEALTH_CACHE,_DB_HEALTH_AT
    if time.monotonic()-_DB_HEALTH_AT>60 or not _DB_HEALTH_CACHE:
        try:_DB_HEALTH_CACHE=db.health_check()
        except Exception as exc:_DB_HEALTH_CACHE={'ok':False,'error_type':type(exc).__name__}
        _DB_HEALTH_AT=time.monotonic()
    return dict(_DB_HEALTH_CACHE)


def status():
    config_issue=None
    try:
        saved=_read()
        cfg=dict(DEFAULT_CONFIG)
        for key,value in saved.items():
            if key in ("host","database","username","sslmode") and not str(value or "").strip():
                continue
            cfg[key]=value
        public={k:v for k,v in cfg.items() if k in ('host','port','database','username','sslmode','allow_unencrypted','interval','days','future_days','date_from','date_to','enabled','rights_confirmed')}
        try:_validate(public)
        except StrategyConfigError as exc:config_issue=_failure(exc,'configuration')
    except Exception as exc:
        cfg=dict(DEFAULT_CONFIG);public=dict(DEFAULT_CONFIG);config_issue=_failure(exc,'configuration')
    c=db.get_conn();_schema(c);src=_source(cfg)
    cursor_state=c.execute('SELECT * FROM uaip_strategy_cursor WHERE source=?',(src,)).fetchone()
    last=cursor_state
    try:
        job_status_rows=c.execute(
            "SELECT status,COUNT(*) AS n FROM source_video_jobs "
            "WHERE CASE WHEN json_valid(payload_json) THEN json_extract(payload_json,'$.source') END='strategy_postgresql' "
            "GROUP BY status ORDER BY status").fetchall()
        job_status_counts={str(row['status'] or 'unknown'):int(row['n'] or 0) for row in job_status_rows}
    except sqlite3.Error:
        job_status_counts={}
    recent_rows=c.execute(
        'SELECT source_id,video_id,payload,state FROM uaip_strategy_inbox WHERE source=? ORDER BY updated DESC LIMIT 20',
        (src,)
    ).fetchall()
    recent_video_ids=sorted({str(row['video_id']) for row in recent_rows if row['video_id']})
    job_by_source={};job_by_video={}
    if recent_video_ids:
        try:
            placeholders=','.join('?' for _ in recent_video_ids)
            job_rows=c.execute(
                f'SELECT video_id,status,payload_json,updated_at FROM ('
                f'SELECT video_id,status,payload_json,updated_at, ROW_NUMBER() OVER ('
                f"PARTITION BY video_id, CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.strategy_source_id') END "
                f'ORDER BY updated_at DESC, job_id DESC) AS rn FROM source_video_jobs WHERE video_id IN ({placeholders}) '
                f"AND CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.source') END='strategy_postgresql' "
                f') WHERE rn=1 ORDER BY updated_at DESC',
                recent_video_ids
            ).fetchall()
            for jr in job_rows:
                try:
                    payload=json.loads(jr['payload_json'] or '{}')
                    source_id=payload.get('strategy_source_id')
                    summary={'status':jr['status'],'stage':payload.get('stage'),'updated_at':jr['updated_at'],
                             'downloaded_path':payload.get('downloaded_path'),
                             'trimmer_pipeline':payload.get('trimmer_pipeline'),'export_path':payload.get('export_path')}
                    if source_id:job_by_source.setdefault(source_id,summary)
                    job_by_video.setdefault(jr['video_id'],summary)
                except (TypeError,ValueError): continue
        except sqlite3.Error:
            pass
    recent_source_ids=[str(row['source_id']) for row in recent_rows]
    revision_counts={}
    if recent_source_ids:
        placeholders=','.join('?' for _ in recent_source_ids)
        try:
            for revision in c.execute(
                f'SELECT source_id,COUNT(*) AS total FROM uaip_strategy_inbox_revisions '
                f'WHERE source=? AND source_id IN ({placeholders}) GROUP BY source_id',
                (src,*recent_source_ids)
            ):
                revision_counts[str(revision['source_id'])]=int(revision['total'] or 0)
        except sqlite3.Error:
            pass
    recent=[]
    for r in recent_rows:
        p=json.loads(r['payload']); source_id=str(r['source_id'])
        pipeline=job_by_source.get(source_id) or job_by_video.get(r['video_id'],{})
        local_pipeline=_local_pipeline_status(c,pipeline.get('downloaded_path')) if pipeline.get('downloaded_path') else {}
        recent.append({'event':p['event'],'naming':p.get('naming',{}),'video_id':p['video_id'],'state':r['state'],
                       'source_revisions':revision_counts.get(source_id,0),
                       'pipeline_status':pipeline.get('status'),'pipeline_stage':pipeline.get('stage'),
                       'pipeline_updated_at':pipeline.get('updated_at'),'downloaded_path':pipeline.get('downloaded_path'),
                       'trimmer_pipeline':{**(pipeline.get('trimmer_pipeline') or {}),**local_pipeline},
                       'export_path':local_pipeline.get('output_path') or pipeline.get('export_path'),
                       'export_status':local_pipeline.get('export_status')})
    inbox_revisions=c.execute('SELECT COUNT(*) FROM uaip_strategy_inbox_revisions WHERE source=?',(src,)).fetchone()[0]
    master_revisions=c.execute('SELECT COUNT(*) FROM uaip_strategy_master_revisions WHERE source=?',(src,)).fetchone()[0]
    progress = pipeline_progress(c,src)
    retry=max(0,int(_NEXT-time.monotonic()))
    cursor=dict(cursor_state) if cursor_state else {}
    cursor_public={
        'window':cursor.get('window'),
        'full_scan_complete':bool(float(cursor.get('full_scan_complete_at') or 0)>0),
        'cursor_date':cursor.get('cursor_date'),
        'cursor_id':cursor.get('cursor_id'),
        'delta_updated_at':cursor.get('delta_updated_at'),
        'delta_cursor_updated_at':cursor.get('delta_cursor_updated_at'),
        'delta_cursor_id':cursor.get('delta_cursor_id'),
        'last_sync':cursor.get('last_sync'),
        'full_reconcile_at':cursor.get('full_reconcile_at'),
    }
    return {'strategy_revision':'135.4','recent':recent,'progress':progress,'config':public,'password_saved':bool(cfg.get('encrypted_password')),'configuration_issue':config_issue,'operation_active':_LOCK.locked(),'reader':is_reader(),'master_count':int(c.execute('SELECT COUNT(*) FROM uaip_strategy_locations WHERE active=1').fetchone()[0]),'inbox_revision_count':int(inbox_revisions or 0),'master_revision_count':int(master_revisions or 0),'inbox_counts':{r[0]:r[1] for r in c.execute('SELECT state,count(*) FROM uaip_strategy_inbox WHERE source=? GROUP BY state',(src,))},'job_status_counts':job_status_counts,'cursor':cursor_public,'last_success':cursor.get('last_sync') if cursor else None,'driver':driver_status(),'runtime':dict(_STATE),'retry_seconds':retry,'max_historical_days':MAX_HISTORICAL_DAYS,'poll_interval_seconds':POLL_INTERVAL_SECONDS,'next_poll_seconds':retry if _NEXT else 0,'local_database':_local_db_health()}

def schedule_pending_jobs(limit: int = 50) -> dict:
    """Recover persisted PostgreSQL-origin jobs into the existing source worker.

    Safe to call on startup, retry, or after a UI refresh: the existing pending
    lock prevents duplicate in-process execution and the job ID is deterministic.
    """
    scheduled=0; considered=0; errors=[]
    try:
        from ..api.routes_sources import _schedule_report_video_job
        c=db.get_conn()
        from . import monitoring_dashboard
        priority_cfg = monitoring_dashboard.config()
        priority_order, priority_params = monitoring_dashboard.priority_sql_order_clause('payload_json', priority_cfg)
        rows=c.execute("SELECT job_id,payload_json,status FROM source_video_jobs WHERE status IN ('queued_source_discovery','source_discovery','title_metadata_check','queued_retry','waiting_live_archive','pending_identity_review') AND CASE WHEN json_valid(payload_json) THEN json_extract(payload_json,'$.source') END='strategy_postgresql' AND (CASE WHEN json_valid(payload_json) THEN json_extract(payload_json,'$.next_attempt_at') END IS NULL OR datetime(CASE WHEN json_valid(payload_json) THEN json_extract(payload_json,'$.next_attempt_at') END)<=datetime('now')) ORDER BY " + priority_order + ", created_at ASC,job_id ASC LIMIT ?",(*priority_params,max(1,min(500,int(limit))))).fetchall()
        now=datetime.now(timezone.utc)
        for row in rows:
            try: payload=json.loads(row['payload_json'] or '{}')
            except (TypeError,ValueError): continue
            if payload.get('source')!='strategy_postgresql': continue
            considered+=1
            if str(row['status'] or '')=='source_discovery':
                try:
                    started=datetime.fromisoformat(str(payload.get('source_discovery_started_at') or payload.get('updated_at') or '').replace('Z','+00:00'))
                    if started.tzinfo is None: started=started.replace(tzinfo=timezone.utc)
                    if datetime.now(timezone.utc)-started<timedelta(minutes=10): continue
                except (TypeError,ValueError): pass
            raw_due=payload.get('next_attempt_at')
            if raw_due:
                try:
                    due_at=datetime.fromisoformat(str(raw_due).replace('Z','+00:00'))
                    if due_at.tzinfo is None: due_at=due_at.replace(tzinfo=timezone.utc)
                    if due_at>now: continue
                except (TypeError,ValueError): pass
            try: scheduled+=int(bool(_schedule_report_video_job(str(row['job_id']))))
            except Exception as exc: errors.append({'job_id':str(row['job_id']),'error_type':type(exc).__name__})
    except Exception as exc:
        errors.append({'error_type':type(exc).__name__})
        _LOG.exception('Strategi: pemulihan antrean tertunda')
    return {'considered':considered,'scheduled':scheduled,'errors':errors}

def _loop():
    next_recovery=0.0
    try:
        while not _STOP.is_set():
            try:
                from .process_control import is_paused, is_stopping
                if is_stopping():
                    break
                if is_paused():
                    _WAKE.wait(5); _WAKE.clear()
                    continue
                if time.monotonic()>=next_recovery:
                    schedule_pending_jobs()
                    next_recovery=time.monotonic()+60
                if _read().get('enabled') and is_reader() and time.monotonic()>=_NEXT:
                    driver=driver_status()
                    if not driver['available'] and _DRIVER_STATE=='not_checked':install_driver()
                    elif _DRIVER_STATE!='installing':sync_once()
            except StrategyConfigError as exc:
                _STATE.clear();_STATE.update(_failure(exc,'configuration'))
            except Exception:
                _LOG.exception('Strategi background cycle tertunda; data lokal tetap dipertahankan')
            _WAKE.wait(5);_WAKE.clear()
    finally:db.close_thread_conn()

def start():
    global _THREAD
    if os.getenv('ADT_DISABLE_WORKER')=='1' or (_THREAD and _THREAD.is_alive()):return
    _STOP.clear();_THREAD=threading.Thread(target=_loop,name='strategy-readonly',daemon=True);_THREAD.start()

def stop():_STOP.set();_WAKE.set()

_DRIVER_LOCK=threading.Lock()
_DRIVER_STATE='not_checked'
_DRIVER_DETAIL={}

def driver_status():
    import importlib,sys,platform
    try:
        mod=importlib.import_module('psycopg');available=callable(mod.connect)
        if available:
            from psycopg import pq
            impl=str(pq.__impl__)
        else:impl=None
    except (ImportError,OSError,AttributeError,RuntimeError,ValueError):available=False;impl=None
    return {'available':available,'state':('available' if available else ('load_failed' if _DRIVER_STATE=='available' else _DRIVER_STATE)),
            'python':platform.python_version(),'architecture':platform.machine(),'implementation':impl,
            **dict(_DRIVER_DETAIL)}

def _driver_probe():
    import subprocess,sys
    try:
        r=subprocess.run([sys.executable,'-c','import psycopg; from psycopg import pq; assert callable(psycopg.connect); print(pq.__impl__)'],capture_output=True,text=True,timeout=20,check=False)
        return r.returncode==0
    except (OSError,subprocess.SubprocessError):return False

def _pip_failure(output):
    text=output.lower()
    if 'no module named pip' in text:return 'pip_missing'
    if 'no matching distribution' in text or 'could not find a version' in text:return 'wheel_unavailable'
    if 'certificate verify failed' in text:return 'package_tls_failed'
    if 'permission denied' in text or 'access is denied' in text:return 'package_permission_denied'
    if 'timed out' in text or 'connection' in text or 'network' in text:return 'package_network_failed'
    return 'package_install_failed'

def install_driver():
    global _DRIVER_STATE
    if driver_status()['available']:return {'state':'available'}
    if not _DRIVER_LOCK.acquire(False):return {'state':'installing'}
    _DRIVER_STATE='installing';_DRIVER_DETAIL.clear()
    def run():
        global _DRIVER_STATE
        import subprocess,sys,importlib
        try:
            # Fresh interpreter distinguishes a broken package from stale DLL/import state.
            if not _driver_probe():
                cmd=[sys.executable,'-m','pip','install','--disable-pip-version-check','--retries','2','--timeout','30','--only-binary=:all:','--upgrade','--force-reinstall','psycopg[binary]>=3.2,<4']
                result=subprocess.run(cmd,stdin=subprocess.DEVNULL,capture_output=True,text=True,errors='replace',timeout=300,check=False)
                _DRIVER_DETAIL['exit_code']=result.returncode
                if result.returncode:
                    _DRIVER_DETAIL['failure_code']=_pip_failure((result.stdout or '')+(result.stderr or ''))
                    _DRIVER_STATE='install_failed';return
            importlib.invalidate_caches()
            if driver_status()['available']:
                _DRIVER_STATE='available';_WAKE.set()
            elif _driver_probe():
                _DRIVER_STATE='restart_required';_DRIVER_DETAIL['action']='Restart aplikasi dengan start.bat menggunakan akun Windows yang sama.'
            else:
                _DRIVER_STATE='load_failed';_DRIVER_DETAIL['failure_code']='binary_import_failed'
        except (OSError,subprocess.SubprocessError):
            _DRIVER_STATE='install_failed';_DRIVER_DETAIL['failure_code']='installer_timeout_or_unavailable'
        finally:_DRIVER_LOCK.release()
    threading.Thread(target=run,name='strategy-driver-install',daemon=True).start()
    return {'state':'installing'}
