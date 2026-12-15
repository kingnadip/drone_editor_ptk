"""Non-geospatial operational endpoints for the local workspace."""
from __future__ import annotations
from fastapi import APIRouter, HTTPException, Depends, Request
from ..core.uaip import resources
from ..services import maintenance_service
from .routes_multipc import local_only

router=APIRouter(prefix='/api/v2',tags=['UAIP operations'])

@router.get('/operations/status')
def operation_status():
    from ..core.uaip import artifacts
    from ..services.monitoring_dashboard import throughput
    from ..services import reporting_service, monitoring_ui_snapshot, strategy_postgres
    return {
        'maintenance': maintenance_service.status(),
        'reporting': reporting_service.status(),
        'strategy_postgres': strategy_postgres.status(),
        'monitoring_snapshot_refresh': monitoring_ui_snapshot.status(),
        'hourly_production': __import__('app.services.hourly_production',fromlist=['status']).status(),
        'rolling_compilation': __import__('app.services.rolling_compilation',fromlist=['status']).status(),
        'resources': resources.resource_snapshot(),
        'recent_artifacts': artifacts.list_artifacts(10),
        'throughput': throughput(),
    }

@router.get('/operations/throughput')
def operation_throughput():
    from ..services.monitoring_dashboard import throughput
    return throughput()

@router.get('/operations/hourly-production')
def hourly_production_status():
    from ..services.hourly_production import status
    return status()

@router.put('/operations/hourly-production',dependencies=[Depends(local_only)])
def hourly_production_config(body: dict):
    from ..services.hourly_production import configure
    try:return configure(body)
    except (ValueError,TypeError) as exc:raise HTTPException(422,str(exc)) from exc

@router.get('/operations/rolling-compilation')
def rolling_compilation_status():
    from ..services.rolling_compilation import status
    return status()

@router.put('/operations/rolling-compilation',dependencies=[Depends(local_only)])
def rolling_compilation_config(body: dict):
    from ..services.rolling_compilation import configure
    try:return configure(body)
    except (ValueError,TypeError) as exc:raise HTTPException(422,str(exc)) from exc

@router.post('/operations/rolling-compilation/run',dependencies=[Depends(local_only)])
def rolling_compilation_run(body: dict | None = None):
    from ..services.rolling_compilation import run_once
    body = body or {}
    try:return run_once(node=body.get("node"), end_date=body.get("end_date"))
    except (ValueError,TypeError) as exc:raise HTTPException(422,str(exc)) from exc

@router.post('/operations/maintenance')
def maintenance():
    return maintenance_service.run_maintenance()

@router.get('/monitoring/registry',dependencies=[Depends(local_only)])
def monitoring_registry():
    from ..services.monitoring_dashboard import node_registry
    return node_registry()

@router.get('/monitoring/hourly-ui',dependencies=[Depends(local_only)])
async def hourly_ui(date: str|None=None):
    from ..services.monitoring_ui_snapshot import snapshot
    try:
        return snapshot(date)
    except ValueError as e:
        raise HTTPException(422,str(e)) from e

@router.get('/monitoring/hourly')
def hourly_monitoring(date: str|None=None, year:int|None=None, month:int|None=None):
    from ..services.monitoring_dashboard import dashboard
    try:
        return dashboard(date,year=year,month=month)
    except ValueError as e:
        raise HTTPException(422,str(e)) from e

@router.get('/monitoring/hourly.csv')
def hourly_monitoring_csv(date: str|None=None, year:int|None=None, mode:str='received', month:int|None=None, priority_only:bool=False):
    from ..services.monitoring_dashboard import dashboard,csv_report
    from fastapi.responses import Response
    try:
        data=dashboard(date,year=year,month=month)
    except ValueError as e:
        raise HTTPException(422,str(e)) from e
    period=f'{year}-{month:02d}' if month is not None else data.get('year') or data.get('date') or 'monitoring'
    if priority_only:
        data={**data,'rows':[row for row in data['rows'] if row['priority'] or row['critical']]}
    column='reported_hours' if mode in {'received','reported'} else 'exported_hours' if mode=='exported' else 'hours'
    return Response('\ufeff'+csv_report(data,column),media_type='text/csv; charset=utf-8',
                    headers={'Content-Disposition':f'attachment; filename=monitoring-{period}.csv'})

