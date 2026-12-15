"""Konfigurasi terpusat tujuh template pemantauan (pelabuhan, terminal, stasiun, gerbang tol,
jalan tol, jalan arteri, tempat istirahat/rest area).

Struktur setiap template:
  code            : kode unik (dipakai di database dan API)
  name            : nama tampilan
  location_type   : jenis lokasi (masuk ke metadata video final)
  points          : daftar titik. ``importance`` = bobot alokasi durasi,
                    ``zone_weight`` = bobot panjang zona temporal saat estimasi
                    tanpa GPS (Home Point lebih pendek).
  route_outbound  : urutan perjalanan pergi
  route_return    : urutan perjalanan kembali
  turnarounds     : titik tempat drone melakukan putar balik (berurutan)

Untuk menambah template baru cukup tambahkan entri ke ``TEMPLATES``; database
akan disinkronkan otomatis saat aplikasi dijalankan.
"""
from __future__ import annotations

import copy
import re

HOME = {"code": "H", "number": 0, "name": "Home Point",
        "description": "Titik awal penerbangan (Home Point).",
        "importance": 0.3, "zone_weight": 0.5}


def _pts(*items):
    pts = [dict(HOME)]
    for i, (name, desc, importance) in enumerate(items, start=1):
        pts.append({"code": str(i), "number": i, "name": name, "description": desc,
                    "importance": importance, "zone_weight": 1.0})
    return pts


