from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from .routes_multipc import local_only
from fastapi import Depends
from ..services import reporting_service
router=APIRouter(prefix='/api/v2/reporting',tags=['Operational reporting'],dependencies=[Depends(local_only)])
@router.post('/bundle/{kind}')
def bundle(kind:str):
    try:
        d=reporting_service.build_bundle(kind)
        return FileResponse(d['path'],media_type='application/zip',filename=d['filename'])
    except ValueError as e: raise HTTPException(404,str(e))
@router.post('/bundle/hourly')
def hourly():
    try:
        d=reporting_service.hourly_bundle()
        return FileResponse(d['path'],media_type='application/zip',filename=d['filename'])
    except ValueError as e: raise HTTPException(404,str(e))
@router.get('/bundle/status')
def status():
    from ..core.config import paths
    p=paths.exports/'bundles'
    return {'directory':str(p),'bundles':[{'name':x.name,'bytes':x.stat().st_size,'modified':x.stat().st_mtime} for x in sorted(p.glob('*.zip'),key=lambda x:x.stat().st_mtime,reverse=True)[:30]] if p.exists() else []}
