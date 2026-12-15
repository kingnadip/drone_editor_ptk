"""Called by the owner launcher after repeated failures, even if backend is down.
No credential passed via command line; no inbound bot commands.
"""
import argparse,sys,time,socket,json,os
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'backend'))

def notify(event,failures):
    from app.core.config import paths
    from app.services import telegram_alerts as ta,maintenance_policy as policy
    from app.services.maintenance_service import _atomic
    marker=paths.data/'maintenance'/'watchdog-telegram.json'
    try:old=json.loads(marker.read_text(encoding='utf8'))
    except (ValueError,OSError):old={}
    if not ta.status()['enabled'] or not ta.status()['configured']:return False
    cfg=policy.get();now=time.time()
    if event=='failed':
        if failures<cfg['watchdog_alert_after'] or (old.get('active') and now-old.get('at',0)<cfg['alert_cooldown_minutes']*60):return False
        msg=f'Backend belum pulih setelah {failures} kegagalan. Launcher akan mencoba lagi dengan backoff. Periksa PC lokal.'
        # Record incident before sending so a network outage does not erase it.
        _atomic(marker,{**old,'pending_failure':True,'failures':failures})
    else:
        if not old.get('active') and not old.get('pending_failure'):return False
        msg='Backend kembali merespons health check. Periksa pekerjaan yang terinterupsi.'
        if old.get('pending_failure') and not old.get('active'):msg+=' Peringatan sebelumnya tidak terkirim.'
    if ta.send('UAIP | WATCHDOG '+('GAGAL PULIH' if event=='failed' else 'PULIH')+'\nPC: '+socket.gethostname()[:80]+'\nWaktu: '+policy.now().strftime('%d/%m/%Y %H:%M WIB')+'\n'+msg):
        _atomic(marker,{'active':event=='failed','pending_failure':False,'at':now});return True
    return False

if __name__=='__main__':
    a=argparse.ArgumentParser();a.add_argument('event',choices=['failed','recovered']);a.add_argument('--failures',type=int,default=0);args=a.parse_args()
    try:notify(args.event,args.failures)
    except Exception:pass  # do not expose Telegram URL or token
