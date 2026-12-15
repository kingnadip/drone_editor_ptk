"""Konfigurasi terpusat Drone Video Platform (modul Drone Video Trimmer).

Semua path bersifat lokal. Direktori data dapat dipindahkan melalui variabel
lingkungan ``ADT_DATA_DIR`` (dipakai juga oleh pengujian otomatis).
"""
from __future__ import annotations

import os
from pathlib import Path
from .storage_layout import resolve_storage_layout

APP_NAME = "Drone Video Platform"
APP_VERSION = "2.93.38"

BACKEND_DIR = Path(__file__).resolve().parents[2]
ROOT_DIR = BACKEND_DIR.parent
FRONTEND_DIST = ROOT_DIR / "frontend" / "dist"


def _data_dir() -> Path:
    # ADT_DATA_DIR is the historical public setting; DVP_HOME supplies the
    # portable default when no explicit data-root override is present.
    return resolve_storage_layout(app_root=ROOT_DIR).data


class Paths:
    """Lokasi direktori data. Dievaluasi ulang lewat ``refresh()`` (untuk tes)."""

    def __init__(self) -> None:
        self.refresh()

    def refresh(self) -> None:
        self.data = _data_dir()
        self.projects = self.data / "projects"
        self.uploads = self.data / "uploads"
        self.temporary = self.data / "temporary"
        self.exports = self.data / "exports"  # legacy-compatible export root
        self.download_results = self.data / "downloader" / "downloads"
        self.trimmer_root = self.data / "trimmer"
        self.trimmer_results = self.trimmer_root / "results"
        self.trimmer_evidence = self.trimmer_root / "evidence"
        self.trimmer_manifests = self.trimmer_root / "manifests"
        self.trimmer_temp = self.trimmer_root / "temp"
        self.trimmer_history = self.trimmer_root / "history"
        self.compiler_root = self.data / "compiler"
        self.compiler_results = self.compiler_root / "results"
        self.compiler_projects = self.compiler_root / "projects"
        self.compiler_assets = self.compiler_root / "assets"
        self.compiler_media = self.compiler_root / "media"
        self.compiler_temp = self.compiler_root / "temp"
        self.models = self.data / "models"
        self.dataset = self.models / "dataset"
        self.database_dir = self.data / "database"
        self.database = self.database_dir / "ai_drone_trimmer.db"
        self.logs = resolve_storage_layout().logs

    def ensure(self) -> None:
        # Keep the actual production bootstrap connected to the persistent
        # storage anchor. Paths.ensure() is the historical entry point used by
        # main.bootstrap(); pinning only StorageLayout.ensure() was insufficient
        # because that method was not called by this application path.
        layout = resolve_storage_layout(app_root=ROOT_DIR)
        if self.data.absolute() == layout.data.absolute():
            layout.ensure()
        for p in (self.projects, self.uploads, self.temporary, self.exports,
                  self.download_results, self.trimmer_root, self.trimmer_results,
                  self.trimmer_evidence, self.trimmer_manifests, self.trimmer_temp, self.trimmer_history,
                  self.compiler_root, self.compiler_results, self.compiler_projects,
                  self.compiler_assets, self.compiler_media, self.compiler_temp,
                  self.models, self.dataset, self.database_dir, self.logs):
            p.mkdir(parents=True, exist_ok=True)
        # In production, self.data is resolved from this layout. If a test or
        # explicit in-process fixture replaced Paths.data, do not rewrite the
        # user's persistent anchor to that temporary fixture.


paths = Paths()

# ----------------------------------------------------------------- batasan
# Maksimal 24 video sumber per satu batch Trimmer untuk mengendalikan concurrency.
# Ini TIDAK membatasi jumlah URL/video pada Training Reference Intake, yang memakai
# antrean paginated dan batas pengaman terpisah per discovery pass.
MAX_BATCH_VIDEOS = 24
DURATION_MIN, DURATION_MAX, DURATION_STEP = 10, 60, 5
FINAL_DURATIONS = tuple(range(15, DURATION_MAX + 1, DURATION_STEP))  # 15, 20, ..., 60
CONCURRENCY_OPTIONS = (1, 2, 3, 4)  # 4 diterima untuk kompatibilitas lama; runtime tetap dibatasi maksimal 3
DEFAULT_CONCURRENCY = 3
TRIP_MODES = ("outbound", "round_trip")  # pergi saja / pergi dan kembali
VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".mts", ".ts", ".lrf"}

TRAFFIC_CONDITIONS = [
    "Normal",
    "Normal Lancar",
    "Lancar",  # legacy value retained for old projects
    "Ramai Lancar",
    "Ramai",
    "Padat",
    "Padat Merayap",
    "Macet",
    "Tidak Teridentifikasi",
]
DEFAULT_TRAFFIC = "Tidak Teridentifikasi"

