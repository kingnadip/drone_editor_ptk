import type {
  Batch,
  DownloadOptions,
  Entry,
  Health,
  LocalFolder,
  LocalFolderChild,
  LocalRoot,
  ParseResponse,
} from "../types";

// Modul Drone Video Downloader: endpoint same-origin di bawah /api/downloader.
// Pada Vite development, proxy mendeteksi port backend DVP aktif (8000–8010);
// produksi dilayani FastAPI sehingga tidak memerlukan API base URL eksternal.
// Default: alamat relatif (proxy Vite saat dev, atau backend yang sama saat build). Bisa diganti via VITE_API_BASE.
export const API_BASE: string = (import.meta.env.VITE_API_BASE as string | undefined) ?? "";

export interface ReportVideoJob {
  job_id: string;
  video_id?: string;
  status: string;
  stage?: string;
  message?: string;
  title?: string;
  channel_title?: string;
  updated_at?: string;
  downloaded_bytes?: number;
  related_sources_added?: number;
  related_sources_duplicates?: number;
  related_source_ids?: string[];
  source_inventory_status?: string;
  channel_playlists_discovered?: number;
  source_discovery_warnings?: string[];
  source_discovery_attempts?: number;
  source_name_match?: { matched?: boolean; score?: number; reference_name?: string; matched_name?: string; matched_field?: string; reason?: string };
  channel_identity_resolution?: { resolved?: boolean; method?: string; score?: number; resolved_name?: string; reason?: string };
  identification_visual_attempts?: number;
  live_archive_attempts?: number;
  metadata_screening?: {
    canonical_title?: string;
    pipeline_reason?: string;
    node_identity_accepted?: boolean;
    node_identity_confidence?: number;
    monitoring_recognition?: {
      node_name?: string;
      event_date?: string;
      event_time?: string;
      timezone?: string;
      weekday?: string;
      traffic_condition?: string;
      canonical_title?: string;
      recognition_status?: string;
      [key: string]: unknown;
    };
    [key: string]: unknown;
  };
  analysis_eligibility?: {
    eligible?: boolean;
    location?: string;
    event_date?: string;
    event_time?: string;
    canonical_title?: string;
    reason?: string;
    [key: string]: unknown;
  };
  identification_visual_screening?: {
    status?: string;
    reason?: string;
    process_id?: string;
    process_label?: string;
    sampled_frames?: number;
    sample_resolution_max?: number;
    sample_duration_seconds?: number;
    process_role?: string;
    analysis_process?: string;
    download_preflight_process?: string;
    visual_confirmed?: boolean;
    decision_basis?: string;
  };
  analysis_pipeline?: {
    process_id?: string;
    process_label?: string;
    process_role?: string;
    analysis_process_id?: string;
    sampled_frames?: number;
    duration_seconds?: number;
    sampling_strategy?: string;
    status?: string;
    queue?: string;
    queue_key?: string;
    detail?: string;
    started?: boolean;
    discovery?: Record<string, unknown>;
    traffic_visual_assessment?: { level?: string; label?: string; detail?: string };
    weather_visual_assessment?: { status?: string; visibility?: string; note?: string };
    vehicle_presence_ratio?: number;
    mean_vehicles_per_sample?: number;
    traffic_congestion_index_visual?: number | null;
    quality_note?: string;
    updated_at?: string;
  };
  standard_filename?: string;
}

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`${API_BASE}${path}`, {
      ...init,
      headers: { "Content-Type": "application/json", ...(init?.headers ?? {}) },
    });
  } catch {
    throw new ApiError(
      "Layanan lokal belum memberikan respons. Data terakhir tetap dipertahankan; coba lagi setelah pemeriksaan berikutnya.",
      0,
    );
  }
  const text = await res.text();
  let data: unknown = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = text;
  }
  if (!res.ok) {
    let msg = `Permintaan gagal (HTTP ${res.status})`;
    if (data && typeof data === "object" && "detail" in data) {
      const detail = (data as { detail: unknown }).detail;
      if (typeof detail === "string") msg = detail;
      else if (Array.isArray(detail))
        msg = detail
          .map((d: { msg?: string; loc?: unknown[] }) => `${(d.loc ?? []).join(".")}: ${d.msg ?? ""}`)
          .join("; ");
    }
    throw new ApiError(msg, res.status);
  }
  return data as T;
}

const post = (body: unknown): RequestInit => ({ method: "POST", body: JSON.stringify(body) });

