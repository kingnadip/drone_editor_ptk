"""Reusable, text-free graphic assets for the local Video Compiler library."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path
from PIL import Image, ImageDraw
from . import store, media


def _dirs():
    root = store.dirs()["assets"]
    shapes = root / "shapes"
    imported = root / "imported"
    shapes.mkdir(parents=True, exist_ok=True)
    imported.mkdir(parents=True, exist_ok=True)
    return root, shapes, imported


def _draw_builtin_shapes():
    """Create clean transparent PNG assets. No baked-in labels or text."""
    _, root, _ = _dirs()
    source_root=Path(__file__).resolve().parent/"assets_builtin"
    specs = [
        ("panel_dark", "Panel gelap", "Panel rounded transparan untuk label / statistik", (640, 220), "panel_dark"),
        ("panel_light", "Panel terang", "Panel terang dengan aksen biru", (640, 220), "panel_light"),
        ("bar_cyan", "Bar cyan", "Aksen horizontal tipis", (640, 64), "bar_cyan"),
        ("divider_white", "Divider putih", "Garis pemisah horizontal", (640, 20), "divider_white"),
        ("divider_cyan", "Divider cyan", "Garis pemisah cyan", (640, 20), "divider_cyan"),
        ("ring_white", "Ring putih", "Lingkaran outline tanpa teks", (256, 256), "ring_white"),
        ("corner_frame", "Corner frame", "Empat sudut frame transparan", (640, 360), "corner_frame"),
        ("chevron_blue", "Chevron biru", "Pita geometris biru tanpa tulisan", (640, 180), "chevron_blue"),
        ("badge_blue", "Badge biru", "Badge kapsul untuk elemen angka / status", (360, 140), "badge_blue"),
        ("dot_grid", "Dot grid", "Grid titik dekoratif transparan", (360, 220), "dot_grid"),
        ("pelabuhan_gilimanuk_info_panel", "Panel Informasi Gilimanuk", "Panel broadcast transparan untuk label periode, tanggal, jam, penumpang, dan kendaraan", (805, 1001), "packaged"),
    ]
    for ident, name, description, size, kind in specs:
        path = root / f"{ident}.png"
        if path.is_file() and path.stat().st_size > 0:
            continue
        packaged=source_root/path.name
        if packaged.is_file() and packaged.stat().st_size>0:
            shutil.copy2(packaged,path)
            continue
        im = Image.new("RGBA", size, (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        w, h = size
        if kind == "panel_dark":
            d.rounded_rectangle((5, 5, w-6, h-6), radius=24, fill=(9, 20, 35, 224), outline=(230, 242, 248, 190), width=3)
            d.rounded_rectangle((5, 5, 20, h-6), radius=7, fill=(108, 171, 195, 255))
        elif kind == "panel_light":
            d.rounded_rectangle((5, 5, w-6, h-6), radius=24, fill=(226, 237, 243, 232), outline=(82, 148, 174, 255), width=4)
            d.rounded_rectangle((5, 5, 20, h-6), radius=7, fill=(38, 126, 164, 255))
        elif kind == "bar_cyan":
            d.rounded_rectangle((3, 16, w-4, h-17), radius=18, fill=(77, 190, 220, 235))
        elif kind == "divider_white":
            d.rounded_rectangle((0, 6, w, 14), radius=4, fill=(255, 255, 255, 235))
        elif kind == "divider_cyan":
            d.rounded_rectangle((0, 6, w, 14), radius=4, fill=(76, 190, 220, 255))
        elif kind == "ring_white":
            d.ellipse((12, 12, w-12, h-12), outline=(255, 255, 255, 245), width=9)
            d.ellipse((38, 38, w-38, h-38), outline=(255, 255, 255, 105), width=2)
        elif kind == "corner_frame":
            c=(245, 250, 255, 235); t=9; arm=70
            for x in (8, w-8-t):
                for y in (8, h-8-t):
                    d.rectangle((x, y, x+arm, y+t), fill=c)
                    d.rectangle((x, y, x+t, y+arm), fill=c)
        elif kind == "chevron_blue":
            d.polygon([(0, 0), (w*.82, 0), (w, h), (w*.18, h)], fill=(23, 100, 153, 235))
            d.polygon([(w*.76, 0), (w*.82, 0), (w, h), (w*.94, h)], fill=(109, 190, 213, 235))
        elif kind == "badge_blue":
            d.rounded_rectangle((4, 4, w-5, h-5), radius=64, fill=(15, 80, 120, 235), outline=(202, 239, 249, 245), width=4)
        elif kind == "dot_grid":
            for y in range(12, h, 28):
                for x in range(12, w, 28):
                    d.ellipse((x-3, y-3, x+3, y+3), fill=(220, 240, 248, 160))
        im.save(path, "PNG", optimize=True)
    manifest = root / "manifest.json"
    packaged_manifest=source_root/"manifest.json"
    if packaged_manifest.is_file():
        shutil.copy2(packaged_manifest,manifest)
        return
    rows=[]
    for ident, name, description, size, kind in specs:
        rows.append({"id": f"shape_{ident}", "name": name, "description": description,
                     "category": "shape", "filename": f"{ident}.png"})
    manifest.write_text(json.dumps({"version":1,"assets":rows},ensure_ascii=False,indent=2),encoding="utf-8")


def list_assets():
    _draw_builtin_shapes()
    _, shapes, imported = _dirs()
    rows=[]
    try:
        manifest=json.loads((shapes/"manifest.json").read_text(encoding="utf-8"))
    except (OSError,ValueError): manifest={"assets":[]}
    for item in manifest.get("assets",[]):
        path=shapes/Path(item.get("filename","")).name
        if path.is_file(): rows.append({**item,"kind":"image","source":"builtin","bytes":path.stat().st_size})
    for meta_path in sorted(imported.glob("*.json")):
        try: item=json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError,ValueError): continue
        path=imported/Path(item.get("filename","")).name
        if path.is_file(): rows.append({**item,"kind":"image","source":"imported","bytes":path.stat().st_size})
    return rows


def get_asset(asset_id: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}",str(asset_id or "")):
        return None
    for item in list_assets():
        if item.get("id")==asset_id:
            _,shapes,imported=_dirs()
            folder=shapes if item.get("source")=="builtin" else imported
            path=folder/Path(item.get("filename","")).name
            if path.is_file(): return item,path
    return None


def import_asset(asset_id: str):
    found=get_asset(asset_id)
    if not found: raise store.NotFoundError("Aset tidak ditemukan di folder aset editor.")
    item,path=found
    registered=media.register_file(str(path),display_name=path.name)
    store.update_media(registered["id"],name=item.get("name") or path.name,asset_id=asset_id,asset_source=item.get("source"))
    return store.all_media()[registered["id"]]


def save_media_asset(media_id: str, name: str | None = None):
    m=store.get_media(media_id)
    if m.get("kind")!="image": raise store.CompilerError("Hanya aset gambar yang dapat disimpan ke folder Aset.")
    src=Path(m.get("path") or "")
    if not src.is_file(): raise store.CompilerError("File gambar sumber tidak ditemukan.")
    _,_,imported=_dirs()
    hasher=hashlib.sha256()
    with src.open("rb") as handle:
        for chunk in iter(lambda:handle.read(1024*1024),b""):hasher.update(chunk)
    digest=hasher.hexdigest()[:20]
    safe=re.sub(r"[^A-Za-z0-9._-]+","_",str(name or m.get("name") or src.stem)).strip("._-")[:80] or "asset"
    filename=f"{safe}_{digest}{src.suffix.lower() if src.suffix.lower() in store.IMAGE_EXT else '.png'}"
    target=imported/filename
    if not target.exists():
        temp=target.with_suffix(target.suffix+".partial")
        shutil.copy2(src,temp);temp.replace(target)
    asset_id=f"import_{digest}"
    meta={"id":asset_id,"name":str(name or m.get("name") or src.stem)[:120],"description":"Aset gambar impor pengguna",
          "category":"imported","filename":filename,"source":"imported","kind":"image"}
    (imported/(asset_id+".json")).write_text(json.dumps(meta,ensure_ascii=False,indent=2),encoding="utf-8")
    store.update_media(media_id,asset_id=asset_id,asset_source="imported")
    return {**meta,"bytes":target.stat().st_size}