TEMPLATES = [
    {
        "code": "pelabuhan",
        "name": "Pelabuhan",
        "location_type": "Pelabuhan",
        "description": ("Pemantauan pelabuhan penyeberangan: jalan akses & antrean menuju pelabuhan, gerbang/loket "
                        "tiket, area parkir/kantong penyangga kendaraan, dermaga dan area muat kapal."),
        "points": _pts(
            ("Jalan akses / antrean menuju pelabuhan", "Memantau antrean kendaraan di jalan akses pelabuhan.", 1.2),
            ("Gerbang masuk / loket tiket", "Memantau antrean pada gerbang dan loket tiket.", 1.3),
            ("Area parkir / kantong penyangga", "Memantau kepadatan kendaraan yang menunggu kapal.", 1.6),
            ("Dermaga / area muat kapal", "Memantau proses muat kendaraan dan penumpang ke kapal.", 1.4),
        ),
        "route_outbound": ["H", "1", "2", "3", "4"],
        "route_return": ["4", "3", "2", "1", "H"],
        "turnarounds": ["4"],
    },
    {
        "code": "terminal",
        "name": "Terminal",
        "location_type": "Terminal",
        "description": "Pemantauan terminal bus: jalan akses, area penyangga/halaman, jalan keluar.",
        "points": _pts(
            ("Jalan akses terminal", "Memantau kendaraan yang bergerak menuju terminal.", 1.0),
            ("Area penyangga / halaman terminal", "Memantau bus, kendaraan, dan kepadatan penumpang.", 1.6),
            ("Jalan keluar terminal", "Memantau arus kendaraan yang meninggalkan terminal.", 1.2),
        ),
        "route_outbound": ["H", "1", "2", "3"],
        "route_return": ["3", "2", "1", "H"],
        "turnarounds": ["3"],
    },
    {
        "code": "stasiun",
        "name": "Stasiun",
        "location_type": "Stasiun",
        "description": "Pemantauan stasiun: jalan akses, area drop-off/halaman, jalan keluar.",
        "points": _pts(
            ("Jalan akses stasiun", "Memantau kendaraan menuju stasiun.", 1.0),
            ("Area drop-off dan halaman stasiun", "Memantau aktivitas penumpang dan kendaraan.", 1.6),
            ("Jalan keluar stasiun", "Memantau arus kendaraan keluar stasiun.", 1.2),
        ),
        "route_outbound": ["H", "1", "2", "3"],
        "route_return": ["3", "2", "1", "H"],
        "turnarounds": ["3"],
    },
    {
        "code": "gerbang_tol",
        "name": "Gerbang Tol",
        "location_type": "Gerbang Tol",
        "description": ("Pemantauan gerbang tol: persimpangan, gerbang, simpang susun, "
                        "jalan simpang kiri dan kanan (±500 m). Putar balik di titik 4 dan titik 5."),
        "points": _pts(
            ("Persimpangan menuju gerbang tol", "Memantau arus menuju gerbang tol.", 1.0),
            ("Area gerbang tol", "Memantau antrean pada gardu tol.", 1.6),
            ("Simpang susun / interchange", "Memantau pergerakan pada interchange.", 1.2),
            ("Jalan simpang kiri (±500 m)", "Cakupan sekitar 500 meter jalan simpang sebelah kiri. Titik putar balik.", 1.0),
            ("Jalan simpang kanan (±500 m)", "Cakupan sekitar 500 meter jalan simpang sebelah kanan. Titik putar balik.", 1.0),
        ),
        "route_outbound": ["H", "1", "2", "3", "4", "5"],
        "route_return": ["5", "4", "3", "2", "1", "H"],
        # Dua instruksi putar balik wajib dipertahankan: titik 4 dan titik 5.
        "turnarounds": ["4", "5"],
    },
    {
        "code": "jalan_tol",
        "name": "Jalan Tol",
        "location_type": "Jalan Tol",
        "description": "Pemantauan antrean di jalan tol: ekor dan kepala kemacetan/bottleneck.",
        "points": _pts(
            ("Ekor antrean / kemacetan", "Titik awal antrean atau ekor kemacetan.", 1.2),
            ("Kepala antrean / bottleneck", "Titik akhir antrean, termasuk lokasi bottleneck.", 1.5),
        ),
        "route_outbound": ["H", "1", "2"],
        "route_return": ["2", "1", "H"],
        "turnarounds": ["2"],
    },
    {
        "code": "jalan_arteri",
        "name": "Jalan Arteri",
        "location_type": "Jalan Arteri",
        "description": "Pemantauan jalan arteri: ekor kemacetan dan kepala kemacetan/persimpangan/pasar.",
        "points": _pts(
            ("Ekor kemacetan", "Titik ekor kemacetan.", 1.2),
            ("Kepala kemacetan / persimpangan / pasar", "Titik kepala kemacetan, persimpangan, atau kawasan pasar.", 1.5),
        ),
        "route_outbound": ["H", "1", "2"],
        "route_return": ["2", "1", "H"],
        "turnarounds": ["2"],
    },
    {
        "code": "rest_area",
        "name": "Tempat Istirahat Jalan Tol",
        "location_type": "Rest Area",
        "description": "Pemantauan tempat istirahat: antrean masuk, okupansi area, arus keluar.",
        "points": _pts(
            ("±500 m sebelum pintu masuk", "Memantau antrean kendaraan menuju tempat istirahat.", 1.1),
            ("Area tempat istirahat", "Memantau okupansi parkir dan fasilitas.", 1.6),
            ("±500 m dari akses keluar", "Memantau arus kendaraan kembali ke jalan tol.", 1.1),
        ),
        "route_outbound": ["H", "1", "2", "3"],
        "route_return": ["3", "2", "1", "H"],
        "turnarounds": ["3"],
    },
]


