import json, threading, time, shutil, subprocess
from datetime import datetime
import pytest
from PIL import Image
from app.services import daily_monitoring as dm, editorial_pipeline as ep, institutional_template as inst
from app.services.editorial_metadata import resolve
from app.core.uaip import admission
from app.database import db
from test_rev134_daily_monitoring import workspace


def test_production_fifo_and_role_metrics(monkeypatch):
    monkeypatch.setattr(admission,'capacity',lambda:1)
    admission.reset_shutdown();order=[];threads=[]
    def work(role):
        with admission.slot(role=role):order.append(role)
    with admission.slot(role='holder'):
        for role in ('compiler','trimmer','daily_render'):
            t=threading.Thread(target=work,args=(role,),daemon=True);t.start();threads.append(t)
            deadline=time.monotonic()+3
            while admission.admission_status()['waiting_roles'].get(role,0)!=1 and time.monotonic()<deadline:time.sleep(.01)
            assert admission.admission_status()['waiting_roles'][role]==1
    for t in threads:t.join(3)
    assert order==['compiler','trimmer','daily_render']
    assert not admission.admission_status()['active_roles']
    assert admission.admission_status()['recent_slots'][-1]['role']=='daily_render'


def test_canonical_name_metadata_without_guessing_year():
    _,aliases=dm.lookup(dm.config()); row={'filename':'Clipped_26.12_00.00_Pelabuhan Gilimanuk_Lancar.mp4','event_date':'2025-12-26','location_name':'Pelabuhan Gilimanuk Menunggu Analisis Ai'}
    assert resolve(row,aliases)==('Pel. Gilimanuk','2025-12-26','00:00','Normal Lancar','canonical_filename')
    assert resolve({**row,'event_date':None},aliases)[1] is None
    assert resolve({**row,'event_date':'2025-12-27'},aliases)[-1]=='filename_conflict'
    assert resolve({**row,'event_time':'08:00'},aliases)[-1]=='filename_conflict'
    assert resolve({**row,'location_name':'GT Kalikangkung'},aliases)[-1]=='filename_conflict'


def test_metadata_only_current_neural_qa_and_actual_automatic_render(workspace,monkeypatch):
    if not shutil.which('ffmpeg'):pytest.skip('FFmpeg unavailable')
    node='Pel. Gilimanuk';day='2025-12-26';source=workspace/'source.mp4'
    subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i','testsrc2=s=320x180:r=30','-t','5','-threads','1','-c:v','libx264','-pix_fmt','yuv420p',str(source)],check=True)
    out=workspace/'qa.mp4';shutil.copyfile(source,out)
    monkeypatch.setattr(ep,'_PLANS_FILE',workspace/'plans.json');monkeypatch.setattr(ep,'_PLAN_CACHE',None)
    pid=db.insert('projects',{'name':'Gilimanuk','template_code':db.query('SELECT code FROM templates')[0]['code'],'created_at':db.now_iso(),'updated_at':db.now_iso()})
    plans={};ids=[];jobs=[]
    for hour in (0,1):
        vid=db.insert('source_videos',{'project_id':pid,'filename':f'Clipped_26.12_{hour:02d}.00_Pelabuhan Gilimanuk_Lancar.mp4','path':str(source),'event_date':day,'event_time':None,'location_name':'Pelabuhan Gilimanuk Menunggu Analisis AI','uploaded_at':db.now_iso()});ids.append(vid)
        j=db.insert('analysis_jobs',{'video_id':vid,'status':'done','is_heuristic':0,'result_json':{'detector_available':True},'started_at':db.now_iso(),'finished_at':db.now_iso()});jobs.append(j)
        plans[str(vid)]={'id':str(vid),'source':{'video_id':vid,**ep._signature(str(source))},'creation_trimmer_job_id':j,'auto_generated':True,'auto_render_status':'completed','auto_render_qa':{'status':'technical_pass_content_unverified'},'auto_render_output_path':str(out),'created_at':db.now_iso()}
    ep._write(ep._PLANS_FILE,plans)
    cfg=dm.config();_,aliases=dm.lookup(cfg);start,end=dm._period(2025,12,26)
    groups,*_=dm._records(start,end,cfg,aliases)
    assert len(groups)==2
    for h in (0,1):
        item=next(iter(groups[(node,day,h)].values()));assert item['qa_ready'] and item['path']==str(out) and item['metadata_origin']=='canonical_filename'
    assert dm.daily(2025,12,26,node)['rows'][0]['qa_ready_slots']==2
    preset=dm.load_template('institutional_nataru_2025');settings={**preset,'seconds':5,'opening':1,'resolution':'720p'}
    folder=dm._folder(node,day);folder.mkdir(parents=True);job={'id':'a'*32,'status':'queued','progress':0}
    # Gate uses admission in the real submit worker. Unit integration below uses
    # a deterministic single local slot instead of host hardware thresholds.
    monkeypatch.setattr(admission,'capacity',lambda:1);admission.reset_shutdown()
    dm._render_worker(node,day,job,settings,folder,None,None,groups)
    assert job['status']=='done',job
    rec=dm._read(folder/job['id']/'manifest.json');assert rec['actual_clips']==2
    assert rec['settings']['institutional']['reference_date']=='2025-12-25'
    assert rec['slots'][0]['time'].startswith(day+'T00:00')
    assert rec['qa']['decode']=='passed' and abs(dm._duration(dm.output(node,day))-11)<.25
    assert inst.day_offset(day,rec['settings']['institutional']['reference_date'])=='H+1'
    assert any(v['role']=='daily_render' for v in admission.admission_status()['recent_slots'])
    # A current heuristic/fallback-only result is not eligible for unattended master.
    db.update('analysis_jobs',jobs[0],{'is_heuristic':1});groups,*_=dm._records(start,end,cfg,aliases)
    assert not dm._eligible_groups(groups,{'qa_only':True})[(node,day,0)]
    # Stale source analysis or missing result must not become a raw-source auto master.
    db.insert('analysis_jobs',{'video_id':ids[1],'status':'done','is_heuristic':0,'result_json':{'detector_available':True},'started_at':db.now_iso(),'finished_at':db.now_iso()})
    groups,*_=dm._records(start,end,cfg,aliases);assert not dm._eligible_groups(groups,{'qa_only':True})[(node,day,1)]
    assert source.is_file() and out.is_file()


