"""Small durable UI/config preference store in the local UAIP SQLite database.

Secrets are explicitly rejected. Credentials continue to use Windows DPAPI files.
"""
from __future__ import annotations
import json,time
from ..core.uaip import store

_ALLOWED={'ui','downloader','sources','compiler'}
_MAX=64*1024
_SECRET_KEYS={'token','bot_token','password','secret','api_key','authorization','cookie'}

def _schema(con):
    con.execute('''CREATE TABLE IF NOT EXISTS dvp_persistent_preferences(
      namespace TEXT PRIMARY KEY,payload_json TEXT NOT NULL,updated_at REAL NOT NULL,revision INTEGER NOT NULL DEFAULT 1)''')

def _validate(namespace,payload):
    if namespace not in _ALLOWED:raise ValueError('Namespace preferensi tidak diizinkan.')
    if not isinstance(payload,dict):raise ValueError('Preferensi harus berupa objek JSON.')
    def walk(value):
        if isinstance(value,dict):
            for key,item in value.items():
                if str(key).lower() in _SECRET_KEYS:raise ValueError('Kredensial tidak boleh disimpan pada preferensi umum.')
                walk(item)
        elif isinstance(value,list):
            for item in value:walk(item)
    walk(payload)
    raw=json.dumps(payload,ensure_ascii=False,separators=(',',':'),allow_nan=False)
    if len(raw.encode('utf8'))>_MAX:raise ValueError('Preferensi melebihi 64 KiB.')
    return raw

def get(namespace):
    if namespace not in _ALLOWED:raise ValueError('Namespace preferensi tidak diizinkan.')
    with store.connect() as con:
        _schema(con);row=con.execute('SELECT payload_json,updated_at,revision FROM dvp_persistent_preferences WHERE namespace=?',(namespace,)).fetchone()
    if not row:return {'namespace':namespace,'exists':False,'revision':0,'payload':{}}
    return {'namespace':namespace,'exists':True,'revision':int(row['revision']),'updated_at':row['updated_at'],'payload':json.loads(row['payload_json'])}

def save(namespace,payload):
    raw=_validate(namespace,payload);now=time.time()
    with store.connect() as con:
        _schema(con)
        con.execute('''INSERT INTO dvp_persistent_preferences(namespace,payload_json,updated_at,revision) VALUES(?,?,?,1)
          ON CONFLICT(namespace) DO UPDATE SET payload_json=excluded.payload_json,updated_at=excluded.updated_at,revision=dvp_persistent_preferences.revision+1''',(namespace,raw,now))
        row=con.execute('SELECT revision FROM dvp_persistent_preferences WHERE namespace=?',(namespace,)).fetchone()
    return {'namespace':namespace,'saved':True,'revision':int(row['revision']),'updated_at':now}