# Status antrean (kode internal -> label Indonesia)
ITEM_STATUS_LABELS = {
    "waiting": "Menunggu",
    "analyzing": "Sedang dianalisis",
    "analyzed": "Analisis selesai",
    "processing": "Sedang diproses",
    "review": "Menunggu review",
    "done": "Selesai direview",
    "failed": "Gagal",
    "cancelled": "Dibatalkan",
}
BATCH_STATUS_LABELS = {
    "draft": "Draf",
    "queued": "Dalam antrean",
    "running": "Berjalan",
    "paused": "Dijeda",
    "review": "Menunggu review",
    "completed": "Selesai",
    "cancelled": "Dibatalkan",
    "failed": "Gagal",
}

# Pengaturan default (dapat diubah dari halaman Pengaturan, disimpan di SQLite)
DEFAULT_SETTINGS = {
    "trimmer_operational_proxy": False,  # opt-in if H.265 browser review needs a proxy
    "trimmer_profile": "reference",  # quality-first: restore Rev135.3 sampling; legacy operational retired
    "default_concurrency": DEFAULT_CONCURRENCY,
    "global_trimmer_concurrency": 3,  # global worker target across unique nodes/projects; batch lane is always one
    "adaptive_trimmer_concurrency": True,  # global 1–3 proyek/simpul unik berdasarkan RAM, CPU dan kapasitas hardware
    "default_final_duration": 15,
    "adaptive_final_duration_selection": True,  # skor 15–60 dtk dari evidence kandidat yang sudah tersimpan
    "default_trip_mode": "round_trip",
    "analysis_sample_fps": 4.0,         # nilai maksimum; laju aktual diadaptasi menurut durasi/hardware
    "analysis_width": 480,              # batas atas lebar frame; sumber panjang otomatis diturunkan
    "detector_sample_fps": 1.0,         # batas atas; sampling YOLO/ONNX diadaptasi menurut hardware
    "max_analysis_samples": 6000,       # cakupan temporal PASS 1 untuk seluruh video
    "quality_audit_max_samples": 30,    # audit detail PASS 5: maksimum 30 frame unik per video
    "analysis_retry_attempts": 2,       # dua retry otomatis setelah percobaan pertama gagal
    "export_retry_attempts": 2,         # dua retry otomatis setelah percobaan pertama gagal
    "generate_preview_proxy": True,     # buat proxy H.264 480p untuk preview browser
    "proxy_height": 480,
    "export_mode": "auto",              # auto | reencode | copy
    "export_max_height": 0,             # 0 = pertahankan resolusi asli sumber
    "export_fps": 30,                   # hanya dipakai bila frame rate sumber berbeda-beda
    "export_crf": 16,                   # H.264 CRF 14–18 = kualitas sangat tinggi
    "export_preset": "slow",            # kualitas tinggi untuk render final; lebih berat daripada medium
    "export_codec": "h264",             # h264 | hevc
    "export_audio_bitrate": 320,        # kbps AAC
    "allow_visual_retouch": False,      # default: tidak mengubah detail/tekstur isi gambar
    "enhance_low_resolution": False,     # hanya aktif bila allow_visual_retouch diaktifkan eksplisit
    "enhancement_min_source_height": 540,
    "enhancement_target_height": 720,    # hanya upscale hasil turunan; file sumber tetap utuh
    "enhancement_denoise_strength": 1.2,
    "enhancement_sharpen_strength": 0.35,
    "use_gpu_encoder": False,           # NVENC lebih cepat tetapi kualitas per bit di bawah x264 slow
    "quality_profile_version": 6,
    "min_segment_seconds": 4.0,
    "max_segment_seconds": 16.0,
    "min_blur_laplacian_variance": 18.0,
    "max_segment_blur_fraction": 0.18,
    "min_good_frame_fraction": 0.80,
    "max_obstruction_fraction": 0.18,
    "drone_stationary_motion_threshold_px_s": 0.45,  # hard reject after >=3.0 s of stationary camera motion
    "retreat_scale_ratio_threshold": 0.68,
    "safe_interval_min_seconds": 4.0,
    "min_candidate_score": 0.42,
    "support_share": 0.2,               # porsi "momen pendukung" dari durasi final
    "metadata_time_is_utc": True,       # creation_time video dianggap UTC
    "local_utc_offset_hours": 7,        # WIB
    "include_home_point": False,        # sertakan footage Home Point di video final
    "output_dir": "",                   # kosong = data/exports
}