@router.get('/operations/network')
def network_status():
    from ..services.network_guard import status
    return status()

@router.get('/monitoring/telegram/status')
def telegram_status():
    from ..services.telegram_alerts import status
    return status()

from pydantic import BaseModel, Field, model_validator, field_validator
from datetime import date as CalendarDate
from ..core.calendar_bounds import validate_calendar_date
from typing import Literal

class InstitutionalOptions(BaseModel):
    subtitle: str = Field(default='', max_length=160)
    reference_date: CalendarDate | None = None
    period_start: CalendarDate | None = None
    period_end: CalendarDate | None = None
    opacity: float = Field(default=.78, ge=.55, le=1)
    panel_scale: float = Field(default=1, ge=.75, le=1.5)
    window_minutes: int = Field(default=0, ge=0, le=60)
    show_empty_statistics: bool = False

    @field_validator('reference_date','period_start','period_end')
    @classmethod
    def bound_institutional_dates(cls, value):
        return validate_calendar_date(value) if value is not None else value

    @model_validator(mode='after')
    def check_period(self):
        if bool(self.period_start)!=bool(self.period_end) or (self.period_start and self.period_start>self.period_end):raise ValueError('Periode kegiatan harus lengkap dan berurutan.')
        return self

class OfficialStatisticsBody(BaseModel):
    passengers: int | None = Field(default=None,ge=0,le=999999999)
    vehicles: int | None = Field(default=None,ge=0,le=999999999)
    source: str = Field(default='',max_length=160)
    coverage: str = Field(default='',max_length=100)

class DailyRenderBody(BaseModel):
    node: str = Field(max_length=200)
    date: str = Field(pattern=r'^\d{4}-\d{2}-\d{2}$')
    seconds: int = Field(default=15, ge=5, le=60)

    @field_validator('date')
    @classmethod
    def bound_render_date(cls, value):
        return validate_calendar_date(value).isoformat()
    resolution: Literal['720p','1080p'] = '1080p'
    strict: bool = False
    progressive: bool = False
    qa_only: bool = False
    title: str = Field(default='MONITORING TRANSPORTASI', max_length=80)
    accent: str = Field(default='#38bdf8', pattern=r'^#[0-9a-fA-F]{6}$')
    panel: str = Field(default='#091423', pattern=r'^#[0-9a-fA-F]{6}$')
    secondary: str = Field(default='#4a586b', pattern=r'^#[0-9a-fA-F]{6}$')
    style: Literal['classic','broadcast','minimal','frame','ribbon','cinema','institutional'] = 'classic'
    effect: Literal['none','fade','slide','rise','reveal'] = 'none'
    opening: int = Field(default=0, ge=0, le=10)
    closing: int = Field(default=0, ge=0, le=10)
    encoder: Literal['cpu','nvenc','qsv','amf'] = 'cpu'
    selection: Literal['center','quality'] = 'center'
    institutional: InstitutionalOptions = Field(default_factory=InstitutionalOptions)
    logo: str | None = Field(default=None, max_length=12000000)
    artwork: str | None = Field(default=None, max_length=12000000)
    scene_template_id: str | None = Field(default=None,pattern=r'^scene_[a-f0-9]{12}$')

