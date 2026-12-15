-- Drone Video Platform (modul Trimmer) - skema SQLite
-- File video TIDAK disimpan sebagai BLOB; hanya path lokal yang direferensikan.

CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS templates (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    location_type TEXT NOT NULL,
    description TEXT,
    route_outbound_json TEXT NOT NULL,
    route_return_json TEXT NOT NULL,
    turnarounds_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS template_points (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    template_code TEXT NOT NULL REFERENCES templates(code) ON DELETE CASCADE,
    code TEXT NOT NULL,
    number INTEGER NOT NULL,
    name TEXT NOT NULL,
    description TEXT,
    importance REAL NOT NULL DEFAULT 1.0,
    zone_weight REAL NOT NULL DEFAULT 1.0,
    UNIQUE(template_code, code)
);

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT,
    template_code TEXT NOT NULL REFERENCES templates(code),
    location_name TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batch_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    template_code TEXT NOT NULL,
    final_duration INTEGER NOT NULL,
    trip_mode TEXT NOT NULL,
    concurrency INTEGER NOT NULL,
    metadata_mode TEXT NOT NULL DEFAULT 'shared',   -- shared | per_final
    route_json TEXT,                                -- konfigurasi lintasan operator
    status TEXT NOT NULL DEFAULT 'draft',
    recovered INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS location_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER REFERENCES batch_jobs(id) ON DELETE CASCADE,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    location_name TEXT,
    location_type TEXT,
    traffic_condition TEXT,
    event_date TEXT,       -- YYYY-MM-DD (input operator)
    event_time TEXT,       -- HH:MM (input operator)
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_videos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    batch_id INTEGER REFERENCES batch_jobs(id) ON DELETE CASCADE,
    location_group_id INTEGER REFERENCES location_groups(id) ON DELETE SET NULL,
    filename TEXT NOT NULL,
    path TEXT NOT NULL,
    is_uploaded INTEGER NOT NULL DEFAULT 1,   -- 1 = salinan di data/uploads, 0 = referensi path lokal
    size_bytes INTEGER,
    duration REAL,
    width INTEGER,
    height INTEGER,
    fps REAL,
    codec TEXT,
    audio_codec TEXT,
    creation_time TEXT,      -- ISO dari metadata (jika ada)
    metadata_json TEXT,
    proxy_path TEXT,
    order_index INTEGER NOT NULL DEFAULT 0,
    point_mapping_json TEXT, -- pemetaan manual: daftar titik yang dicakup video
    direction_override TEXT, -- outbound | return | null
    probe_error TEXT,
    uploaded_at TEXT NOT NULL,
    -- informasi video per file (otomatis dari Drone Video Downloader / nama file, dapat dikoreksi)
    location_name TEXT,
    traffic_condition TEXT,
    event_date TEXT,          -- YYYY-MM-DD
    event_time TEXT,          -- HH:MM
    source_origin TEXT,       -- upload | path | downloader
    template_code TEXT,       -- jenis lokasi per video (null = template batch)
    source_meta_json TEXT     -- hasil parsing laporan (lokasi, cuaca, lalin, url, ...)
);

CREATE TABLE IF NOT EXISTS batch_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES batch_jobs(id) ON DELETE CASCADE,
    video_id INTEGER NOT NULL REFERENCES source_videos(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'waiting',
    progress REAL NOT NULL DEFAULT 0,
    last_progress_at TEXT,
    stage TEXT,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_after REAL,
    error_code TEXT,
    error_stage TEXT,
    error_recommendation TEXT,
    queue_entered_at REAL,
    defer_reason TEXT,
    defer_kind TEXT,
    defer_count INTEGER NOT NULL DEFAULT 0,
    candidate_count INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS analysis_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id INTEGER NOT NULL REFERENCES source_videos(id) ON DELETE CASCADE,
    batch_item_id INTEGER REFERENCES batch_items(id) ON DELETE SET NULL,
    status TEXT NOT NULL,
    device TEXT,
    detector TEXT,
    is_heuristic INTEGER NOT NULL DEFAULT 1,
    result_json TEXT,
    error TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS candidate_segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id INTEGER NOT NULL REFERENCES source_videos(id) ON DELETE CASCADE,
    analysis_job_id INTEGER REFERENCES analysis_jobs(id) ON DELETE SET NULL,
    point_code TEXT NOT NULL,
    direction TEXT NOT NULL,            -- outbound | return
    t_start REAL NOT NULL,
    t_end REAL NOT NULL,
    ai_start REAL,
    ai_end REAL,
    ai_point_code TEXT,
    ai_direction TEXT,
    quality_score REAL,
    relevance_score REAL,
    stability_score REAL,
    sharpness_score REAL,
    activity_score REAL,
    object_density REAL,
    confidence REAL,
    recommended_duration REAL,
    reason TEXT,
    features_json TEXT,
    traffic_suggestion TEXT,
    origin TEXT NOT NULL DEFAULT 'ai',  -- ai | operator
    edited INTEGER NOT NULL DEFAULT 0,
    verified INTEGER NOT NULL DEFAULT 0,
    needs_verification INTEGER NOT NULL DEFAULT 1,
    is_turnaround INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS final_videos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    batch_id INTEGER REFERENCES batch_jobs(id) ON DELETE SET NULL,
    group_ids_json TEXT NOT NULL,
    cross_location INTEGER NOT NULL DEFAULT 0,
    template_code TEXT NOT NULL,
    target_duration INTEGER NOT NULL,
    trip_mode TEXT NOT NULL,
    location_name TEXT,
    location_type TEXT,
    traffic_condition TEXT,
    event_date TEXT,
    event_time TEXT,
    time_source TEXT,            -- metadata | operator | unknown
    custom_filename TEXT,
    status TEXT NOT NULL DEFAULT 'draft',   -- draft | ready | exporting | exported | failed
    approved_duration_mismatch INTEGER NOT NULL DEFAULT 0,
    warnings_json TEXT,
    selection_report_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    source_video_id INTEGER REFERENCES source_videos(id) ON DELETE CASCADE  -- 1 video sumber = 1 video hasil
);