export const api = {
  health: () => request<Health>("/api/downloader/health"),
  parse: (text: string) => request<ParseResponse>("/api/downloader/parse", post({ text })),
  registerYoutubeSourcesFromReport: (entries: Entry[], rightsConfirmed = false, maxChannelPlaylists = 1000) =>
    request<{ added: number; duplicates: number; sources: Array<{ source_id?: string; scope?: string; label?: string; source_url?: string; metadata_status?: string; created_from_report?: boolean }>; created_sources?: Array<{ source_id?: string; scope?: string; label?: string; source_url?: string }>; message: string; auto_download_enabled: boolean; metadata_jobs_queued: number; one_shot_queued?: number; one_shot_waiting_rights?: number; one_shot_duplicates?: number; one_shot_job_ids?: string[]; source_discovery_queued?: number; metadata_status: string }>(
      "/api/sources/youtube/report-intake", post({ entries, rights_confirmed: rightsConfirmed, max_channel_playlists: Math.max(1, Math.min(5000, maxChannelPlaylists || 1000)) }),
    ),
  youtubeReportVideoJobs: (jobIds: string[]) =>
    request<{ jobs: ReportVideoJob[] }>(
      `/api/sources/youtube/report-video-jobs?job_ids=${encodeURIComponent(jobIds.join(","))}`,
    ),
  previewNames: (entries: Entry[]) => request<{ entries: Entry[] }>("/api/downloader/naming/preview", post({ entries })),

  localRoots: () => request<{ roots: LocalRoot[]; default: string }>("/api/downloader/local/roots"),
  localFolder: (path: string) => request<LocalFolder>(`/api/downloader/local/folders?path=${encodeURIComponent(path)}`),
  localCreateFolder: (parent: string, name: string) =>
    request<LocalFolderChild>("/api/downloader/local/folders", post({ parent, name })),
  localPick: (initial?: string | null) => request<{ path: string | null }>("/api/downloader/local/pick", post({ initial })),
  localOpen: (path: string) => request<{ ok: boolean }>("/api/downloader/local/open", post({ path })),

  createBatch: (entries: Entry[], options: DownloadOptions, outputDir: string, reportDate: string | null) =>
    request<Batch>(
      "/api/downloader/batches",
      post({ entries, ...options, output_dir: outputDir, create_dir: true, report_date: reportDate }),
    ),
  listBatches: () => request<{ batches: Batch[] }>("/api/downloader/batches"),
  getBatch: (id: string) => request<Batch>(`/api/downloader/batches/${encodeURIComponent(id)}`),
  cancelBatch: (id: string) => request<Batch>(`/api/downloader/batches/${encodeURIComponent(id)}/cancel`, { method: "POST" }),
  retryBatch: (id: string, jobIds?: string[]) =>
    request<{ retried: number; batch: Batch }>(
      `/api/downloader/batches/${encodeURIComponent(id)}/retry`,
      post({ job_ids: jobIds ?? null }),
    ),
  cancelJob: (batchId: string, jobId: string) =>
    request(`/api/downloader/batches/${encodeURIComponent(batchId)}/jobs/${encodeURIComponent(jobId)}/cancel`, {
      method: "POST",
    }),
  retryJob: (batchId: string, jobId: string) =>
    request<{ retried: number; batch: Batch }>(
      `/api/downloader/batches/${encodeURIComponent(batchId)}/jobs/${encodeURIComponent(jobId)}/retry`,
      { method: "POST" },
    ),
  downloadFiles: (q: { dateFrom?: string; dateTo?: string; dateBasis?: "report" | "downloaded"; q?: string; includeDeleted?: boolean }) => {
    const p = new URLSearchParams();
    if (q.dateFrom) p.set("date_from", q.dateFrom);
    if (q.dateTo) p.set("date_to", q.dateTo);
    if (q.dateBasis) p.set("date_basis", q.dateBasis);
    if (q.q) p.set("q", q.q);
    if (q.includeDeleted) p.set("include_deleted", "true");
    return request<{ files: DownloadedFile[]; count: number }>(`/api/downloader/files?${p.toString()}`);
  },
  deleteDownloadFiles: (jobIds: string[], confirmation: string) =>
    request<{ deleted_count: number; freed_bytes: number; deleted: unknown[]; skipped: unknown[]; errors: unknown[] }>(
      "/api/downloader/files", { method: "DELETE", body: JSON.stringify({ job_ids: jobIds, confirmation }) },
    ),
};


export interface DownloadedFile {
  batch_id: string; job_id: string; filename: string; path: string | null; exists: boolean;
  file_deleted: boolean; can_delete: boolean; deleted_at: string | null; date: string | null; date_basis: string;
  finished_at: string | null; location: string | null; traffic: string | null; url: string;
  status: string; size_bytes: number; output_dir: string;
}