@router.get('/monitoring/daily')
def daily_monitoring(year:int|None=None, month:int|None=None, day:int|None=None, node:str|None=None):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from ..services.daily_monitoring import daily_snapshot
    from ..services.monitoring_dashboard import config
    # No date/range means the live Jakarta calendar day. A month-only request
    # still selects one day (today when it is the current month, otherwise day 1)
    # while period_summary continues to describe the complete requested month.
    try:
        if year is None and month is None and day is None:
            today=datetime.now(ZoneInfo(config()['timezone'])).date()
            year,month,day=today.year,today.month,today.day
        elif year is None or month is None:
            raise ValueError('Tahun dan bulan harus dipilih bersama; tanpa tanggal sistem memakai hari ini.')
        elif day is None:
            today=datetime.now(ZoneInfo(config()['timezone'])).date()
            day=today.day if (int(year),int(month))==(today.year,today.month) else 1
        return daily_snapshot(year,month,day,node)
    except ValueError as e: raise HTTPException(422,str(e)) from e

@router.post('/monitoring/daily/render', status_code=202, dependencies=[Depends(local_only)])
def daily_render(body:DailyRenderBody, resume:bool=False):
    from ..services.daily_monitoring import submit
    try: return submit(body.node,body.date,body.model_dump(mode='json',exclude={'node','date','logo','artwork'}),body.logo,body.artwork,resume=resume)
    except ValueError as e: raise HTTPException(422,str(e)) from e

@router.post('/monitoring/daily/compiler-project', dependencies=[Depends(local_only)])
def daily_compiler_project(body:DailyRenderBody):
    from ..compiler.daily_bridge import make_project
    from ..compiler.store import CompilerError
    try:
        return make_project(body.node,body.date,body.model_dump(mode='json',exclude={'node','date','logo','artwork'}),body.logo,body.artwork)
    except (ValueError,CompilerError) as e:raise HTTPException(422,str(e)) from e
    except (OSError,RuntimeError) as e:raise HTTPException(422,'Proyek Compiler tidak dapat dibuat. Periksa media, aset dan kapasitas disk.') from e

class ComparisonBody(DailyRenderBody):
    other_node: str = Field(max_length=200)
    other_date: CalendarDate
    layout: Literal['side_by_side','stacked']='side_by_side'

    @field_validator('other_date')
    @classmethod
    def bound_comparison_date(cls, value):
        return validate_calendar_date(value)
    hour_a:int|None=Field(default=None,ge=0,le=23)
    hour_b:int|None=Field(default=None,ge=0,le=23)

@router.post('/monitoring/daily/comparison-project',dependencies=[Depends(local_only)])
def comparison_project(body:ComparisonBody):
    from ..compiler.comparison import make_comparison
    from ..compiler.store import CompilerError
    try:
        return make_comparison((body.node,body.date),(body.other_node,body.other_date.isoformat()),body.model_dump(mode='json',exclude={'node','date','logo','artwork','other_node','other_date','layout','hour_a','hour_b'}),body.logo,body.artwork,body.layout,body.hour_a,body.hour_b)
    except (ValueError,CompilerError) as e:raise HTTPException(422,str(e)) from e
    except (OSError,RuntimeError) as e:raise HTTPException(422,'Perbandingan tidak dapat dibuat. Periksa media, aset, dan kapasitas disk.') from e

@router.get('/monitoring/daily/source-options',dependencies=[Depends(local_only)])
def source_options(node:str,date:CalendarDate,qa_only:bool=False):
    from ..services import daily_monitoring as dm
    try:
        date=validate_calendar_date(date)
        return dm.source_options(node,date.isoformat(),qa_only)
    except ValueError as e:raise HTTPException(422,str(e)) from e

@router.get('/monitoring/daily/production-status',dependencies=[Depends(local_only)])
def production_status(node:str,date:CalendarDate):
    from ..services import daily_monitoring as dm
    try:
        date=validate_calendar_date(date)
        return dm.production_status(node,date.isoformat())
    except ValueError as e:raise HTTPException(422,str(e)) from e

class BriefingSource(BaseModel):
    node:str=Field(max_length=200)
    date:CalendarDate
    hour:int=Field(ge=0,le=23)
    video_id:int|None=Field(default=None,gt=0)

    @field_validator('date')
    @classmethod
    def bound_briefing_date(cls, value):
        return validate_calendar_date(value)