# Petunjuk semantik area untuk memeriksa apakah frame benar-benar memperlihatkan
# objek/kegiatan yang diminta. Ini bukan koordinat GPS atau geofence.
_SCENE_TARGETS = {
    "pelabuhan": {
        "1": (["jalan akses pelabuhan", "antrean kendaraan", "mobil", "truk", "jalur masuk pelabuhan"], ["kapal saja", "laut terbuka", "gunung", "cakrawala laut"]),
        "2": (["gerbang masuk", "loket tiket", "pos pemeriksaan", "portal kendaraan", "antrean gerbang"], ["kapal saja", "laut terbuka", "gunung"]),
        "3": (["area parkir", "kantong penyangga kendaraan", "kendaraan terparkir", "barisan mobil dan truk", "jalur parkir"], ["kapal saja", "laut terbuka", "gunung", "air tanpa area parkir"]),
        "4": (["dermaga", "ramp kapal", "area muat", "jalur kendaraan naik kapal", "aktivitas boarding", "kendaraan atau penumpang di area dermaga"], ["kapal saja tanpa dermaga", "close-up badan kapal", "laut terbuka", "gunung", "pemandangan pantai tanpa area muat"]),
    },
    "terminal": {
        "1": (["jalan akses terminal", "jalur bus", "kendaraan menuju terminal", "simpang akses"], ["interior bus", "gunung", "lanskap tanpa jalan"]),
        "2": (["halaman terminal", "area penyangga", "bus di area terminal", "parkir bus", "penumpang dan kendaraan"], ["interior bus", "gunung", "gedung saja tanpa halaman"]),
        "3": (["jalan keluar terminal", "jalur kendaraan meninggalkan terminal", "bus keluar"], ["interior bus", "gunung", "gedung saja"]),
    },
    "stasiun": {
        "1": (["jalan akses stasiun", "kendaraan menuju stasiun", "simpang akses"], ["interior kereta", "gunung", "lanskap tanpa jalan"]),
        "2": (["area drop-off", "halaman stasiun", "kendaraan", "taksi", "penumpang", "area depan stasiun"], ["interior kereta", "gunung", "gedung saja tanpa halaman"]),
        "3": (["jalan keluar stasiun", "kendaraan meninggalkan stasiun", "jalur keluar"], ["interior kereta", "gunung", "gedung saja"]),
    },
    "gerbang_tol": {
        "1": (["persimpangan menuju gerbang tol", "jalan pendekat", "arus kendaraan menuju tol"], ["lanskap tanpa jalan", "gunung"]),
        "2": (["gardu tol", "gerbang tol", "lajur tol", "antrean kendaraan di gerbang"], ["jalan bebas hambatan tanpa gerbang", "gunung"]),
        "3": (["simpang susun", "interchange", "ramp", "percabangan jalan tol"], ["gunung tanpa jaringan jalan", "lanskap"]),
        "4": (["jalan simpang kiri", "cabang kiri", "ramp kiri", "jalan sekitar 500 meter di sisi kiri"], ["cabang kanan", "kapal", "laut", "gunung tanpa jalan"]),
        "5": (["jalan simpang kanan", "cabang kanan", "ramp kanan", "jalan sekitar 500 meter di sisi kanan"], ["cabang kiri", "kapal", "laut", "gunung tanpa jalan"]),
    },
    "jalan_tol": {
        "1": (["ekor antrean jalan tol", "barisan kendaraan", "kemacetan memanjang", "kendaraan bergerak lambat"], ["jalan kosong", "gunung", "lanskap tanpa jalan"]),
        "2": (["kepala antrean", "bottleneck", "titik penyempitan", "pertemuan lajur", "ujung kemacetan"], ["jalan kosong", "gunung", "lanskap tanpa jalan"]),
    },
    "jalan_arteri": {
        "1": (["ekor kemacetan", "barisan kendaraan", "jalan arteri padat"], ["gunung", "lanskap tanpa jalan"]),
        "2": (["kepala kemacetan", "persimpangan", "kawasan pasar", "pertemuan jalan", "kendaraan menumpuk"], ["gunung", "lanskap tanpa jalan"]),
    },
    "rest_area": {
        "1": (["jalan tol menuju pintu masuk rest area", "antrean masuk", "akses rest area sekitar 500 meter sebelum gerbang"], ["gunung", "pemandangan tol tanpa akses rest area"]),
        "2": (["area rest area", "parkir", "fasilitas tempat istirahat", "kendaraan parkir", "bangunan layanan"], ["gunung", "jalan tol saja tanpa fasilitas rest area"]),
        "3": (["akses keluar rest area", "jalan kendaraan kembali ke tol", "arus keluar sekitar 500 meter"], ["gunung", "parkir saja tanpa akses keluar"]),
    },
}

