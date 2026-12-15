# Changelog — Patch49 HF29 PostgreSQL Source and Historical Queue Recovery

## Patch49 HF29

- Decoupled PostgreSQL location-name joins from coordinate-master readiness. Rows can now resolve their physical location through the foreign key even when the institutional master table omits latitude/longitude.
- Corrected video-ID extraction so a valid institutional `video_id` is not discarded when `link_live` contains a local/private or explicitly allowlisted internal playback URL. Arbitrary public hosts and recognized YouTube URLs that conflict with the stored ID are still rejected.
- Prevented unsafe incremental reads from falling back to `created_at` when `updated_at` exists but is not indexed. The reader switches to bounded full reconciliation rather than silently missing edits to existing rows.
- Retried persisted Strategy inbox candidates on every PostgreSQL poll, not only when the current poll returns zero rows. This prevents old metadata-only/ownership-conflict candidates from being starved by a continuously changing source.
- Applied critical-node ranking to Strategy job creation, local inbox recovery, durable one-shot job refill, and recurring source refill.
- Changed historical source download ordering from newest-first to critical-first, then oldest event date/time first within each priority tier. Repeated per-cycle limits now advance through history deterministically instead of repeatedly favoring the newest page.
- Recovered orphaned YouTube metadata jobs left in `processing` after a crash/reboot. Requeue only occurs after 20 minutes and only when no live source lock or pending worker exists.
- Corrected Strategy pipeline progress joins to use both `strategy_source_id` and `video_id`, preventing jobs from another source from being shown as the current source's result.
- Kept Patch48's media reconciliation logger fix, PostgreSQL keyset pagination, rolling 7-day backward/7-day forward window, Live archive retry, and non-destructive storage behavior.

## Patch48 HF28 — PostgreSQL/Download Pipeline Recovery

- Fixed PostgreSQL incremental SELECT parameter binding: event-date window parameters are now passed with timestamp watermark/keyset parameters on every page.
- Fixed historical keyset pagination for DATE, TIMESTAMP and TIMESTAMPTZ columns; full scans are deterministic oldest-first and preserve the full timestamp precision.
- Added typed keyset support for UUID, integer/bigint, numeric and text primary keys; valid non-UUID institutional IDs are no longer rejected.
- Rolling mode without explicit dates now includes seven days of history plus seven days of future scheduled events.
- WIB event-date normalization now converts aware PostgreSQL timestamps to the Asia/Jakarta calendar day.
- Upcoming/live videos remain in `waiting_live_archive` with 15-minute retries for up to 30 days; every retry refreshes YouTube metadata so a cached `is_upcoming` state cannot trap the job indefinitely.
- Critical-node prefetch now includes the separate critical tier and searches filename/source metadata/metadata JSON as well as project/location names.
- One-shot job workers reload only the requested job, preserve creation order, refill queue slots immediately on completion, and are recovered regardless of whether recurring YouTube sources are enabled.
- Retry scans filter not-yet-due jobs in SQLite and do not repeatedly decode the complete JSON mirror when SQLite is authoritative.
- Media Library reconciliation now defines its module logger, fixing the observed `NameError: name 'log' is not defined`.
- yt-dlp no longer combines an absolute output template with ignored `paths` options.
- PostgreSQL status now exposes cursor state, job status counts, query window, source key types, row normalization totals and rejection reasons.
- Scheduler installation safely invokes the verified legacy automation retirement helper; browser close logs explicitly record a clean status-0 exit.

## Patch46 HF26 retained

- Portable first-start handles a corrupt legacy AppData database by byte-verifying and quarantining the original instead of silently restoring it.
- Full STOP, managed task ownership, portable workspace migration, dependency cache attachment and startup preflight corrections are retained.



- Fixed portable first-start self-lock using a strict parent-supervisor match: live PID, exact package root, allowed runner path and per-run owner token.
- Added full STOP: durable markers in current and discovered prior roots, DVP-owned scheduled-task stop/disable, graceful wait, verified process-tree force-stop, lock-release verification, ephemeral local runtime lock cleanup, abandoned frontend staging cleanup and stale owner metadata cleanup.
- Preserved the database, projects, batches, source videos, exports, persistent queues, models, datasets, npm/pip caches, secrets and backups; distributed/domain leases are not indiscriminately deleted.
- Fixed Windows `cmd.exe /c mklink` quoting and added verified local-copy fallback for frontend `node_modules`; restore the prior active dependency tree if both attach methods fail and prune old duplicate backups after success.
- Added a pinned npm install-script approval for `esbuild@0.25.12` and validation of the platform binary.
- Added a dedicated dependency-cache attachment diagnostic and post-registration validation of Task Scheduler runner path plus `WorkingDirectory`.
- Preserved Patch44 autonomous video-only operation and all prior Dataset Manager, Telegram, Multi-PC, AI, Trimmer, Compiler, Downloader and batch capabilities.