def test_blank_statistics_and_campaign_scheduler(workspace,monkeypatch):
    s=dm.load_template('institutional_nataru_2025');assert 'institutional_nataru_2025' in dm.template_list()
    path=workspace/'overlay.png';inst.overlay(path,'Pel. Gilimanuk','2025-12-26',0,{'time':'2025-12-26T00:00:00+07:00'},1920,1080,None,None,s['accent'],s)
    with Image.open(path) as image:
        assert image.getpixel((960,540))[3]==0 and image.getpixel((125,230))[3]>0
    assert not s.get('official_statistics')
    assert dm.configure_scheduler(True,2,'institutional_nataru_2025',True,2,7,True)['qa_only']
    groups={('Pel. Gilimanuk','2025-12-26',i):{'a':{'id':i+1,'time':f'2025-12-26T{i:02d}:00:00+07:00','path':str(path),'exported':True,'qa_ready':i==0}} for i in (0,1)}
    dates=[];monkeypatch.setattr(dm,'_records',lambda a,b,*x:(dates.append((a.isoformat(),b.isoformat())) or groups,0,0));calls=[]
    monkeypatch.setattr(dm,'submit',lambda *a,**kw:calls.append((a,kw)))
    assert not dm.schedule_tick(datetime(2026,12,1));assert dates[-1]==('2025-12-19','2026-01-05')
    groups[('Pel. Gilimanuk','2025-12-26',1)]['a']['qa_ready']=True
    assert dm.schedule_tick(datetime(2026,12,1));assert calls[-1][0][2]['qa_only']


def test_plan_cache_copies_and_invalidates(workspace,monkeypatch):
    monkeypatch.setattr(ep,'_PLANS_FILE',workspace/'plans.json');monkeypatch.setattr(ep,'_PLAN_CACHE',None)
    ep._write(ep._PLANS_FILE,{'a':{'id':'a','status':'queued'}});p=ep.get_plan('a');p['status']='corrupt caller'
    assert ep.get_plan('a')['status']=='queued'
    ep._write(ep._PLANS_FILE,{'a':{'id':'a','status':'completed'}})
    assert ep.get_plan('a')['status']=='completed'
