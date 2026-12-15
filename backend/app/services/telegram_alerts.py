"""Optional outbound Telegram notifications. Secrets from process environment only.
Never log request URL/token or return it in API. No inbound remote commands.
"""
import os,json,re,time,urllib.request,urllib.parse,hashlib,threading,logging,http.client,uuid
from ..core.uaip import store
from ..core.storage_layout import resolve_storage_layout

from pathlib import Path

_OUTBOX_STOP = threading.Event()
_OUTBOX_THREAD = None
_OUTBOX_LOCK = threading.RLock()
_OUTBOX_STATE = {"state": "stopped", "last_attempt_at": None, "last_success_at": None, "last_error": None}
_OUTBOX_READY_PATH = None
_OUTBOX_STATUS_CACHE = None
_OUTBOX_STATUS_CACHE_AT = 0.0
from functools import lru_cache

_LOG_ALERT_LOCK = threading.RLock()
_LOG_ALERT_SEEN: dict[str, float] = {}
_LOG_ALERT_HANDLER = None


class _TelegramLogHandler(logging.Handler):
    """Forward actionable WARNING/ERROR records to the durable Telegram outbox."""
    def emit(self, record):
        if "telegram" in str(record.name or "").casefold():
            return
        try:
            message = re.sub(r"\s+", " ", record.getMessage()).strip()
            # Never forward Bot API URLs or token-shaped values from exception text.
            message = re.sub(r"https?://api\.telegram\.org/bot[^/\s]+", "https://api.telegram.org/bot[REDACTED]", message)
            message = re.sub(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b", "[TOKEN REDACTED]", message)
            message = message[:1100]
            if not message:
                return
            signature = hashlib.sha256((record.name + "|" + str(record.levelno) + "|" + message).encode("utf-8", "replace")).hexdigest()
            now = time.time()
            with _LOG_ALERT_LOCK:
                previous = _LOG_ALERT_SEEN.get(signature, 0)
                if now - previous < 900:
                    return
                _LOG_ALERT_SEEN[signature] = now
                if len(_LOG_ALERT_SEEN) > 2000:
                    cutoff = now - 3600
                    for key, seen_at in list(_LOG_ALERT_SEEN.items()):
                        if seen_at < cutoff:
                            _LOG_ALERT_SEEN.pop(key, None)
            level = record.levelname.upper()
            body = f"[LOG {level}] {record.name}: {message}"
            enqueue_message(body, dedupe_key="log-" + signature + "-" + str(int(now // 900)))
        except Exception:
            # Logging must not recurse or interrupt application work.
            return


def install_log_alert_handler() -> bool:
    """Attach a rate-limited handler to both application logger trees."""
    global _LOG_ALERT_HANDLER
    if _LOG_ALERT_HANDLER is None:
        _LOG_ALERT_HANDLER = _TelegramLogHandler(level=logging.WARNING)
    attached = False
    for name in ("adt", "app"):
        logger = logging.getLogger(name)
        if _LOG_ALERT_HANDLER not in logger.handlers:
            logger.addHandler(_LOG_ALERT_HANDLER)
            attached = True
    return attached


def retry_pending_now() -> int:
    """Make durable Telegram notices eligible immediately after connectivity returns."""
    try:
        _ensure_outbox()
        now = time.time()
        with store.connect() as con:
            result = con.execute("UPDATE uaip_telegram_outbox SET next_attempt_at=?, updated_at=? WHERE status IN ('queued','retry')", (now, now))
            con.execute("UPDATE uaip_telegram_target_delivery SET next_attempt_at=?, updated_at=? WHERE status IN ('queued','retry')", (now, now))
            return int(result.rowcount or 0)
    except Exception:
        return 0


@lru_cache(maxsize=1)
def _dpapi_file(path,mtime,size):
    # ConvertFrom-SecureString without explicit key stores DPAPI CurrentUser bytes as hex.
    import ctypes
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_=[('cbData',wintypes.DWORD),('pbData',ctypes.POINTER(ctypes.c_ubyte))]
    d=json.loads(Path(path).read_text(encoding='utf-8-sig'))
    enabled=bool(d.get('enabled'))
    raw=bytes.fromhex(d['token']); buf=(ctypes.c_ubyte*len(raw)).from_buffer_copy(raw)
    src=Blob(len(raw),buf); dst=Blob()
    crypt=ctypes.windll.crypt32.CryptUnprotectData
    crypt.argtypes=[ctypes.POINTER(Blob),ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,wintypes.DWORD,ctypes.POINTER(Blob)]
    crypt.restype=wintypes.BOOL
    if not crypt(ctypes.byref(src),None,None,None,None,1,ctypes.byref(dst)): return '', '', False, '', ''
    try: token=ctypes.string_at(dst.pbData,dst.cbData).decode('utf-16-le').rstrip('\x00')
    finally:
        ctypes.memset(dst.pbData,0,dst.cbData)
        free=ctypes.windll.kernel32.LocalFree;free.argtypes=[ctypes.c_void_p];free.restype=ctypes.c_void_p;free(dst.pbData)
    return token,str(d.get('chat') or ''),enabled,str(d.get('group_chat') or ''),str(d.get('topic_id') or '')

def _disconnect_marker():
    return resolve_storage_layout().secrets/'telegram.disconnected.json'


def _credentials_all():
    """Return encrypted local credentials without exposing secrets in status."""
    if os.name == 'nt':
        try:
            if _disconnect_marker().is_file():
                return '', '', False, '', ''
        except Exception:
            return '', '', False, '', ''
        layout=resolve_storage_layout()
        candidates=[layout.secrets/'telegram.dpapi.json']
        local=os.environ.get('LOCALAPPDATA')
        portable = str(os.environ.get('DVP_PORTABLE_MODE') or '').strip().casefold() in {'1','true','yes','on'}
        if local and not portable:
            candidates.append(Path(local)/'DroneVideoPlatform'/'secrets'/'telegram.dpapi.json')
        for path in candidates:
            try:
                st=path.stat()
                if st.st_size>16384:
                    return '', '', False, '', ''
                return _dpapi_file(str(path),st.st_mtime_ns,st.st_size)
            except FileNotFoundError:
                continue
            except Exception:
                return '', '', False, '', ''
    if _disconnect_marker().is_file():
        return '', '', False, '', ''
    return (os.environ.get('DVP_TELEGRAM_TOKEN',''),
            os.environ.get('DVP_TELEGRAM_CHAT_ID',''),
            os.environ.get('DVP_TELEGRAM_ENABLED')=='1',
            os.environ.get('DVP_TELEGRAM_GROUP_CHAT_ID',''),
            os.environ.get('DVP_TELEGRAM_GROUP_TOPIC_ID',''))

def _credentials():
    """Backward-compatible primary credential tuple used by older integrations."""
    token,chat,enabled,_,_ = _credentials_all()
    return token,chat,enabled

def _telegram_targets():
    token,chat,enabled,group_chat,topic_id = _credentials_all()
    if not enabled or not re.fullmatch(r'\d+:[A-Za-z0-9_-]+',str(token or '')):
        return token,[]
    targets=[]
    seen=set()
    for label,chat_id,thread in (('primary',chat,''),('group',group_chat,topic_id)):
        chat_id=str(chat_id or '').strip()
        thread=str(thread or '').strip()
        if not chat_id or not re.fullmatch(r'-?\d+',chat_id):
            continue
        if thread and not re.fullmatch(r'\d+',thread):
            continue
        key=hashlib.sha256((chat_id+'|'+thread).encode('utf-8')).hexdigest()[:32]
        if key in seen:
            continue
        seen.add(key)
        targets.append({'key':key,'label':label,'chat_id':chat_id,'topic_id':thread})
    return token,targets

def _ensure_outbox():
    global _OUTBOX_READY_PATH
    db_path = str(store.db_path())
    with _OUTBOX_LOCK:
        if _OUTBOX_READY_PATH == db_path:
            return
        with store.connect() as con:
            con.executescript("""
            CREATE TABLE IF NOT EXISTS uaip_telegram_outbox (
              message_id TEXT PRIMARY KEY, dedupe_key TEXT UNIQUE, text TEXT NOT NULL,
              delivery_keys_json TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'queued',
              attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL NOT NULL DEFAULT 0,
              created_at REAL NOT NULL, updated_at REAL NOT NULL, sent_at REAL, last_error TEXT
            );
            CREATE INDEX IF NOT EXISTS ix_telegram_outbox_due ON uaip_telegram_outbox(status,next_attempt_at,created_at);
            CREATE TABLE IF NOT EXISTS uaip_alert_delivery (id TEXT PRIMARY KEY, sent_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS uaip_telegram_target_delivery (
              message_id TEXT NOT NULL, target_key TEXT NOT NULL, target_label TEXT NOT NULL,
              chat_id TEXT NOT NULL, topic_id TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
              next_attempt_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL,
              sent_at REAL, last_error TEXT,
              PRIMARY KEY(message_id,target_key)
            );
            CREATE INDEX IF NOT EXISTS ix_telegram_target_due
              ON uaip_telegram_target_delivery(status,next_attempt_at,updated_at);
            """)
        _OUTBOX_READY_PATH = db_path

def enqueue_message(text, *, dedupe_key=None, delivery_keys=None):
    """Persist an outbound message. Returns a sanitized queue receipt."""
    state = status()
    if not state.get('enabled') or not state.get('configured'):
        return {"queued": False, "reason": "telegram_not_configured_or_disabled"}
    _ensure_outbox()
    now = time.time()
    body = str(text or '').strip()[:3800]
    if not body:
        return {"queued": False, "reason": "empty_message"}
    dedupe_key = str(dedupe_key or hashlib.sha256((body + time.strftime('%Y-%m-%d-%H')).encode('utf-8')).hexdigest())[:128]
    message_id = hashlib.sha256((dedupe_key + str(now)).encode('utf-8')).hexdigest()[:32]
    keys = [str(x)[:128] for x in (delivery_keys or []) if x]
    global _OUTBOX_STATUS_CACHE_AT
    with store.connect() as con:
        cur = con.execute("""INSERT OR IGNORE INTO uaip_telegram_outbox
            (message_id,dedupe_key,text,delivery_keys_json,status,attempts,next_attempt_at,created_at,updated_at)
            VALUES(?,?,?,?, 'queued',0,?,?,?)""",
            (message_id,dedupe_key,body,json.dumps(keys),now,now,now))
        row = con.execute('SELECT message_id,status FROM uaip_telegram_outbox WHERE dedupe_key=?',(dedupe_key,)).fetchone()
    _OUTBOX_STATUS_CACHE_AT = 0.0
    return {"queued": bool(cur.rowcount), "message_id": row['message_id'] if row else message_id,
            "status": row['status'] if row else 'queued', "deduplicated": not bool(cur.rowcount)}

def _send_one_detailed(text, token, target):
    """Send to one destination and return a sanitized, token-free diagnostic."""
    from urllib.error import HTTPError, URLError
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]+',str(token or '')):
        return {'ok':False,'reason':'invalid_token'}
    fields={'chat_id':str(target.get('chat_id') or ''),'text':str(text or '')[:3800]}
    topic=str(target.get('topic_id') or '').strip()
    if topic:
        fields['message_thread_id']=topic
    try:
        req=urllib.request.Request(
            'https://api.telegram.org/bot'+token+'/sendMessage',
            data=urllib.parse.urlencode(fields).encode(),
            method='POST')
        with urllib.request.urlopen(req,timeout=12) as response:
            payload=json.loads(response.read(65536))
        if payload.get('ok') is True:
            message=payload.get('result') if isinstance(payload.get('result'),dict) else {}
            return {'ok':True,'label':str(target.get('label') or ''),
                    'message_id':message.get('message_id'),
                    'chat_id':str(target.get('chat_id') or ''),'topic_id':topic}
        code=payload.get('error_code')
    except HTTPError as exc:
        code=exc.code
    except (TimeoutError,URLError,OSError):
        return {'ok':False,'label':str(target.get('label') or ''),'reason':'network_or_tls_failed'}
    except Exception:
        return {'ok':False,'label':str(target.get('label') or ''),'reason':'invalid_response'}
    reason={400:'chat_or_topic_invalid',401:'invalid_token',403:'bot_forbidden_or_no_send_permission',
            429:'rate_limited'}.get(code,'telegram_unavailable')
    return {'ok':False,'label':str(target.get('label') or ''),'reason':reason,
            'error_code':int(code) if isinstance(code,int) else None}


def _send_one(text, token, target):
    """Backward-compatible boolean delivery wrapper."""
    return bool(_send_one_detailed(text,token,target).get('ok'))

def _deliver_outbox_once():
    _ensure_outbox()
    token,targets=_telegram_targets()
    if not targets:
        with _OUTBOX_LOCK:
            _OUTBOX_STATE.update({"state":"paused_not_configured","last_error":"no_valid_telegram_targets"})
        return False
    now=time.time()
    with store.connect() as con:
        con.execute("""UPDATE uaip_telegram_target_delivery SET status='retry',next_attempt_at=?,
            updated_at=?,last_error='recovered_stale_sending'
            WHERE status='sending' AND updated_at<?""",(now,now,now-180))
        con.execute("""UPDATE uaip_telegram_outbox SET status='retry',next_attempt_at=?,updated_at=?,
            last_error='recovered_stale_sending' WHERE status='sending' AND updated_at<?""",(now,now,now-180))
        row=con.execute("""SELECT * FROM uaip_telegram_outbox
            WHERE status IN ('queued','retry','sending') ORDER BY created_at LIMIT 1""").fetchone()
        if not row:
            return False
        message_id=row['message_id']
        for target in targets:
            con.execute("""INSERT OR IGNORE INTO uaip_telegram_target_delivery
                (message_id,target_key,target_label,chat_id,topic_id,status,attempts,next_attempt_at,updated_at)
                VALUES(?,?,?,?,?,'queued',0,?,?)""",
                (message_id,target['key'],target['label'],target['chat_id'],target['topic_id'],now,now))
        pending=[]
        for target in targets:
            item=con.execute("""SELECT * FROM uaip_telegram_target_delivery
                WHERE message_id=? AND target_key=?""",(message_id,target['key'])).fetchone()
            if item and item['status']!='sent':
                pending.append((target,item))
        due=[(target,item) for target,item in pending
             if item['status'] in ('queued','retry') and float(item['next_attempt_at'] or 0)<=now]
        if not pending:
            keys=json.loads(row['delivery_keys_json'] or '[]')
            con.execute("""UPDATE uaip_telegram_outbox SET status='sent',sent_at=?,updated_at=?,last_error=NULL
                WHERE message_id=?""",(now,now,message_id))
            con.executemany('INSERT OR IGNORE INTO uaip_alert_delivery(id,sent_at) VALUES(?,?)',
                            [(key,now) for key in keys])
            return True
        if not due:
            next_at=min(float(item['next_attempt_at'] or now+10) for _,item in pending)
            con.execute("UPDATE uaip_telegram_outbox SET status='retry',next_attempt_at=?,updated_at=? WHERE message_id=?",
                        (next_at,now,message_id))
            return False
        target,item=due[0]
        attempt=int(item['attempts'] or 0)+1
        con.execute("""UPDATE uaip_telegram_target_delivery SET status='sending',attempts=?,updated_at=?,
            last_error=NULL WHERE message_id=? AND target_key=?""",
            (attempt,now,message_id,target['key']))
        con.execute("UPDATE uaip_telegram_outbox SET status='sending',attempts=attempts+1,updated_at=? WHERE message_id=?",
                    (now,message_id))
    with _OUTBOX_LOCK:
        _OUTBOX_STATE.update({"state":"sending","last_attempt_at":now,"last_error":None})
    ok=_send_one(row['text'],token,target)
    now=time.time()
    with store.connect() as con:
        if ok:
            con.execute("""UPDATE uaip_telegram_target_delivery SET status='sent',sent_at=?,updated_at=?,last_error=NULL
                WHERE message_id=? AND target_key=?""",(now,now,message_id,target['key']))
        else:
            dead=attempt>=10
            delay=min(3600,15*(2**min(attempt-1,8)))
            con.execute("""UPDATE uaip_telegram_target_delivery SET status=?,next_attempt_at=?,updated_at=?,
                last_error='telegram_send_failed' WHERE message_id=? AND target_key=?""",
                ('dead' if dead else 'retry',now+delay,now,message_id,target['key']))
        current_states=[]
        for current in targets:
            state=con.execute("""SELECT status FROM uaip_telegram_target_delivery
                WHERE message_id=? AND target_key=?""",(message_id,current['key'])).fetchone()
            current_states.append(state['status'] if state else 'queued')
        if current_states and all(state=='sent' for state in current_states):
            keys=json.loads(row['delivery_keys_json'] or '[]')
            con.execute("""UPDATE uaip_telegram_outbox SET status='sent',sent_at=?,updated_at=?,last_error=NULL
                WHERE message_id=?""",(now,now,message_id))
            con.executemany('INSERT OR IGNORE INTO uaip_alert_delivery(id,sent_at) VALUES(?,?)',
                            [(key,now) for key in keys])
            with _OUTBOX_LOCK:
                _OUTBOX_STATE.update({"state":"ready","last_success_at":now,"last_error":None})
        elif current_states and all(state in ('sent','dead') for state in current_states):
            con.execute("""UPDATE uaip_telegram_outbox SET status='dead',updated_at=?,
                last_error='one_or_more_targets_failed' WHERE message_id=?""",(now,message_id))
            with _OUTBOX_LOCK:
                _OUTBOX_STATE.update({"state":"degraded","last_error":"one_or_more_targets_failed"})
        else:
            next_at=now+10
            con.execute("""UPDATE uaip_telegram_outbox SET status='retry',next_attempt_at=?,updated_at=?,
                last_error=? WHERE message_id=?""",
                (next_at,now,None if ok else 'telegram_target_send_failed',message_id))
            with _OUTBOX_LOCK:
                _OUTBOX_STATE.update({"state":"sending_remaining_targets" if ok else "retry_wait",
                                      "last_success_at":now if ok else _OUTBOX_STATE.get("last_success_at"),
                                      "last_error":None if ok else "telegram_target_send_failed"})
    return True

def _outbox_loop():
    while not _OUTBOX_STOP.is_set():
        try:
            worked = _deliver_outbox_once()
            if not worked: _OUTBOX_STOP.wait(15.0)
        except Exception as exc:
            with _OUTBOX_LOCK:
                _OUTBOX_STATE.update({"state":"degraded","last_error":type(exc).__name__})
            _OUTBOX_STOP.wait(15.0)

def start_worker():
    global _OUTBOX_THREAD
    if _OUTBOX_THREAD and _OUTBOX_THREAD.is_alive(): return False
    _OUTBOX_STOP.clear()
    _OUTBOX_THREAD=threading.Thread(target=_outbox_loop,name='uaip-telegram-outbox',daemon=True)
    _OUTBOX_THREAD.start()
    with _OUTBOX_LOCK: _OUTBOX_STATE['state']='ready'
    return True

def stop_worker(wait=True):
    _OUTBOX_STOP.set()
    thread = _OUTBOX_THREAD
    if wait and thread and thread.is_alive(): thread.join(timeout=3)
    with _OUTBOX_LOCK: _OUTBOX_STATE['state']='stopped'

def outbox_status():
    global _OUTBOX_STATUS_CACHE, _OUTBOX_STATUS_CACHE_AT
    if _OUTBOX_STATUS_CACHE is not None and time.time() - _OUTBOX_STATUS_CACHE_AT < 5.0:
        return dict(_OUTBOX_STATUS_CACHE)
    try:
        _ensure_outbox()
        with store.connect() as con:
            counts={r['status']:int(r['n']) for r in con.execute('SELECT status,COUNT(*) n FROM uaip_telegram_outbox GROUP BY status')}
            oldest=con.execute("SELECT MIN(created_at) FROM uaip_telegram_outbox WHERE status IN ('queued','retry','sending')").fetchone()[0]
            target_counts={r['status']:int(r['n']) for r in con.execute(
                "SELECT status,COUNT(*) n FROM uaip_telegram_target_delivery GROUP BY status")}
        with _OUTBOX_LOCK: state=dict(_OUTBOX_STATE)
        state.update({"counts":counts,"pending":sum(counts.get(k,0) for k in ('queued','retry','sending')),
                      "dead":counts.get('dead',0),"target_deliveries":target_counts,
                      "oldest_pending_age_seconds":max(0,int(time.time()-oldest)) if oldest else None})
        _OUTBOX_STATUS_CACHE = dict(state); _OUTBOX_STATUS_CACHE_AT = time.time()
        return state
    except Exception as exc:
        return {"state":"unavailable","error_type":type(exc).__name__}

def status():
    token,targets=_telegram_targets()
    _,_,enabled,_,_=_credentials_all()
    primary=any(x['label']=='primary' for x in targets)
    group=any(x['label']=='group' for x in targets)
    return {'configured':bool(re.fullmatch(r'\d+:[A-Za-z0-9_-]+',str(token or '')) and targets),
            'enabled':enabled,'mode':'outbound_multi_target','token_exposed':False,
            'primary_target_configured':primary,'group_target_configured':group,
            'target_count':len(targets),
            'targets':[{'label':x['label'],'chat_id':x['chat_id'],'topic_id':x['topic_id']} for x in targets],
            'inbound_commands_enabled':False,'remote_control_enabled':False,'outbox':outbox_status()}

def send(text):
    token,targets=_telegram_targets()
    if not targets:
        return False
    results=[_send_one(text,token,target) for target in targets]
    return all(results)


MAX_TELEGRAM_DOCUMENT_BYTES = 48 * 1024 * 1024


def _send_document_one(path, caption, token, target):
    """Stream a local file to Telegram sendDocument without loading it into RAM."""
    from pathlib import Path
    source = Path(path).expanduser().resolve(strict=True)
    if not source.is_file() or source.is_symlink() or source.stat().st_size <= 0:
        return False
    if source.stat().st_size > MAX_TELEGRAM_DOCUMENT_BYTES:
        return False
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]+', str(token or '')):
        return False
    boundary = '----DVP' + uuid.uuid4().hex
    filename = source.name.replace('"', '_').replace('\r', '_').replace('\n', '_')[:180]
    fields = {'chat_id': str(target.get('chat_id') or ''), 'caption': str(caption or '')[:900]}
    topic = str(target.get('topic_id') or '').strip()
    if topic:
        fields['message_thread_id'] = topic
    body_parts = []
    for key, value in fields.items():
        body_parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n').encode('utf-8'))
    file_header = (f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{filename}"\r\n'
                   f'Content-Type: application/octet-stream\r\n\r\n').encode('utf-8')
    ending = f'\r\n--{boundary}--\r\n'.encode('ascii')
    content_length = sum(len(x) for x in body_parts) + len(file_header) + source.stat().st_size + len(ending)
    connection = None
    try:
        connection = http.client.HTTPSConnection('api.telegram.org', timeout=90)
        connection.putrequest('POST', '/bot' + token + '/sendDocument')
        connection.putheader('Content-Type', 'multipart/form-data; boundary=' + boundary)
        connection.putheader('Content-Length', str(content_length))
        connection.putheader('Connection', 'close')
        connection.endheaders()
        for part in body_parts:
            connection.send(part)
        connection.send(file_header)
        with source.open('rb') as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b''):
                connection.send(block)
        connection.send(ending)
        response = connection.getresponse()
        payload = json.loads(response.read(65536) or b'{}')
        return response.status == 200 and payload.get('ok') is True
    except Exception:
        return False
    finally:
        if connection is not None:
            try: connection.close()
            except Exception: pass


def send_document(path, caption=''):
    """Send a file to every configured Telegram destination (private + group).

    The Bot API document-size cap is intentionally enforced here. Larger files
    must be split by the reporting/export layer into reconstructable parts.
    """
    token, targets = _telegram_targets()
    if not targets:
        return False
    try:
        from pathlib import Path
        source = Path(path).expanduser()
        if not source.is_file() or source.stat().st_size > MAX_TELEGRAM_DOCUMENT_BYTES:
            return False
    except OSError:
        return False
    return all(_send_document_one(path, caption, token, target) for target in targets)


def send_document_to_group(path, caption=''):
    """Send a document only to the configured Telegram group/topic, never the private target."""
    token, _chat, enabled, group_chat, topic_id = _credentials_all()
    if not enabled or not re.fullmatch(r'\d+:[A-Za-z0-9_-]+', str(token or '')):
        return False
    group_chat = str(group_chat or '').strip()
    topic_id = str(topic_id or '').strip()
    if not re.fullmatch(r'-?\d+', group_chat) or (topic_id and not re.fullmatch(r'\d+', topic_id)):
        return False
    try:
        from pathlib import Path
        source = Path(path).expanduser()
        if source.is_symlink() or not source.is_file() or source.stat().st_size <= 0 or source.stat().st_size > MAX_TELEGRAM_DOCUMENT_BYTES:
            return False
    except OSError:
        return False
    target = {'key': 'group-file-delivery', 'label': 'group', 'chat_id': group_chat, 'topic_id': topic_id}
    return _send_document_one(source, caption, token, target)

def reconcile(report):
    if not status()['enabled'] or not status()['configured']: return
    _ensure_outbox()
    with store.connect() as con:
        alerts=[]
        for a in report['alerts']:
            alert_date=a.get('event_date') or report.get('date')
            identity=hashlib.sha256(json.dumps(
                [alert_date,a['node'],a['type'],a.get('hour'),a.get('stage')],ensure_ascii=False
            ).encode()).hexdigest()
            if not con.execute('SELECT 1 FROM uaip_alert_delivery WHERE id=?',(identity,)).fetchone():
                alerts.append((identity,a))
    if not alerts: return
    alerts=alerts[:20]
    lines=[]
    for _,a in alerts:
        if a.get('type')=='hourly_missing_video':
            hour=int(a.get('hour') or 0)
            start=f"{hour:02d}:00"; end=f"{(hour+1)%24:02d}:00"
            lines.append(
                f"{a['node']}: tidak ada laporan/video/live untuk {start}–{end} "
                f"(toleransi {int(a.get('grace_minutes') or 20)} menit)."
            )
        elif a.get('type')=='no_recent_video':
            lines.append(f"{a['node']}: belum ada video terbaru.")
        elif a.get('type')=='source_discovery_failure':
            lines.append(f"{a['node']}: pemeriksaan sumber YouTube gagal.")
        elif a.get('type')=='report_intake_failure':
            lines.append(f"{a['node']}: parser/laporan WhatsApp gagal diproses.")
        elif a.get('type')=='report_identity_review':
            lines.append(f"{a['node']}: laporan WhatsApp menunggu review identitas simpul.")
        elif a.get('type')=='pipeline_failure':
            lines.append(f"{a['node']}: pipeline gagal ({int(a.get('count') or 1)} kejadian).")
        else:
            lines.append(f"{a['node']}: {a['type']}.")
    text='UAIP Monitoring '+str(report.get('date') or 'realtime')+' '+str(report.get('timezone') or 'Asia/Jakarta')+'\n'+'\n'.join(lines)
    dedupe=hashlib.sha256('|'.join(identity for identity,_ in alerts).encode()).hexdigest()
    enqueue_message(text,dedupe_key=dedupe,delivery_keys=[identity for identity,_ in alerts])


def configure(token,chat,enabled,group_chat='',topic_id=''):
    """Save primary/private and optional group/topic destinations with DPAPI."""
    if os.name!='nt':
        raise ValueError('Penyimpanan token memerlukan Windows DPAPI CurrentUser.')
    old,_,_= _credentials()
    token=token or old
    chat=str(chat or '').strip()
    group_chat=str(group_chat or '').strip()
    topic_id=str(topic_id or '').strip()
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]+',token):
        raise ValueError('Token Telegram tidak valid.')
    if chat and not re.fullmatch(r'-?\d+',chat):
        raise ValueError('Chat ID utama tidak valid.')
    if group_chat and not re.fullmatch(r'-?\d+',group_chat):
        raise ValueError('Chat ID grup tidak valid.')
    if topic_id and (not group_chat or not re.fullmatch(r'\d+',topic_id)):
        raise ValueError('Topic ID harus berupa angka dan hanya boleh digunakan bersama Chat ID grup.')
    if not chat and not group_chat:
        raise ValueError('Minimal satu tujuan Telegram (pribadi/utama atau grup) harus diisi.')
    from .strategy_postgres import _crypt
    from .maintenance_service import _atomic
    path=resolve_storage_layout().secrets/'telegram.dpapi.json'
    try:
        encrypted=_crypt(token.encode('utf-16-le'),True).hex()
        _atomic(path,{'token':encrypted,'chat':chat,'group_chat':group_chat,
                      'topic_id':topic_id,'enabled':bool(enabled)})
        _disconnect_marker().unlink(missing_ok=True)
    except Exception:
        raise ValueError('Penyimpanan DPAPI gagal; gunakan Windows dan akun yang sama.') from None
    _dpapi_file.cache_clear()
    return status()