# Bukti objek minimum yang relevan untuk setiap simpul. Ini adalah sinyal
# pendukung dari detector COCO, bukan klaim bahwa COCO dapat mengenali gerbang,
# loket, marka jalan, atau landmark khusus.
_SCENE_OBJECT_PROFILES = {
    "pelabuhan": {
        "1": {"weights": {"vehicle": 0.85, "person": 0.15}, "behavior": "queue",
              "classifier_terms": ["street", "road", "highway", "traffic light", "car", "truck", "van"]},
        "2": {"weights": {"vehicle": 0.70, "person": 0.30}, "behavior": "queue",
              "classifier_terms": ["tollbooth", "turnstile", "barrier", "booth", "gate", "ticket", "parking meter"]},
        "3": {"weights": {"vehicle": 0.90, "person": 0.10}, "behavior": "parking_occupancy",
              "classifier_terms": ["parking lot", "parking garage", "parking meter", "car", "truck"]},
        "4": {"weights": {"boat": 0.55, "vehicle": 0.30, "person": 0.15, "harbor": 0.10}, "behavior": "port_loading",
              "required_groups": [["boat", "harbor"], ["vehicle", "person"]],
              "classifier_terms": ["dock", "pier", "ferry", "container ship", "liner", "boat", "harbor"]},
    },
    "terminal": {
        "1": {"weights": {"vehicle": 0.85, "person": 0.15}, "behavior": "moving_flow",
              "classifier_terms": ["street", "road", "highway", "traffic light"]},
        "2": {"weights": {"bus": 0.50, "vehicle": 0.25, "person": 0.25}, "behavior": "bus_yard",
              "required_groups": [["bus", "vehicle", "person"]],
              "classifier_terms": ["bus station", "bus", "parking lot", "terminal", "traffic"]},
        "3": {"weights": {"vehicle": 0.85, "person": 0.15}, "behavior": "moving_flow",
              "classifier_terms": ["street", "road", "highway", "traffic light"]},
    },
    "stasiun": {
        "1": {"weights": {"vehicle": 0.85, "person": 0.15}, "behavior": "moving_flow",
              "classifier_terms": ["street", "road", "highway", "traffic light"]},
        "2": {"weights": {"train": 0.40, "vehicle": 0.30, "person": 0.30}, "behavior": "dropoff",
              "required_groups": [["train", "vehicle", "person"]],
              "classifier_terms": ["train station", "railway", "railroad", "platform", "train", "street"]},
        "3": {"weights": {"vehicle": 0.85, "person": 0.15}, "behavior": "moving_flow",
              "classifier_terms": ["street", "road", "highway", "traffic light"]},
    },
    "gerbang_tol": {
        "1": {"weights": {"vehicle": 0.90, "person": 0.10},
              "classifier_terms": ["street", "road", "highway", "intersection", "traffic light"]},
        "2": {"weights": {"vehicle": 0.80, "person": 0.20}, "behavior": "toll_gate_queue",
              "classifier_terms": ["tollbooth", "toll plaza", "barrier", "booth", "turnstile", "traffic light"]},
        "3": {"weights": {"vehicle": 0.90, "person": 0.10}, "behavior": "moving_flow",
              "classifier_terms": ["highway", "interchange", "overpass", "viaduct", "bridge", "road"]},
        "4": {"weights": {"vehicle": 0.95, "person": 0.05}, "behavior": "moving_flow",
              "classifier_terms": ["road", "highway", "ramp", "intersection", "street"]},
        "5": {"weights": {"vehicle": 0.95, "person": 0.05}, "behavior": "moving_flow",
              "classifier_terms": ["road", "highway", "ramp", "intersection", "street"]},
    },
    "jalan_tol": {
        "1": {"weights": {"vehicle": 0.90, "person": 0.10}, "behavior": "queue",
              "classifier_terms": ["highway", "motorway", "road", "traffic", "car", "truck", "bus"]},
        "2": {"weights": {"vehicle": 0.90, "person": 0.10}, "behavior": "bottleneck_queue",
              "classifier_terms": ["highway", "motorway", "road", "traffic", "car", "truck", "bus"]},
    },
    "jalan_arteri": {
        "1": {"weights": {"vehicle": 0.90, "person": 0.10}, "behavior": "queue",
              "classifier_terms": ["street", "road", "traffic", "traffic light", "car", "bus"]},
        "2": {"weights": {"vehicle": 0.65, "person": 0.35}, "behavior": "market_activity",
              "classifier_terms": ["street", "road", "market", "marketplace", "traffic", "traffic light", "crosswalk"]},
    },
    "rest_area": {
        "1": {"weights": {"vehicle": 0.90, "person": 0.10}, "behavior": "moving_flow",
              "classifier_terms": ["highway", "road", "service station", "gas station", "traffic"]},
        "2": {"weights": {"vehicle": 0.70, "person": 0.30}, "behavior": "parking_occupancy",
              "classifier_terms": ["parking lot", "parking garage", "gas station", "service station", "building"]},
        "3": {"weights": {"vehicle": 0.90, "person": 0.10}, "behavior": "moving_flow",
              "classifier_terms": ["highway", "road", "service station", "gas station", "traffic"]},
    },
}