class BriefingBody(DailyRenderBody):
    mode:Literal['side_by_side','stacked','quad','pip','highlights','briefing']
    sources:list[BriefingSource]=Field(min_length=1,max_length=24)
    auto_export:bool=True

@router.post('/monitoring/daily/briefing-project',dependencies=[Depends(local_only)])
def briefing_project(body:BriefingBody):
    from ..compiler.briefing import make
    from ..compiler.store import CompilerError
    try:
        result=make(body.mode,[(v.node,v.date.isoformat(),v.hour,v.video_id) for v in body.sources],body.model_dump(mode='json',exclude={'node','date','logo','artwork','mode','sources','auto_export'}),body.logo,body.artwork)
        if body.auto_export:
            from ..compiler import render,store
            try:result['render_job']=render.start_render(result['id'],store.get_project(result['id'])['export'],None)
            except (ValueError,CompilerError,OSError,RuntimeError) as exc:result['render_error']=str(exc)
        return result
    except (ValueError,CompilerError) as e:raise HTTPException(422,str(e)) from e
    except (OSError,RuntimeError) as e:raise HTTPException(422,'Proyek tidak dapat dibuat. Periksa media, aset dan disk.') from e

@router.post('/monitoring/daily/preview', dependencies=[Depends(local_only)])
def daily_preview(body:DailyRenderBody,hour:int=0,card:Literal['opening','closing']|None=None):
    from ..services.daily_monitoring import preview_frame
    from fastapi.responses import Response
    try:
        content=preview_frame(body.node,body.date,hour,body.model_dump(mode='json',exclude={'node','date','logo','artwork'}),body.logo,body.artwork,card=card)
        return Response(content,media_type='image/jpeg',headers={'Cache-Control':'no-store'})
    except ValueError as e:raise HTTPException(422,str(e)) from e
    except (OSError,RuntimeError) as e:raise HTTPException(422,'Preview tidak dapat dibuat. Periksa file dan FFmpeg.') from e

@router.get('/monitoring/daily/official-statistics', dependencies=[Depends(local_only)])
def daily_statistics(node:str,date:str):
    from ..services.daily_monitoring import official_statistics
    try:return official_statistics(node,date)
    except ValueError as e:raise HTTPException(422,str(e)) from e

@router.put('/monitoring/daily/official-statistics', dependencies=[Depends(local_only)])
def daily_statistics_save(node:str,date:str,body:OfficialStatisticsBody):
    from ..services.daily_monitoring import save_official_statistics
    try:return save_official_statistics(node,date,body.model_dump())
    except ValueError as e:raise HTTPException(422,str(e)) from e

@router.get('/monitoring/daily/output')
def daily_output(node:str, date:str, version:str|None=None):
    from ..services.daily_monitoring import output
    from fastapi.responses import FileResponse
    from ..services.naming_service import to_token
    try: return FileResponse(output(node,date,version),media_type='video/mp4',filename=f'{to_token(node,"Simpul")}_{date}_DAILY.mp4')
    except (ValueError,FileNotFoundError) as e: raise HTTPException(404,str(e)) from e

@router.get('/monitoring/daily/template')
def daily_template(name:str="default"):
    from ..services.daily_monitoring import load_template
    try: return {'template':load_template(name)}
    except ValueError as e: raise HTTPException(422,str(e)) from e

@router.put('/monitoring/daily/template', dependencies=[Depends(local_only)])
def daily_template_save(body:DailyRenderBody,name:str="default"):
    from ..services.daily_monitoring import save_template
    try: return save_template(body.model_dump(mode='json',exclude={'node','date','logo','artwork'}),body.logo,body.artwork,name=name)
    except ValueError as e: raise HTTPException(422,str(e)) from e

@router.get('/monitoring/daily/templates')
def daily_templates():
    from ..services.daily_monitoring import template_list
    return {'names':template_list()}

@router.get('/monitoring/daily/versions')
def daily_versions(node:str,date:str):
    from ..services.daily_monitoring import versions
    try:return {'versions':versions(node,date)}
    except ValueError as e:raise HTTPException(422,str(e)) from e