def disconnect():
    """Disconnect delivery without deleting durable alert/outbox history.

    The marker takes precedence over environment fallbacks, so an explicit
    operator disconnect cannot silently reconnect at the next startup.
    Reconfiguration through ``configure`` removes the marker.
    """
    layout = resolve_storage_layout()
    credential_file = layout.secrets / 'telegram.dpapi.json'
    marker = _disconnect_marker()
    try:
        from .maintenance_service import _atomic
        # Write the guard first: even if a credential file is locked by Windows,
        # the marker prevents the runtime from silently reconnecting.
        _atomic(marker, {
            'disconnected': True,
            'updated_at': time.time(),
            'local_alert_history_preserved': True,
        })
        # Remove only the application-owned credential. Never touch the durable
        # outbox, target-delivery ledger, or local alert-history tables.
        credential_file.unlink(missing_ok=True)
        local = os.environ.get('LOCALAPPDATA')
        if local:
            legacy_file = Path(local) / 'DroneVideoPlatform' / 'secrets' / 'telegram.dpapi.json'
            if legacy_file != credential_file:
                legacy_file.unlink(missing_ok=True)
    except Exception as exc:
        raise ValueError('Konfigurasi Telegram diputus; periksa izin folder rahasia lokal.') from exc
    _dpapi_file.cache_clear()
    global _OUTBOX_STATUS_CACHE, _OUTBOX_STATUS_CACHE_AT
    _OUTBOX_STATUS_CACHE = None
    _OUTBOX_STATUS_CACHE_AT = 0.0
    return {
        'disconnected': True,
        'configured': False,
        'enabled': False,
        'local_alert_history_preserved': True,
        'outbox_history_preserved': True,
    }