CREATE TABLE IF NOT EXISTS final_video_segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    final_video_id INTEGER NOT NULL REFERENCES final_videos(id) ON DELETE CASCADE,
    candidate_id INTEGER REFERENCES candidate_segments(id) ON DELETE SET NULL,
    video_id INTEGER NOT NULL REFERENCES source_videos(id) ON DELETE CASCADE,
    order_index INTEGER NOT NULL,
    point_code TEXT,
    direction TEXT,
    role TEXT NOT NULL DEFAULT 'point',   -- point | support
    t_start REAL NOT NULL,
    t_end REAL NOT NULL,
    ai_start REAL,
    ai_end REAL,
    origin TEXT NOT NULL DEFAULT 'ai',
    edited INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS segment_edits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    final_video_id INTEGER,
    final_segment_id INTEGER,
    candidate_id INTEGER,
    action TEXT NOT NULL,
    old_value_json TEXT,
    new_value_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS export_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    final_video_id INTEGER NOT NULL REFERENCES final_videos(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,            -- final | individual | preview
    status TEXT NOT NULL,          -- queued | running | done | failed
    progress REAL NOT NULL DEFAULT 0,
    mode TEXT,
    encoder TEXT,
    output_path TEXT,
    output_files_json TEXT,
    duration REAL,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    stage TEXT,
    wait_reason TEXT,
    updated_at TEXT,
    worker_pid INTEGER,
    worker_host TEXT,
    dispatch_failures INTEGER NOT NULL DEFAULT 0,
    retry_after REAL,
    created_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS media_library (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    filename TEXT NOT NULL,
    size_bytes INTEGER,
    metadata_json TEXT,
    downloader_batch_id TEXT,
    downloader_job_id TEXT,
    report_date TEXT,
    status TEXT NOT NULL DEFAULT 'available',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_media_library_created ON media_library(created_at DESC);
CREATE INDEX IF NOT EXISTS ix_media_library_batch ON media_library(downloader_batch_id);
CREATE INDEX IF NOT EXISTS ix_media_library_status_id ON media_library(status, id);

CREATE TABLE IF NOT EXISTS model_configurations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,          -- detector | scene | traffic
    name TEXT NOT NULL,
    path TEXT,
    enabled INTEGER NOT NULL DEFAULT 0,
    params_json TEXT,
    validated INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS operator_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER,
    video_id INTEGER,
    candidate_id INTEGER,
    template_code TEXT,
    point_code TEXT,
    direction TEXT,
    t_start REAL,
    t_end REAL,
    is_turnaround INTEGER DEFAULT 0,
    quality_label TEXT,
    traffic_label TEXT,
    visual_features_json TEXT,
    action TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_videos_batch ON source_videos(batch_id);
CREATE INDEX IF NOT EXISTS ix_source_videos_path ON source_videos(path);
CREATE INDEX IF NOT EXISTS ix_items_batch ON batch_items(batch_id);
CREATE INDEX IF NOT EXISTS ix_cand_video ON candidate_segments(video_id);
CREATE INDEX IF NOT EXISTS ix_fseg_final ON final_video_segments(final_video_id);
CREATE INDEX IF NOT EXISTS ix_export_final ON export_jobs(final_video_id);


-- Rev57: visual-only traffic intelligence persistent history.
CREATE TABLE IF NOT EXISTS traffic_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL UNIQUE,
    video_id INTEGER,
    node_key TEXT,
    scene_key TEXT,
    detector_name TEXT,
    measurement_mode TEXT,
    status TEXT NOT NULL,
    report_path TEXT,
    observed_duration_s REAL,
    summary_json TEXT,
    quality_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_traffic_sessions_node ON traffic_sessions(node_key, id DESC);
CREATE INDEX IF NOT EXISTS ix_traffic_sessions_video ON traffic_sessions(video_id, id DESC);

CREATE TABLE IF NOT EXISTS traffic_metric_windows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES traffic_sessions(job_id) ON DELETE CASCADE,
    media_time_s REAL NOT NULL,
    active_vehicle_count INTEGER,
    stopped_vehicle_count INTEGER,
    visual_road_coverage_pct REAL,
    time_occupancy_sample INTEGER,
    queue_extent_px REAL,
    metric_json TEXT
);
CREATE INDEX IF NOT EXISTS ix_traffic_windows_job_time ON traffic_metric_windows(job_id, media_time_s);

CREATE TABLE IF NOT EXISTS traffic_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES traffic_sessions(job_id) ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    start_s REAL,
    end_s REAL,
    quality_status TEXT,
    event_json TEXT
);
CREATE INDEX IF NOT EXISTS ix_traffic_events_job_start ON traffic_events(job_id, start_s);