@router.post('/monitoring/daily/protect-master',dependencies=[Depends(local_only)])
def protect_master(node:str,date:CalendarDate,version:str):
    from ..services import daily_monitoring as dm
    try:return dm.protect_master(node,date.isoformat(),version)
    except (ValueError,OSError) as e:raise HTTPException(422,str(e)) from e


class ScheduleBody(BaseModel):
    enabled: bool=False
    hour: int=Field(default=2,ge=0,le=23)
    preset: str=Field(default='default',max_length=48)
    progressive: bool=False
    minimum_clips: int=Field(default=2,ge=1,le=24)
    lookback_days: int=Field(default=7,ge=1,le=60)
    qa_only: bool | None = None

@router.get('/monitoring/daily/schedule')
def daily_schedule():
    from ..services.daily_monitoring import scheduler_config
    return scheduler_config()

@router.put('/monitoring/daily/schedule',dependencies=[Depends(local_only)])
def daily_schedule_save(body:ScheduleBody):
    from ..services.daily_monitoring import configure_scheduler
    try:return configure_scheduler(body.enabled,body.hour,body.preset,body.progressive,body.minimum_clips,body.lookback_days,body.qa_only)
    except ValueError as e:raise HTTPException(422,str(e)) from e

@router.get('/operations/doctor',dependencies=[Depends(local_only)])
def doctor():
    import shutil,sqlite3
    from ..core.config import paths
    from ..services import daily_monitoring as dm
    checks={}
    try:
        from contextlib import closing
        with closing(sqlite3.connect(paths.database.resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as c:
            checks['database']=c.execute('PRAGMA quick_check(1)').fetchone()[0]
    except Exception:checks['database']='unavailable'
    for name,fn in [('ffmpeg',dm.ffmpeg_exe),('ffprobe',dm.ffprobe_exe)]:
        try:dm._run([fn(),'-version'],10);checks[name]='ok'
        except Exception:checks[name]='unavailable'
    checks['nodes']=len(dm.lookup(dm.config())[0]);checks['disk_free_bytes']=shutil.disk_usage(paths.data).free
    checks['scheduler']=dm.scheduler_config();checks['maintenance']=maintenance_service.status().get('status','unknown')
    return checks

@router.get('/monitoring/daily/assets')
def daily_assets():
    from ..services.daily_monitoring import library_assets
    return {'assets':library_assets()}

@router.get('/monitoring/daily/assets/{asset_id}')
def daily_asset(asset_id:str):
    from ..services.daily_monitoring import library_asset
    try:return library_asset(asset_id)
    except (ValueError,FileNotFoundError) as e:raise HTTPException(404,str(e)) from e

# Local-only settings, including same-origin check for credential operations.
from fastapi import Request

def local_settings(request: Request):
    local_only(request)
    origin=request.headers.get('origin')
    if origin and origin not in ('http://'+request.headers.get('host',''),'https://'+request.headers.get('host','')):
        raise HTTPException(403,'Origin tidak diizinkan.')

@router.get('/operations/maintenance/policy',dependencies=[Depends(local_settings)])
def maintenance_policy_get():
    from ..services.maintenance_policy import get
    return get()

@router.put('/operations/maintenance/policy',dependencies=[Depends(local_settings)])
async def maintenance_policy_put(request:Request):
    from ..services.maintenance_policy import save
    try:return save(await request.json())
    except (ValueError,OSError,TypeError):raise HTTPException(422,'Kebijakan maintenance tidak valid atau gagal disimpan.') from None

@router.get('/operations/reporting/status',dependencies=[Depends(local_settings)])
def reporting_status():
    from ..services.reporting_service import status
    return status()


@router.get('/operations/telegram',dependencies=[Depends(local_settings)])
def telegram_config_get():
    from ..services import telegram_alerts as ta
    _,chat,enabled,group_chat,topic_id=ta._credentials_all()
    return {**ta.status(),'chat_id':chat,'group_chat_id':group_chat,'topic_id':topic_id}

@router.put('/operations/telegram',dependencies=[Depends(local_settings)])
async def telegram_config_put(request:Request):
    from ..services import telegram_alerts as ta
    try:
        raw=await request.json()
        allowed={'token','chat_id','group_chat_id','topic_id','enabled'}
        if not isinstance(raw,dict) or set(raw)-allowed:raise ValueError()
        token=raw.get('token','');chat=raw.get('chat_id','')
        group_chat=raw.get('group_chat_id','');topic=raw.get('topic_id','')
        enabled=raw.get('enabled',False)
        if (not isinstance(token,str) or len(token)>256 or
            not isinstance(chat,str) or len(chat)>32 or
            not isinstance(group_chat,str) or len(group_chat)>32 or
            not isinstance(topic,str) or len(topic)>32 or type(enabled) is not bool):raise ValueError()
        return ta.configure(token.strip(),chat.strip(),enabled,group_chat.strip(),topic.strip())
    except ValueError:
        # Do not echo input values, even on malformed JSON.
        raise HTTPException(422,'Token/Chat ID/Topic tidak valid atau DPAPI gagal. Gunakan Windows dan akun yang sama.') from None

@router.post('/operations/telegram/disconnect',dependencies=[Depends(local_settings)])
def telegram_disconnect():
    from ..services.telegram_alerts import disconnect
    try: return disconnect()
    except ValueError as e: raise HTTPException(409,str(e)) from None


@router.post('/operations/telegram/test',dependencies=[Depends(local_settings)])
def telegram_test():
    from ..services.telegram_alerts import send_test_detailed
    # Return per-target outcomes so a private-chat success cannot mask a group
    # delivery failure. The UI can show exactly which destination needs repair.
    return send_test_detailed()

@router.post('/operations/maintenance/cleanup',dependencies=[Depends(local_settings)])
def cleanup_scratch(apply:bool=False):
    return maintenance_service.cleanup_scratch(apply)

@router.post('/operations/telegram/diagnose',dependencies=[Depends(local_settings)])
async def telegram_diagnose(request:Request):
    from ..services.telegram_alerts import diagnose_targets
    from starlette.concurrency import run_in_threadpool
    try:
        raw=await request.json()
        if not isinstance(raw,dict) or set(raw)-{'token','chat_id','group_chat_id','topic_id'}:raise ValueError()
        token=raw.get('token',''); chat=raw.get('chat_id') if 'chat_id' in raw else None
        group_chat=raw.get('group_chat_id') if 'group_chat_id' in raw else None; topic=raw.get('topic_id') if 'topic_id' in raw else None
        if (not isinstance(token,str) or len(token)>256 or
            (chat is not None and (not isinstance(chat,str) or len(chat)>32)) or
            (group_chat is not None and (not isinstance(group_chat,str) or len(group_chat)>32)) or
            (topic is not None and (not isinstance(topic,str) or len(topic)>32))):raise ValueError()
    except Exception:raise HTTPException(422,'Format konfigurasi diagnostik tidak valid.') from None
    return await run_in_threadpool(diagnose_targets,token.strip(),chat.strip() if isinstance(chat,str) else None,group_chat.strip() if isinstance(group_chat,str) else None,topic.strip() if isinstance(topic,str) else None)

@router.get('/preferences/{namespace}',dependencies=[Depends(local_only)])
def persistent_preferences_get(namespace:str):
    from ..services import persistent_preferences
    try:return persistent_preferences.get(namespace)
    except ValueError as exc:raise HTTPException(404,str(exc)) from None

@router.put('/preferences/{namespace}',dependencies=[Depends(local_only)])
async def persistent_preferences_put(namespace:str,request:Request):
    from ..services import persistent_preferences
    try:
        raw=await request.json()
        return persistent_preferences.save(namespace,raw)
    except ValueError as exc:raise HTTPException(422,str(exc)) from None