def send_test_detailed():
    """Send a one-off test to every configured destination, reporting each result."""
    token,targets=_telegram_targets()
    if not targets:
        return {'ok':False,'sent':0,'failed':0,'targets':[],
                'reason':'no_valid_telegram_targets',
                'note':'Simpan token, aktifkan Telegram, lalu isi Chat ID tujuan.'}
    message='UAIP · UJI TELEGRAM\nPesan uji untuk memverifikasi tujuan dan izin pengiriman.'
    results=[]
    for target in targets:
        result=_send_one_detailed(message,token,target)
        result.setdefault('label',target.get('label'))
        result.setdefault('chat_id',target.get('chat_id'))
        result.setdefault('topic_id',target.get('topic_id') or '')
        results.append(result)
    sent=sum(1 for result in results if result.get('ok'))
    failed=len(results)-sent
    return {'ok':failed==0 and sent>0,'sent':sent,'failed':failed,'targets':results,
            'note':'Pesan uji dikirim ke setiap tujuan yang dikonfigurasi. Jika grup gagal, periksa membership bot, izin kirim, Chat ID supergroup, dan message_thread_id.'}


def send_test():
    """Backward-compatible all-target boolean test."""
    return bool(send_test_detailed().get('ok'))

def _probe_call(token, method, fields=None):
    """Sanitized diagnostic only; never expose URL, server text or token."""
    from urllib.error import HTTPError, URLError
    try:
        req=urllib.request.Request('https://api.telegram.org/bot'+token+'/'+method,
            data=urllib.parse.urlencode(fields or {}).encode(),method='POST')
        with urllib.request.urlopen(req,timeout=8) as response:
            payload=json.loads(response.read(65536))
        if payload.get('ok') is True and isinstance(payload.get('result'),dict): return payload['result'],None
        code=payload.get('error_code')
    except HTTPError as exc: code=exc.code
    except (TimeoutError,URLError,OSError): return None,'network_or_tls_failed'
    except Exception: return None,'invalid_response'
    return None,{400:'bad_request_or_chat_not_found',401:'invalid_token',403:'bot_forbidden',429:'rate_limited'}.get(code,'telegram_unavailable')