CREATE TABLE IF NOT EXISTS traffic_vehicle_tracks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES traffic_sessions(job_id) ON DELETE CASCADE,
    track_id INTEGER NOT NULL,
    vehicle_class TEXT,
    first_seen_s REAL,
    last_seen_s REAL,
    observations INTEGER,
    lane_id INTEGER,
    direction TEXT,
    stopped_status TEXT,
    mean_detection_confidence REAL,
    track_json TEXT,
    UNIQUE(job_id, track_id)
);
CREATE INDEX IF NOT EXISTS ix_traffic_tracks_job_class ON traffic_vehicle_tracks(job_id, vehicle_class);

CREATE TABLE IF NOT EXISTS traffic_forecasts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES traffic_sessions(job_id) ON DELETE CASCADE,
    target_metric TEXT NOT NULL,
    horizon_minutes INTEGER NOT NULL,
    predicted_value REAL,
    method TEXT,
    quality_status TEXT,
    forecast_json TEXT
);
CREATE INDEX IF NOT EXISTS ix_traffic_forecasts_job ON traffic_forecasts(job_id);

CREATE TABLE IF NOT EXISTS road_references (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    node_key TEXT NOT NULL,
    scene_key TEXT NOT NULL,
    source_video_id INTEGER,
    coordinate_space TEXT NOT NULL DEFAULT 'normalized_image_space_only',
    reference_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(node_key, scene_key)
);
CREATE INDEX IF NOT EXISTS ix_road_references_node ON road_references(node_key, scene_key);


-- Rev75: durable AI Analysis queue/report documents. JSON files remain mirrored for
-- compatibility and recovery; SQLite is the authoritative transactional copy.
CREATE TABLE IF NOT EXISTS ai_analysis_documents (
    document_key TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Rev76: durable per-video URL intake jobs, shared by direct URL and WhatsApp.
CREATE TABLE IF NOT EXISTS source_video_jobs (
    job_id TEXT PRIMARY KEY,
    video_id TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_source_video_jobs_status ON source_video_jobs(status, updated_at DESC);

-- Rev76: persistent AI Transport Intelligence execution state.
CREATE TABLE IF NOT EXISTS transport_ai_jobs (
    job_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_transport_ai_jobs_status ON transport_ai_jobs(status, updated_at DESC);


-- Rev77: scalable persistent URL training imports. Items are separate rows so a
-- playlist/channel with thousands of videos does not rewrite one giant JSON file.
CREATE TABLE IF NOT EXISTS training_reference_jobs (
    job_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_training_reference_jobs_status ON training_reference_jobs(status, updated_at DESC);
CREATE TABLE IF NOT EXISTS training_reference_items (
    job_id TEXT NOT NULL REFERENCES training_reference_jobs(job_id) ON DELETE CASCADE,
    video_id TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(job_id, video_id)
);
CREATE INDEX IF NOT EXISTS ix_training_reference_items_status ON training_reference_items(job_id, status);

-- Rev79: durable cloud source ingestion jobs (public Google Drive / SharePoint links).
CREATE TABLE IF NOT EXISTS cloud_source_jobs (
    job_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_cloud_source_jobs_status ON cloud_source_jobs(status, updated_at DESC);