---

## Patch43 HF23 retained history

- Fixed portable migration diagnostics for Windows `managed-owner.lock` sharing violations; reports old supervisor PID/root and exact lock path when owner metadata is available.
- Added fail-closed `blocked_portable_migration` startup state with a 30-second recheck instead of escalating retry backoff for operator handover conditions. Startup resumes automatically after the old release releases its lock.
- Kept safety guarantees: no forced process termination, no manual lock deletion, no old data deletion before verified archive.
- Excluded COCO annotations-only from the `all_safe` install profile; automatic COCO download disabled to avoid a nonessential CDN hostname/certificate failure. TLS verification remains enabled.
- Replaced external social-publishing UI/API with Telegram Group file delivery only.
- Added group-only Telegram `sendDocument`, resumable job history, 40 MiB ordered parts for large files, 1 GiB maximum, and operator confirmation.
- Preserved Dataset Manager, dataset download/resume, manual upload, training gates, Multi-PC coordinator/shadow/fencing, Telegram alert/outbox and reports.

## Validation note

- 140 targeted backend regression tests passed.
- Python syntax compilation passed.
- 38/40 frontend preflight contracts passed; two dependency-based checks were blocked because TypeScript/PostCSS were not installed. `npm ci` timed out, so Vite production build was not completed.
- Windows migration, Task Scheduler, DPAPI and live Telegram group delivery remain target-PC acceptance tests.


## Rev135.76.8 Patch44 — Autonomous Video-Only Mode

- Added an additive video-only autonomy profile: no GPS, flight telemetry, operator ROI, or operator metric calibration is required for visual analysis.
- Added conservative metadata-only scene hints; YouTube title/description are not treated as verified scene ground truth.
- Updated transport architecture inventory to describe full-frame fallback when no saved road reference exists.
- Preserved existing manual road references, metric calibration, detector registry, runtime providers, training and batch features.
- Metric speed and queue length remain unavailable unless a valid scale/geometry reference exists; video-only queue output is relative visible image-space evidence.


## Patch46 HF26 — portable migration unblock + preflight STOP contract

- Treat an empty package-local data scaffold (directories only, no files) as a fresh portable workspace; non-empty operational data still requires a valid database and remains fail-closed.
- Byte-verified corrupt legacy `ai_drone_trimmer.db` files are retained in the dated backup archive and explicitly quarantined; they are never restored as the active operational database. Other data and cache restore rules remain unchanged.
- Corrected the Rev135.23 STOP contract test to assert the actual shared `Stop-DvpOwnedTask` helper path. The helper stops and disables only a task whose action is verified as DVP-owned; no broad task deletion or unrelated process kill is introduced.
- Added regression coverage for corrupt legacy DB quarantine and empty package scaffolds.

## Patch48 HF28 — CMD download progress and preflight hardening

- Added a dependency-free tqdm-style CMD progress renderer for foreground AI/model/framework/dataset downloads, including redirected source URL, exact destination path, percentage, transferred/total bytes, elapsed time, ETA and throughput.
- Resumable UAIP artifact downloads now display live byte progress while retaining `.part`, ETag/Range resume, SHA-256/MD5 verification, atomic promotion and resource/STOP deferral behavior.
- pip installs explicitly enable progress bars and installer output is streamed to the foreground CMD and durable UAIP log instead of being hidden until completion.
- PyTorch/TorchVision CPU wheel installation and the official MobileNetV3 checkpoint probe stream their native pip/tqdm progress; Ollama model pulls stream layer progress.
- Dataset Manager HTTP downloads show source/destination and live progress; Google Drive downloads retain gdown's native progress output.
- Added regression coverage for CMD progress formatting, signed-URL redaction, source/destination display, direct downloads and installer output forwarding.
- Strengthened frontend preflight to recheck synchronized recovery/build identity and explicit STOP ownership/legacy wake-task handling before Vite runs.
- Patch47 PostgreSQL, historical pagination, critical-node, live archive retry and queue-recovery fixes are retained unchanged.