def diagnose(token='',chat=None):
    old,old_chat,_=_credentials(); token=token or old; chat=old_chat if chat is None else chat
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]+',token): return {'ok':False,'stage':'configuration','reason':'invalid_token_format'}
    if not re.fullmatch(r'-?\d+',chat): return {'ok':False,'stage':'configuration','reason':'invalid_chat_id'}
    bot,err=_probe_call(token,'getMe')
    if err:return {'ok':False,'stage':'getMe','reason':err}
    target,err=_probe_call(token,'getChat',{'chat_id':chat})
    if err:return {'ok':False,'stage':'getChat','reason':err}
    return {'ok':True,'stage':'getChat','bot_username':str(bot.get('username') or '')[:64],
            'chat_type':str(target.get('type') or '')[:32], 'chat_title':str(target.get('title') or '')[:128],
            'note':'Token dan akses chat terverifikasi; hak mengirim perlu diuji melalui pesan uji.'}


def diagnose_targets(token='',chat=None,group_chat=None,topic_id=None):
    """Validate primary and group destinations, including bot membership rights."""
    old_token,old_chat,enabled,old_group,old_topic=_credentials_all()
    token=token or old_token
    primary=str(chat if chat is not None else old_chat or '').strip()
    group=str(group_chat if group_chat is not None else old_group or '').strip()
    topic=str(topic_id if topic_id is not None else old_topic or '').strip()
    results=[]
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]+',token):
        return {'ok':False,'stage':'configuration','reason':'invalid_token_format','targets':[]}
    bot,err=_probe_call(token,'getMe')
    if err:
        return {'ok':False,'stage':'getMe','reason':err,'targets':[]}
    bot_id=bot.get('id')
    for label,chat_id,thread in (('primary',primary,''),('group',group,topic)):
        if not chat_id:
            continue
        if not re.fullmatch(r'-?\d+',chat_id) or (thread and not re.fullmatch(r'\d+',thread)):
            results.append({'label':label,'ok':False,'stage':'configuration','reason':'invalid_chat_or_topic_id'})
            continue
        target,err=_probe_call(token,'getChat',{'chat_id':chat_id})
        if err:
            results.append({'label':label,'ok':False,'stage':'getChat','reason':err})
            continue
        chat_type=str(target.get('type') or '')[:32]
        if thread and chat_type not in ('supergroup','group'):
            results.append({'label':label,'ok':False,'stage':'topic','reason':'topics_require_a_group'})
            continue
        detail={'label':label,'ok':True,'chat_id':chat_id,'topic_id':thread,
                'chat_type':chat_type,'chat_title':str(target.get('title') or '')[:128]}
        if chat_type in ('supergroup','group') and bot_id is not None:
            member,member_err=_probe_call(token,'getChatMember',{'chat_id':chat_id,'user_id':str(bot_id)})
            if member_err:
                detail.update({'ok':False,'stage':'getChatMember','reason':'bot_membership_unverified'})
            else:
                member_status=str(member.get('status') or '')
                detail['bot_status']=member_status
                detail['bot_is_admin']=member_status in ('administrator','creator')
                if member_status in ('left','kicked'):
                    detail.update({'ok':False,'stage':'getChatMember','reason':'bot_not_a_group_member'})
                elif member_status=='restricted' and not bool(member.get('can_send_messages')):
                    detail.update({'ok':False,'stage':'permissions','reason':'bot_cannot_send_messages'})
                elif member_status not in ('administrator','creator','member','restricted'):
                    detail.update({'ok':False,'stage':'getChatMember','reason':'bot_membership_unverified'})
        results.append(detail)
    group_configured=bool(group)
    return {'ok':bool(results) and all(x['ok'] for x in results),
            'bot_username':str(bot.get('username') or '')[:64],
            'group_configured':group_configured,
            'targets':results,
            'note':('Bot dan keanggotaan tujuan terverifikasi; pesan uji tetap diperlukan untuk membuktikan izin kirim/topic.' if group_configured else 'Chat ID grup belum diisi; laporan hanya akan dikirim ke tujuan utama yang dikonfigurasi.')}
