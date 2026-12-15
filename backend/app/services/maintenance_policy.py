"""Conservative 24/7 policy. No age-only deletion of operational files."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo
from ..core.config import paths

DEFAULT={'interval_minutes':15,'backup_hour':1,'disk_free_gib':10,'backup_budget_seconds':45,'report_enabled':True,'report_hour':7,'alert_cooldown_minutes':360,'watchdog_seconds':30,'watchdog_misses':3,'watchdog_alert_after':3,'scratch_retention_days':3,'planning_days':60}
BOUNDS={'interval_minutes':(5,120),'backup_hour':(0,23),'disk_free_gib':(2,500),'backup_budget_seconds':(15,300),'report_hour':(0,23),'alert_cooldown_minutes':(15,1440),'watchdog_seconds':(15,300),'watchdog_misses':(2,10),'watchdog_alert_after':(2,10),'scratch_retention_days':(2,30),'planning_days':(7,3650)}

def validate(raw):
    if not isinstance(raw,dict) or set(raw)-set(DEFAULT):raise ValueError('Kebijakan maintenance tidak valid.')
    out={**DEFAULT,**raw}
    for k,(lo,hi) in BOUNDS.items():
        if type(out[k]) is not int or not lo<=out[k]<=hi:raise ValueError(f'{k}: {lo}–{hi}.')
    if type(out['report_enabled']) is not bool:raise ValueError('report_enabled harus boolean.')
    return out

def get():
    try:return validate(json.loads((paths.data/'maintenance'/'policy.json').read_text(encoding='utf8')))
    except (ValueError,OSError):return dict(DEFAULT)

def save(raw):
    from .maintenance_service import _atomic
    result=validate(raw);_atomic(paths.data/'maintenance'/'policy.json',result);return result

def now():return datetime.now(ZoneInfo('Asia/Jakarta'))