for _template in TEMPLATES:
    _scenes = _SCENE_TARGETS.get(_template["code"], {})
    _profiles = _SCENE_OBJECT_PROFILES.get(_template["code"], {})
    for _point in _template["points"]:
        _target, _exclude = _scenes.get(_point["code"], ([], []))
        _point["target_cues"] = list(_target)
        _point["exclude_cues"] = list(_exclude)
        _point["requires_scene_match"] = bool(_target)
        _point["target_object_profile"] = copy.deepcopy(_profiles.get(_point["code"], {}))

_BY_CODE = {t["code"]: t for t in TEMPLATES}


def get_template(code: str) -> dict | None:
    t = _BY_CODE.get(code)
    return copy.deepcopy(t) if t else None


def all_templates() -> list[dict]:
    return copy.deepcopy(TEMPLATES)


def point_map(template: dict) -> dict[str, dict]:
    return {p["code"]: p for p in template["points"]}


def resolve_route(template: dict, custom_route: dict | None = None) -> dict:
    """Gabungkan rute default template dengan konfigurasi lintasan operator."""
    route = {
        "outbound": list(template["route_outbound"]),
        "return": list(template["route_return"]),
        "turnarounds": list(template["turnarounds"]),
    }
    if custom_route:
        valid = set(point_map(template))
        for key in ("outbound", "return", "turnarounds"):
            seq = custom_route.get(key)
            if seq:
                seq = [str(s) for s in seq]
                bad = [s for s in seq if s not in valid]
                if bad:
                    raise ValueError(f"Titik tidak dikenal pada lintasan '{key}': {bad}")
                route[key] = seq
    return route


# Deteksi jenis lokasi dari nama lokasi laporan (urutan penting: yang paling spesifik dulu).
_DETECT_RULES = [
    ("pelabuhan", r"\bpel(abuhan)?\b|\bport\b|dermaga|penyeberangan|\basdp\b|\bbakauheni\b|\bmerak\b|\bketapang\b|\bgilimanuk\b"),
    ("rest_area", r"\brest\s*area\b|\bra\b|tempat istirahat|\btip\b|\btipl?\b"),
    ("gerbang_tol", r"\bgt\b|gerbang\s*tol|\bgerbang\b|\bgardu\b"),
    ("terminal", r"\bterminal\b|\bterm\b"),
    ("stasiun", r"\bstasiun\b|\bst\b|\bstation\b"),
    ("jalan_tol", r"\btol\b|\bkm\s*\d|\bjalan bebas hambatan\b"),
    ("jalan_arteri", r"\bjalan\b|\bjl\b|\barteri\b|\bsimpang\b|\bpasar\b|\bjalur\b|\bpantura\b|\bbundaran\b"),
]


def detect_template(location_name: str | None) -> str | None:
    """Tebak kode template dari nama lokasi, mis. "Pel. Merak" -> pelabuhan, "GT Cikatama" -> gerbang_tol,
    "RA KM 57 Tol Jakarta-Cikampek" -> rest_area. None bila tidak dikenali."""
    if not location_name:
        return None
    text = re.sub(r"[._/-]+", " ", str(location_name).lower())
    for code, pattern in _DETECT_RULES:
        if re.search(pattern, text):
            return code
    return None


def route_text(seq: list[str]) -> str:
    return " → ".join(seq)
