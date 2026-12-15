"""Loopback-only connection form. Never return credentials or raw database errors."""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from .routes_multipc import local_only,body
from ..services import strategy_postgres as s
router=APIRouter(prefix='/api/v2/strategy',tags=['Strategi PostgreSQL'],dependencies=[Depends(local_only)])

def response(data):return JSONResponse(data,headers={'Cache-Control':'no-store'})

@router.get('/status')
def status():return response(s.status())

@router.post('/test')
async def test(request:Request):
    d=await body(request);return response(await run_in_threadpool(s.test_connection,d))

@router.post('/configure')
async def configure(request:Request):
    d=await body(request)
    if not s.is_reader():raise HTTPException(409,'Hanya koordinator cluster yang mengakses PostgreSQL')
    try:return response(await run_in_threadpool(s.save,d))
    except s.StrategyConfigError as exc:
        return JSONResponse({'detail':str(exc),'reason':exc.code,'stage':'configuration'},status_code=409 if exc.code=='busy' else 400,headers={'Cache-Control':'no-store'})
    except Exception:
        raise HTTPException(500,'Konfigurasi tidak dapat disimpan. Periksa penyimpanan lokal, DPAPI, dan log aplikasi.') from None

@router.post('/disconnect')
def disconnect():
    try:return response(s.disconnect())
    except s.StrategyConfigError as exc:
        return JSONResponse({'detail':str(exc),'reason':exc.code,'stage':'disconnect'},status_code=409 if exc.code=='busy' else 400,headers={'Cache-Control':'no-store'})

@router.post('/sync')
async def sync(request:Request):
    await body(request);return response(await run_in_threadpool(s.sync_once))

@router.post('/driver')
async def driver(request:Request):
    await body(request)
    if not s.is_reader():raise HTTPException(409,'Hanya koordinator membutuhkan driver')
    return response(await run_in_threadpool(s.install_driver))
