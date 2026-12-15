"""Endpoint HTTP Drone Video Compiler (prefix /api/compiler)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..api.media import stream_file
from . import media as M
from . import relink as RL
from . import render as R
from . import store as S
from . import template_studio as TS
from . import assets as AS
from ..services import editorial_workspace as EW

router = APIRouter(prefix="/api/compiler", tags=["compiler"])


def _err(e: Exception):
    code = 404 if isinstance(e, S.NotFoundError) else 400
    raise HTTPException(code, str(e))


class PathsBody(BaseModel):
    paths: list[str] = Field(default_factory=list)


class NewProject(BaseModel):
    name: str = "Proyek tanpa judul"
    settings: dict | None = None


class RenameBody(BaseModel):
    name: str


class RenderBody(BaseModel):
    export: dict | None = None
    text_images: dict[str, str] = Field(default_factory=dict)


class IdsBody(BaseModel):
    ids: list[str] = Field(default_factory=list)


class SceneCaptureBody(BaseModel):
    name: str = Field(min_length=1,max_length=100)
    playhead: float = Field(ge=0,le=86400)
    project: dict

class LayoutApplyBody(BaseModel):
    layout_id: str
    start: float = Field(default=0, ge=0)
    duration: float = Field(default=6, gt=0, le=3600)
    values: dict = Field(default_factory=dict)
    dry_run: bool = False

class TemplateCaptureBody(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    source_project_id: str

class TemplateRolloutBody(BaseModel):
    project_ids: list[str] = Field(min_length=1, max_length=200)

class RevisionRequestBody(BaseModel):
    request: str = Field(min_length=1, max_length=5000)
    requested_by: str = Field(default="operator", max_length=120)

class RevisionUpdateBody(BaseModel):
    status: str
    resolution: str = ""

class MasterApprovalBody(BaseModel):
    approved_by: str = Field(default="operator", max_length=120)
    note: str = Field(default="", max_length=1000)

class MasterUnprotectBody(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)

class NestedSequenceBody(BaseModel):
    child_project_id: str
    start_seconds: float = Field(default=0, ge=0, le=86400)

class AdjustmentLayerBody(BaseModel):
    name: str = Field(default="Adjustment Layer", max_length=120)
    start_seconds: float = Field(ge=0, le=86400)
    duration: float = Field(gt=0, le=86400)
    brightness: float = Field(default=0, ge=-1, le=1)
    contrast: float = Field(default=1, ge=0, le=3)
    saturation: float = Field(default=1, ge=0, le=3)
    blur: float = Field(default=0, ge=0, le=50)


# ------------------------------------------------------------------ sistem
@router.get("/system")
def system():
    return R.system_info() | {"resolutions": list(R.RESOLUTIONS), "fps": list(R.FPS_OPTIONS),
                              "aspects": [*R.ASPECTS, "original"], "qualities": {
                                  k: {"preset": v[0], "crf_h264": v[1], "crf_h265": v[2]} for k, v in R.QUALITY.items()}}


# ------------------------------------------------------------------ media
@router.get("/media")
def media_list():
    return [M.public(m) for m in S.all_media().values()]


@router.post("/media/upload")
async def media_upload(request: Request, filename: str):
    """Unggah file dari browser ke backend LOKAL (127.0.0.1) — ditulis ke disk per potongan,
    tidak pernah dimuat utuh ke RAM dan tidak dikirim ke server luar."""
    kind = S.kind_of(filename)
    if kind is None or kind == "svg":
        raise HTTPException(400, f"Tipe file tidak didukung: {Path(filename).suffix or filename}")
    dst = M.upload_target(filename)
    size = 0
    try:
        with open(dst, "wb") as fh:
            async for chunk in request.stream():
                fh.write(chunk)
                size += len(chunk)
        if size == 0:
            raise S.CompilerError("File kosong.")
        m = await asyncio.to_thread(M.register_file, str(dst), Path(filename).name, True)
        return M.public(m)
    except S.CompilerError as e:
        dst.unlink(missing_ok=True)
        _err(e)


@router.post("/media/register")
def media_register(body: PathsBody):
    res = M.register_paths(body.paths)
    return {"added": [M.public(m) for m in res["added"]], "errors": res["errors"]}


@router.post("/media/status")
def media_status(body: IdsBody):
    lib = S.all_media()
    return {i: M.public(lib[i]) for i in body.ids if i in lib}


@router.get("/media/{mid}")
def media_get(mid: str):
    try:
        return M.public(S.get_media(mid))
    except S.CompilerError as e:
        _err(e)


@router.get("/media/{mid}/file")
def media_file(mid: str, request: Request, proxy: int = 1):
    try:
        m = S.get_media(mid)
    except S.CompilerError as e:
        _err(e)
    path = m["proxy_path"] if proxy and m.get("proxy") == "ready" and m.get("proxy_path") else m["path"]
    if m["kind"] == "image":
        return FileResponse(path, headers={"Cache-Control": "max-age=3600"})
    return stream_file(path, request)


@router.get("/media/{mid}/thumb")
def media_thumb(mid: str):
    m = S.all_media().get(mid)
    if not m or not m.get("thumb") or not Path(m["thumb"]).is_file():
        raise HTTPException(404, "Thumbnail belum tersedia")
    return FileResponse(m["thumb"], headers={"Cache-Control": "max-age=3600"})


@router.get("/media/{mid}/wave")
def media_wave(mid: str):
    m = S.all_media().get(mid)
    if not m or not m.get("wave") or not Path(m["wave"]).is_file():
        raise HTTPException(404, "Waveform belum tersedia")
    return FileResponse(m["wave"], headers={"Cache-Control": "max-age=3600"})


@router.delete("/media/{mid}")
def media_forget(mid: str, project_id: str | None = None):
    """Lepas media dari pustaka bila tidak dipakai proyek lain. File asli pengguna tidak dihapus."""
    if S.media_in_use(mid, except_project=project_id):
        return {"removed": False, "reason": "masih dipakai proyek lain"}
    S.forget_media(mid)
    return {"removed": True}


class CheckBody(BaseModel):
    media: list[dict] = Field(default_factory=list)


class RelinkBody(BaseModel):
    media_id: str
    path: str
    kind: str | None = None


class FindBody(BaseModel):
    folder: str
    items: list[dict] = Field(default_factory=list)
    recursive: bool = True


class PickBody(BaseModel):
    initial: str | None = None
    name: str = ""


class PathBody(BaseModel):
    path: str


class SaveAssetBody(BaseModel):
    media_id: str = Field(min_length=1, max_length=80)
    name: str = Field(default="", max_length=120)


@router.post("/media/check")
def media_check(body: CheckBody):
    """Cek media proyek yang hilang/berpindah folder."""
    return RL.check(body.media)


@router.post("/media/relink")
def media_relink(body: RelinkBody):
    try:
        return RL.relink(body.media_id, body.path, body.kind)
    except S.CompilerError as e:
        _err(e)


@router.post("/media/find")
def media_find(body: FindBody):
    try:
        return RL.find_in_folder(body.folder, body.items, body.recursive)
    except S.CompilerError as e:
        _err(e)


@router.post("/pick-file")
def pick_file(body: PickBody):
    try:
        return {"path": RL.pick_file(body.initial, body.name)}
    except S.CompilerError as e:
        _err(e)


@router.post("/pick-folder")
def pick_folder(body: PickBody):
    try:
        return {"path": RL.pick_folder(body.initial)}
    except S.CompilerError as e:
        _err(e)


@router.post("/open-location")
def open_location(body: PathBody):
    try:
        return {"opened": RL.open_location(body.path)}
    except S.CompilerError as e:
        _err(e)




# ------------------------------------------------------------------ pustaka aset grafis reusable
@router.get("/assets")
def assets_list():
    try:
        return {"assets": AS.list_assets(), "folder": str(S.dirs()["assets"])}
    except (OSError, ValueError) as e:
        _err(S.CompilerError(f"Pustaka aset tidak dapat dibaca: {e}"))


@router.get("/assets/{asset_id}/file")
def asset_file(asset_id: str):
    found=AS.get_asset(asset_id)
    if not found: raise HTTPException(404, "Aset tidak ditemukan.")
    item,path=found
    return FileResponse(path, headers={"Cache-Control":"max-age=3600"})


@router.post("/assets/{asset_id}/import")
def asset_import(asset_id: str):
    try: return M.public(AS.import_asset(asset_id))
    except S.CompilerError as e: _err(e)


@router.post("/assets/save")
def asset_save(body: SaveAssetBody):
    try: return AS.save_media_asset(body.media_id, body.name or None)
    except S.CompilerError as e: _err(e)


# ------------------------------------------------------------------ template komposisi editable
_LAYOUTS = {
    "institutional_editable": {
        "id": "institutional_editable", "name": "Institutional · Editable Overlay",
        "description": "Panel, aksen, kartu H, tanggal, jam, statistik opsional dan lokasi sebagai layer shape dan teks terpisah. Tidak memakai background pada layer teks.",
        "elements": [
            {"shape": {"kind":"rectangle","width":.285,"height":.34,"fill":"#e4edf1"}, "offset_x":-.345,"offset_y":-.31},
            {"shape": {"kind":"rectangle","width":.014,"height":.34,"fill":"#267ea4"}, "offset_x":-.479,"offset_y":-.31},
            {"text": "{{day_label}}", "size": 65, "color": "#182733", "vpos": "top", "align": "left", "bg": False, "offset_x": .025, "offset_y": .02, "shadow": False},
            {"text": "{{date}}", "size": 31, "color": "#182733", "vpos": "top", "align": "left", "bg": False, "offset_x": .025, "offset_y": .103, "shadow": False},
            {"text": "{{time}} {{timezone}}", "size": 28, "color": "#182733", "vpos": "top", "align": "left", "bg": False, "offset_x": .025, "offset_y": .151, "shadow": False},
            {"text": "{{passengers}} Penumpang", "requires": "passengers", "size": 26, "color": "#182733", "vpos": "top", "align": "left", "bg": False, "offset_x": .025, "offset_y": .202, "shadow": False},
            {"text": "{{vehicles}} Kendaraan", "requires": "vehicles", "size": 26, "color": "#182733", "vpos": "top", "align": "left", "bg": False, "offset_x": .025, "offset_y": .248, "shadow": False},
            {"text": "{{location}}", "size": 36, "color": "#ffffff", "vpos": "bottom", "align": "left", "bg": False, "offset_x": .025, "offset_y": -.025, "shadow": True},
        ]},
    "transport_lower_third": {
        "id": "transport_lower_third", "name": "Transport · Lower Third",
        "description": "Panel bawah dan badge kondisi lalu lintas berupa shape independen; teks tidak membawa background.",
        "elements": [
            {"shape": {"kind":"rectangle","width":.72,"height":.18,"fill":"#101827"}, "offset_x":-.13,"offset_y":.38},
            {"shape": {"kind":"rectangle","width":.42,"height":.085,"fill":"#8f1d2c"}, "offset_x":.265,"offset_y":-.405},
            {"text": "{{location}}", "offset": 0, "duration": 8, "size": 58, "color": "#ffffff", "bold": True, "vpos": "bottom", "align": "left", "bg": False, "offset_x": 0.045, "offset_y": -0.105, "outline": False, "shadow": True},
            {"text": "{{date}} · {{time}} {{timezone}}", "offset": 0, "duration": 8, "size": 30, "color": "#f2f5fa", "bold": False, "vpos": "bottom", "align": "left", "bg": False, "offset_x": 0.045, "offset_y": -0.035, "shadow": True},
            {"text": "LALU LINTAS · {{traffic}}", "offset": 0, "duration": 8, "size": 28, "color": "#ffffff", "bold": True, "vpos": "top", "align": "right", "bg": False, "offset_x": -0.045, "offset_y": 0.045, "shadow": True},
        ]},
    "transport_title_card": {
        "id": "transport_title_card", "name": "Transport · Title Card",
        "description": "Kartu pembuka dengan panel shape terpisah dan teks editable tanpa background teks.",
        "elements": [
            {"shape": {"kind":"rectangle","width":.82,"height":.30,"fill":"#101827"}, "offset_x":0,"offset_y":0},
            {"text": "PEMANTAUAN TRANSPORTASI", "offset": 0, "duration": 5, "size": 48, "color": "#ffffff", "bold": True, "vpos": "middle", "align": "center", "bg": False, "offset_y": -0.06, "shadow": True},
            {"text": "{{location}}", "offset": 0, "duration": 5, "size": 62, "color": "#ffffff", "bold": True, "vpos": "middle", "align": "center", "bg": False, "offset_y": 0.035, "shadow": True},
            {"text": "{{date}} · {{time}} {{timezone}}", "offset": 0, "duration": 5, "size": 28, "color": "#f2f5fa", "bold": False, "vpos": "middle", "align": "center", "bg": False, "offset_y": 0.105, "shadow": True},
        ]},
    "source_credit": {
        "id": "source_credit", "name": "Attribution · Source Credit",
        "description": "Panel kecil sebagai shape independen dan teks atribusi editable tanpa background teks.",
        "elements": [
            {"shape": {"kind":"rectangle","width":.44,"height":.075,"fill":"#101827"}, "offset_x":.26,"offset_y":.425},
            {"text": "SUMBER: {{source}}", "offset": 0, "duration": 10, "size": 22, "color": "#ffffff", "bold": False, "vpos": "bottom", "align": "right", "bg": False, "offset_x": -0.035, "offset_y": -0.025, "shadow": True},
        ]},
}


@router.get("/layouts")
def layout_templates():
    layouts=[{k:v for k,v in row.items() if k!='elements'} | {'element_count':len(row['elements'])} for row in _LAYOUTS.values()]
    layouts += [{k:v for k,v in row.items() if k!='clips'} | {'element_count':len(row['clips'])} for row in TS.list_templates()]
    return {'layouts':layouts,'engine':'canonical_clip_scene_graph_v2'}

@router.get('/layouts/custom/{ident}')
def export_scene(ident:str):
    scene=TS.get(ident)
    if not scene:raise HTTPException(404,'Scene tidak ditemukan.')
    return scene

@router.post('/layouts/import')
def import_scene(body:dict):
    try:return TS.import_scene(body)
    except S.CompilerError as e:_err(e)

@router.post('/layouts/custom')
def capture_layout(body:SceneCaptureBody):
    try:return TS.capture(body.project,body.name,body.playhead)
    except S.CompilerError as e:_err(e)


@router.post("/projects/{pid}/apply-layout")
def project_apply_layout(pid: str, body: LayoutApplyBody):
    try:
        project = S.get_project(pid)
        layout = _LAYOUTS.get(body.layout_id)
        custom=TS.get(body.layout_id) if not layout else None
        if not layout and not custom:
            raise S.CompilerError("Template komposisi tidak dikenal.")
        values = {str(k): str(v)[:300] for k, v in body.values.items()}
        existing_media_ids={m.get("id") for m in project.get("media",[])}
        defaults = {"location": "Nama Simpul", "date": "Tanggal", "time": "Jam", "timezone": "WIB",
                    "traffic": "Tidak Teridentifikasi", "source": "Sumber video", "day_label": "Pantauan udara", "passengers": "", "vehicles": ""}
        defaults.update(values)
        created = TS.instantiate(custom,body.start,body.duration,defaults,project=project) if custom else []
        for element in (layout["elements"] if layout else []):
            if element.get("requires") and not defaults.get(element["requires"]):
                continue
            start=round(body.start + float(element.get("offset") or 0), 3)
            duration=round(min(body.duration, float(element.get("duration") or body.duration)), 3)
            if element.get("shape"):
                clip={"id":S.new_id("c"),"track":"T1","start":start,"duration":duration,"in":0,
                      "shape":dict(element["shape"]),"text":"","offset_x":float(element.get("offset_x") or 0),
                      "offset_y":float(element.get("offset_y") or 0),"opacity":1,"video_fade_in":0.25,"video_fade_out":0.25}
                created.append(clip)
                continue
            text = str(element.get("text") or "")
            for key, value in defaults.items():
                text = text.replace("{{" + key + "}}", value)
            clip = {"id": S.new_id("c"), "track": "T1", "start": start,
                    "duration": duration, "in": 0,
                    "text": text, "font": "Segoe UI", "size": int(element.get("size") or 32),
                    "color": str(element.get("color") or "#ffffff"), "bold": bool(element.get("bold", True)),
                    "italic": bool(element.get("italic", False)), "vpos": str(element.get("vpos") or "bottom"),
                    "align": str(element.get("align") or "center"), "bg": bool(element.get("bg", False)),
                    "bg_color": str(element.get("bg_color") or "#101827"), "bg_opacity": float(element.get("bg_opacity", 0.65)),
                    "outline": bool(element.get("outline", False)), "outline_color": str(element.get("outline_color") or "#000000"),
                    "shadow": bool(element.get("shadow", True)), "offset_x": float(element.get("offset_x") or 0),
                    "offset_y": float(element.get("offset_y") or 0), "opacity": 1, "video_fade_in": 0.25, "video_fade_out": 0.25}
            created.append(clip)
        if any(c.get("track")=="T1" for c in created) and any(t.get("id")=="T1" and t.get("locked") for t in project.get("tracks", [])):
            raise S.CompilerError("Track T1 terkunci.")
        if any(c.get("track")=="I1" and c.get("media_id") for c in created) and any(t.get("id")=="I1" and t.get("locked") for t in project.get("tracks", [])):
            raise S.CompilerError("Track I1 terkunci; buka kunci untuk menerapkan aset gambar template.")
        created_media=[m for m in project.get("media",[]) if m.get("id") not in existing_media_ids]
        project["clips"] = [*project.get("clips", []), *created]
        saved = project if body.dry_run else S.save_project(project)
        return {"project": saved, "created_clips": created, "created_media": created_media, "layout": body.layout_id,
                "message": f"{len(created)} layer template ditambahkan, termasuk {len(created_media)} aset pustaka. Teks, shape, dan aset gambar dapat diedit terpisah."}
    except S.CompilerError as e:
        _err(e)


# ------------------------------------------------------------------ proyek
@router.get("/projects")
def projects():
    rows=S.list_projects()
    jobs=R.list_jobs()
    for p in rows:
        related=[j for j in jobs if j['project_id']==p['id']]
        current=next((j for j in related if j['status'] in ('queued','running')),related[0] if related else None)
        p['render_status']=current['status'] if current else None
        p['render_percent']=round(100*float(current.get('progress',0)),1) if current else None
        p['successful_exports']=sum(j['status']=='done' and Path(j['output_path']).is_file() for j in related)
    return rows


@router.post("/projects")
def project_new(body: NewProject):
    return S.create_project(body.name, body.settings)


@router.post("/projects/import")
def project_import(body: dict):
    try:
        return S.import_project(body)
    except S.CompilerError as e:
        _err(e)


@router.get("/projects/{pid}")
def project_get(pid: str):
    try:
        return S.get_project(pid)
    except S.CompilerError as e:
        _err(e)


@router.put("/projects/{pid}")
def project_save(pid: str, body: dict):
    try:
        EW.assert_editable(pid)
        S.get_project(pid)
        body["id"] = pid
        return S.save_project(body)
    except ValueError as e:
        raise HTTPException(423, str(e)) from e
    except S.CompilerError as e:
        _err(e)


@router.post("/projects/{pid}/rename")
def project_rename(pid: str, body: RenameBody):
    try:
        return S.rename_project(pid, body.name)
    except S.CompilerError as e:
        _err(e)


@router.post("/projects/{pid}/duplicate")
def project_duplicate(pid: str, body: RenameBody | None = None):
    try:
        return S.duplicate_project(pid, body.name if body else None)
    except S.CompilerError as e:
        _err(e)


@router.delete("/projects/{pid}")
def project_delete(pid: str):
    try:
        EW.assert_editable(pid)
        S.delete_project(pid)
        return {"deleted": pid}
    except ValueError as e:
        raise HTTPException(423, str(e)) from e
    except S.CompilerError as e:
        _err(e)


def _queue_editorial_export(project: dict):
    """Queue a durable Compiler render after an explicit editorial mutation."""
    try:
        return R.start_render(project["id"], project.get("export") or {}, None)
    except Exception as exc:
        return {"status":"not_queued","reason":str(exc)[:500]}

# ------------------------------------------------------------------ editorial governance (SQLite only)
@router.get("/workspace/templates")
def workspace_templates():
    return {"templates":EW.list_templates()}

@router.get("/workspace/{pid}")
def workspace_get(pid: str):
    try:
        project=S.get_project(pid)
        return {"project_id":pid,"master":EW.master_status(project),
                "templates":EW.list_templates(),"alternates":EW.list_alternates(pid),
                "nested_sequences":EW.list_nested(pid),"adjustment_layers":EW.list_adjustments(pid),
                "revision_requests":EW.list_revision_requests(pid)}
    except S.CompilerError as e:_err(e)

@router.post("/workspace/templates")
def workspace_template_capture(body: TemplateCaptureBody):
    try:
        project=S.get_project(body.source_project_id)
        # A reusable editorial template contains visual overlays and design settings,
        # not source video/audio clips. This prevents a template update replacing footage.
        tracks=[t for t in project.get("tracks",[]) if t.get("kind") not in ("video","audio")]
        track_ids={t.get("id") for t in tracks}
        clips=[c for c in project.get("clips",[]) if c.get("track") in track_ids]
        payload={"schema":"dvp.editorial-template.v1","tracks":tracks,"clips":clips,
                 "settings":{k:project.get("settings",{}).get(k) for k in ("background","aspect","fps","institutional","template_code") if k in project.get("settings",{})},
                 "export":project.get("export",{})}
        return EW.create_template(body.name,payload)
    except S.CompilerError as e:_err(e)
    except ValueError as e:raise HTTPException(422,str(e))

@router.post("/workspace/templates/{template_id}/rollout")
def workspace_template_rollout(template_id:str,body:TemplateRolloutBody):
    try:
        template=EW.get_template(template_id);payload=template["payload"]
        if payload.get("schema")!="dvp.editorial-template.v1":raise ValueError("Schema template tidak didukung.")
        queued=EW.queue_template_rollout(template_id,body.project_ids);results=[]
        for item in queued["rollouts"]:
            pid=item["project_id"]
            try:
                EW.assert_editable(pid)
                project=S.get_project(pid)
                keep_tracks=[t for t in project.get("tracks",[]) if t.get("kind") in ("video","audio")]
                keep_ids={t.get("id") for t in keep_tracks}
                keep_clips=[c for c in project.get("clips",[]) if c.get("track") in keep_ids]
                overlay_tracks=payload.get("tracks") or []
                overlay_ids={t.get("id") for t in overlay_tracks}
                overlay_clips=[]
                media_ids=set(S.all_media())
                for clip in payload.get("clips") or []:
                    if clip.get("media_id") and clip["media_id"] not in media_ids:
                        continue
                    overlay_clips.append(dict(clip,id=S.new_id("c")))
                project["tracks"]=keep_tracks+overlay_tracks
                project["clips"]=keep_clips+overlay_clips
                project["media"]=list({m["id"]:m for m in (project.get("media",[])+[S.all_media()[mid] for mid in media_ids if mid in S.all_media() and any(c.get("media_id")==mid for c in overlay_clips)])}.values())
                project.setdefault("settings",{}).update(payload.get("settings") or {})
                project["settings"]["template_binding"]={"name":template["name"],"version":template["version"],"sha256":template["sha256"]}
                if payload.get("export"):project["export"]={**(project.get("export") or {}),**payload["export"]}
                saved=S.save_project(project)
                render_job=_queue_editorial_export(saved)
                outcome={"project_id":pid,"saved":True,"clips":len(overlay_clips),"template_version":template["version"],"render_job":render_job}
                results.append(EW.finish_rollout(item["id"],"applied",outcome))
            except Exception as exc:
                results.append(EW.finish_rollout(item["id"],"failed",{"project_id":pid,"error":str(exc)}))
        return {"template":template["name"],"version":template["version"],"results":results}
    except S.CompilerError as e:_err(e)
    except ValueError as e:raise HTTPException(422,str(e))

@router.post("/workspace/{pid}/alternates")
def workspace_alternate(pid:str,body:RenameBody):
    try:
        source=S.get_project(pid)
        alternate=S.duplicate_project(pid,body.name or (source["name"]+" · Alternate"))
        record=EW.create_alternate(source,alternate,alternate["name"])
        return {"project":alternate,"alternate":record}
    except S.CompilerError as e:_err(e)
    except ValueError as e:raise HTTPException(423,str(e))

@router.post("/workspace/{pid}/revision-requests")
def workspace_revision_add(pid:str,body:RevisionRequestBody):
    try:S.get_project(pid);return EW.add_revision_request(pid,body.request,body.requested_by)
    except S.CompilerError as e:_err(e)
    except ValueError as e:raise HTTPException(422,str(e))

@router.patch("/workspace/revision-requests/{request_id}")
def workspace_revision_update(request_id:str,body:RevisionUpdateBody):
    try:return EW.update_revision_request(request_id,body.status,body.resolution)
    except ValueError as e:raise HTTPException(422,str(e))

@router.post("/workspace/{pid}/protect")
def workspace_protect(pid:str,body:MasterApprovalBody):
    try:return EW.approve_master(S.get_project(pid),body.approved_by,body.note)
    except S.CompilerError as e:_err(e)

@router.post("/workspace/{pid}/unprotect")
def workspace_unprotect(pid:str,body:MasterUnprotectBody):
    try:S.get_project(pid);return EW.unprotect_master(pid,body.reason)
    except S.CompilerError as e:_err(e)
    except ValueError as e:raise HTTPException(422,str(e))

@router.post("/projects/{pid}/nest")
def project_nest(pid:str,body:NestedSequenceBody):
    try:
        EW.assert_editable(pid)
        parent=S.get_project(pid);child=S.get_project(body.child_project_id)
        if pid==body.child_project_id:raise ValueError("Proyek tidak dapat dimasukkan ke dirinya sendiri.")
        # Flatten the child sequence into editable parent tracks/clips. This is a
        # renderable nested-sequence expansion with independent clip IDs and timing.
        used={t.get("id") for t in parent.get("tracks",[])}
        track_map={}
        for index,track in enumerate(child.get("tracks",[]),1):
            base=f"N{index}_{track.get('id','T')}"
            tid=base[:64];suffix=1
            while tid in used:tid=(base[:58]+f"_{suffix}")[:64];suffix+=1
            used.add(tid);track_map[track.get("id")]=tid
            parent.setdefault("tracks",[]).append({**track,"id":tid,"name":f"Nested · {track.get('name',track.get('id'))}"})
        inserted=[]
        for clip in child.get("clips",[]):
            if clip.get("media_id") and clip["media_id"] not in S.all_media():continue
            cloned={**clip,"id":S.new_id("c"),"track":track_map.get(clip.get("track"),clip.get("track")),
                    "start":float(clip.get("start") or 0)+body.start_seconds}
            parent.setdefault("clips",[]).append(cloned);inserted.append(cloned["id"])
        media_by_id={m["id"]:m for m in parent.get("media",[])}
        for mid in {c.get("media_id") for c in parent["clips"] if c.get("media_id")}:
            if mid not in media_by_id:
                media=S.all_media().get(mid)
                if media:media_by_id[mid]=media
        parent["media"]=list(media_by_id.values())
        end=max([float(c.get("start") or 0)+float(c.get("duration") or 0) for c in parent["clips"]]+[0])
        parent.setdefault("settings",{})["length"]=max(float(parent["settings"].get("length") or 0),end)
        saved=S.save_project(parent)
        record=EW.add_nested_record(pid,body.child_project_id,body.start_seconds,inserted,EW.project_digest(child))
        render_job=_queue_editorial_export(saved)
        return {"project":saved,"nested_sequence":record,"inserted_clips":len(inserted),"render_job":render_job}
    except S.CompilerError as e:_err(e)
    except ValueError as e:raise HTTPException(422,str(e))

@router.delete("/projects/{pid}/nest/{nested_id}")
def project_unnest(pid:str,nested_id:str):
    try:
        EW.assert_editable(pid);parent=S.get_project(pid)
        record=next((x for x in EW.list_nested(pid) if x["id"]==nested_id),None)
        if not record:raise ValueError("Nested sequence tidak ditemukan pada proyek ini.")
        remove=set(record["inserted_clip_ids"])
        parent["clips"]=[c for c in parent.get("clips",[]) if c.get("id") not in remove]
        saved=S.save_project(parent)
        EW.remove_nested_record(nested_id)
        render_job=_queue_editorial_export(saved)
        return {"removed_clips":len(remove),"nested_id":nested_id,"render_job":render_job}
    except S.CompilerError as e:_err(e)
    except ValueError as e:raise HTTPException(422,str(e))

@router.post("/projects/{pid}/adjustment-layers")
def project_adjustment(pid:str,body:AdjustmentLayerBody):
    try:
        EW.assert_editable(pid);project=S.get_project(pid)
        track=next((t for t in project.get("tracks",[]) if t.get("kind")=="video" and not t.get("locked")),None)
        if not track:raise ValueError("Track video tidak tersedia atau terkunci.")
        adjustment_id=S.new_id("adj")
        clip_id=S.new_id("c")
        adjustment={"brightness":body.brightness,"contrast":body.contrast,"saturation":body.saturation,"blur":body.blur,
                    "_adjustment_id":adjustment_id,"_clip_id":clip_id}
        clip={"id":clip_id,"track":track["id"],"start":body.start_seconds,"duration":body.duration,
              "in":0,"adjustment":adjustment,"opacity":1,"x":.5,"y":.5,"scale":1}
        project.setdefault("clips",[]).append(clip)
        saved=S.save_project(project)
        record=EW.add_adjustment(pid,body.name,body.start_seconds,body.duration,adjustment,adjustment_id)
        render_job=_queue_editorial_export(saved)
        return {"project":saved,"adjustment_layer":record,"render_job":render_job}
    except S.CompilerError as e:_err(e)
    except ValueError as e:raise HTTPException(422,str(e))

@router.delete("/projects/{pid}/adjustment-layers/{adjustment_id}")
def project_adjustment_delete(pid:str,adjustment_id:str):
    try:
        EW.assert_editable(pid);project=S.get_project(pid)
        record=next((x for x in EW.list_adjustments(pid) if x["id"]==adjustment_id),None)
        if not record:raise ValueError("Adjustment layer tidak ditemukan.")
        clip_id=(record.get("payload") or {}).get("_clip_id")
        project["clips"]=[c for c in project.get("clips",[]) if c.get("id")!=clip_id]
        saved=S.save_project(project);EW.remove_adjustment(adjustment_id)
        render_job=_queue_editorial_export(saved)
        return {"removed":adjustment_id,"render_job":render_job}
    except S.CompilerError as e:_err(e)
    except ValueError as e:raise HTTPException(422,str(e))

@router.get("/cluster/digest")
def compiler_cluster_digest():
    result={"sqlite":"local","heartbeat_interval_seconds":30,"heartbeat_stale_seconds":120,"members":[],"jobs":[],"transfers":[]}
    try:
        from ..services import cluster_continuity,job_registry,project_transfer
        result["continuity"]=cluster_continuity.status()
        result["jobs"]=job_registry.status()
        result["transfers"]=project_transfer.listing()
    except Exception as exc:
        result["diagnostic_error"]=str(exc)
    return result

# ------------------------------------------------------------------ render
@router.post("/projects/{pid}/estimate")
def project_estimate(pid: str, body: RenderBody | None = None):
    try:
        p = S.get_project(pid)
        return R.estimate(p, {**p["export"], **((body.export if body else None) or {})})
    except S.CompilerError as e:
        _err(e)


@router.post("/projects/{pid}/render")
def project_render(pid: str, body: RenderBody):
    try:
        return R.start_render(pid, body.export, body.text_images)
    except S.CompilerError as e:
        _err(e)


@router.get("/projects/{pid}/renders")
def project_renders(pid: str):
    return R.list_jobs(pid)


@router.get("/renders/{jid}")
def render_get(jid: str):
    try:
        return R.get_job(jid)
    except S.CompilerError as e:
        _err(e)


@router.post("/renders/{jid}/cancel")
def render_cancel(jid: str):
    try:
        return R.cancel(jid)
    except S.CompilerError as e:
        _err(e)


@router.get("/renders/{jid}/download")
def render_download(jid: str):
    try:
        path = R.output_file(jid)
    except S.CompilerError as e:
        _err(e)
    return FileResponse(path, media_type="video/mp4", filename=Path(path).name)


@router.get("/renders/{jid}/stream")
def render_stream(jid: str, request: Request):
    try:
        path = R.output_file(jid)
    except S.CompilerError as e:
        _err(e)
    return stream_file(path, request)


