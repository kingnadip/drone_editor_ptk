# Indeks traceability UAIP Rev133.10

Dihasilkan dari AST Python dan manifest JSON. Tidak mengimpor backend, tidak mengunduh data. Status adalah katalog, bukan hasil self-test PC. Rute dinamis/mount yang tidak berbentuk dekorator literal tidak termasuk.

Jumlah: 475 deklarasi route, 20 model, 18 dataset, 13 item provisioning.

## Route → handler → file

| Metode | Endpoint | Handler / baris | File |
|---|---|---|---|
| GET | /api/adobe/health | adobe_health:54 | backend/app/api/routes_adobe.py |
| POST | /api/adobe/heartbeat | plugin_heartbeat:70 | backend/app/api/routes_adobe.py |
| GET | /api/adobe/jobs/{job_id} | get_job_status:132 | backend/app/api/routes_adobe.py |
| POST | /api/adobe/jobs/{job_id}/status | update_job_status:99 | backend/app/api/routes_adobe.py |
| GET | /api/adobe/next | next_job:78 | backend/app/api/routes_adobe.py |
| GET | /api/ai/connectors | status:24 | backend/app/api/routes_ai_connectors.py |
| GET | /api/ai/connectors/models | list_local_vision_models:46 | backend/app/api/routes_ai_connectors.py |
| POST | /api/ai/connectors/repair | repair_connector:38 | backend/app/api/routes_ai_connectors.py |
| PUT | /api/ai/connectors/settings | update_settings:29 | backend/app/api/routes_ai_connectors.py |
| POST | /api/ai/connectors/test | test_connector:54 | backend/app/api/routes_ai_connectors.py |
| GET | /api/analysis/health | get_health:25 | backend/app/api/routes_ai_analysis.py |
| GET | /api/analysis/previews/{filename} | get_preview:58 | backend/app/api/routes_ai_analysis.py |
| GET | /api/analysis/queue | get_queue:42 | backend/app/api/routes_ai_analysis.py |
| GET | /api/analysis/reports/{key} | get_report:52 | backend/app/api/routes_ai_analysis.py |
| POST | /api/analysis/scan | scan_library:46 | backend/app/api/routes_ai_analysis.py |
| POST | /api/analysis/worker/start | start_analysis_worker:38 | backend/app/api/routes_ai_analysis.py |
| GET | /api/batches | list_batches:28 | backend/app/api/routes_batch.py |
| POST | /api/batches | create_batch:22 | backend/app/api/routes_batch.py |
| DELETE | /api/batches/{batch_id} | delete_batch:56 | backend/app/api/routes_batch.py |
| GET | /api/batches/{batch_id} | get_batch:46 | backend/app/api/routes_batch.py |
| PATCH | /api/batches/{batch_id} | update_batch:51 | backend/app/api/routes_batch.py |
| POST | /api/batches/{batch_id}/cancel | cancel_batch:108 | backend/app/api/routes_batch.py |
| POST | /api/batches/{batch_id}/export-all | export_all:169 | backend/app/api/routes_batch.py |
| GET | /api/batches/{batch_id}/final-videos | batch_finals:183 | backend/app/api/routes_batch.py |
| POST | /api/batches/{batch_id}/final-videos | build_finals:153 | backend/app/api/routes_batch.py |
| GET | /api/batches/{batch_id}/items | batch_items:118 | backend/app/api/routes_batch.py |
| POST | /api/batches/{batch_id}/mark-reviewed | mark_reviewed:113 | backend/app/api/routes_batch.py |
| POST | /api/batches/{batch_id}/pause | pause_batch:98 | backend/app/api/routes_batch.py |
| GET | /api/batches/{batch_id}/report | batch_report:123 | backend/app/api/routes_batch.py |
| POST | /api/batches/{batch_id}/resume | resume_batch:103 | backend/app/api/routes_batch.py |
| POST | /api/batches/{batch_id}/start | start_batch:93 | backend/app/api/routes_batch.py |
| POST | /api/batches/{batch_id}/verify-all | verify_all_batch:292 | backend/app/api/routes_batch.py |
| POST | /api/batches/{batch_id}/videos | upload_videos:128 | backend/app/api/routes_batch.py |
| POST | /api/batches/{batch_id}/videos/paths | add_paths:136 | backend/app/api/routes_batch.py |
| POST | /api/batches/{batch_id}/videos/reorder | reorder_videos:148 | backend/app/api/routes_batch.py |
| DELETE | /api/batches/{batch_id}/videos/{video_id} | remove_video:142 | backend/app/api/routes_batch.py |
| GET | /api/batches/{batch_id}/zip | batch_zip:68 | backend/app/api/routes_batch.py |
| GET | /api/batches/{batch_id}/zip/summary | batch_zip_summary:62 | backend/app/api/routes_batch.py |
| DELETE | /api/candidates/{candidate_id} | delete_candidate:279 | backend/app/api/routes_batch.py |
| PATCH | /api/candidates/{candidate_id} | update_candidate:251 | backend/app/api/routes_batch.py |
| POST | /api/candidates/{candidate_id}/approve | approve_candidate:256 | backend/app/api/routes_batch.py |
| POST | /api/candidates/{candidate_id}/reject | reject_candidate:268 | backend/app/api/routes_batch.py |
| POST | /api/candidates/{candidate_id}/reset | reset_candidate:274 | backend/app/api/routes_batch.py |
| POST | /api/candidates/{candidate_id}/restore | restore_candidate:262 | backend/app/api/routes_batch.py |
| GET | /api/compiler/assets | assets_list:273 | backend/app/compiler/router.py |
| POST | /api/compiler/assets/save | asset_save:295 | backend/app/compiler/router.py |
| GET | /api/compiler/assets/{asset_id}/file | asset_file:281 | backend/app/compiler/router.py |
| POST | /api/compiler/assets/{asset_id}/import | asset_import:289 | backend/app/compiler/router.py |
| GET | /api/compiler/cluster/digest | compiler_cluster_digest:690 | backend/app/compiler/router.py |
| GET | /api/compiler/layouts | layout_templates:345 | backend/app/compiler/router.py |
| POST | /api/compiler/layouts/custom | capture_layout:362 | backend/app/compiler/router.py |
| GET | /api/compiler/layouts/custom/{ident} | export_scene:351 | backend/app/compiler/router.py |
| POST | /api/compiler/layouts/import | import_scene:357 | backend/app/compiler/router.py |
| GET | /api/compiler/media | media_list:109 | backend/app/compiler/router.py |
| POST | /api/compiler/media/check | media_check:224 | backend/app/compiler/router.py |
| POST | /api/compiler/media/find | media_find:238 | backend/app/compiler/router.py |
| POST | /api/compiler/media/register | media_register:137 | backend/app/compiler/router.py |
| POST | /api/compiler/media/relink | media_relink:230 | backend/app/compiler/router.py |
| POST | /api/compiler/media/status | media_status:143 | backend/app/compiler/router.py |
| POST | /api/compiler/media/upload | media_upload:114 | backend/app/compiler/router.py |
| DELETE | /api/compiler/media/{mid} | media_forget:185 | backend/app/compiler/router.py |
| GET | /api/compiler/media/{mid} | media_get:149 | backend/app/compiler/router.py |
| GET | /api/compiler/media/{mid}/file | media_file:157 | backend/app/compiler/router.py |
| GET | /api/compiler/media/{mid}/thumb | media_thumb:169 | backend/app/compiler/router.py |
| GET | /api/compiler/media/{mid}/wave | media_wave:177 | backend/app/compiler/router.py |
| POST | /api/compiler/open-location | open_location:262 | backend/app/compiler/router.py |
| POST | /api/compiler/pick-file | pick_file:246 | backend/app/compiler/router.py |
| POST | /api/compiler/pick-folder | pick_folder:254 | backend/app/compiler/router.py |
| GET | /api/compiler/projects | projects:421 | backend/app/compiler/router.py |
| POST | /api/compiler/projects | project_new:434 | backend/app/compiler/router.py |
| POST | /api/compiler/projects/import | project_import:439 | backend/app/compiler/router.py |
| DELETE | /api/compiler/projects/{pid} | project_delete:484 | backend/app/compiler/router.py |
| GET | /api/compiler/projects/{pid} | project_get:447 | backend/app/compiler/router.py |
| PUT | /api/compiler/projects/{pid} | project_save:455 | backend/app/compiler/router.py |
| POST | /api/compiler/projects/{pid}/adjustment-layers | project_adjustment:656 | backend/app/compiler/router.py |
| DELETE | /api/compiler/projects/{pid}/adjustment-layers/{adjustment_id} | project_adjustment_delete:676 | backend/app/compiler/router.py |
| POST | /api/compiler/projects/{pid}/apply-layout | project_apply_layout:368 | backend/app/compiler/router.py |
| POST | /api/compiler/projects/{pid}/duplicate | project_duplicate:476 | backend/app/compiler/router.py |
| POST | /api/compiler/projects/{pid}/estimate | project_estimate:703 | backend/app/compiler/router.py |
| POST | /api/compiler/projects/{pid}/nest | project_nest:604 | backend/app/compiler/router.py |
| DELETE | /api/compiler/projects/{pid}/nest/{nested_id} | project_unnest:641 | backend/app/compiler/router.py |
| POST | /api/compiler/projects/{pid}/rename | project_rename:468 | backend/app/compiler/router.py |
| POST | /api/compiler/projects/{pid}/render | project_render:712 | backend/app/compiler/router.py |
| GET | /api/compiler/projects/{pid}/renders | project_renders:720 | backend/app/compiler/router.py |
| GET | /api/compiler/renders/{jid} | render_get:725 | backend/app/compiler/router.py |
| POST | /api/compiler/renders/{jid}/cancel | render_cancel:733 | backend/app/compiler/router.py |
| GET | /api/compiler/renders/{jid}/download | render_download:741 | backend/app/compiler/router.py |
| GET | /api/compiler/renders/{jid}/stream | render_stream:750 | backend/app/compiler/router.py |
| GET | /api/compiler/system | system:101 | backend/app/compiler/router.py |
| PATCH | /api/compiler/workspace/revision-requests/{request_id} | workspace_revision_update:588 | backend/app/compiler/router.py |
| GET | /api/compiler/workspace/templates | workspace_templates:504 | backend/app/compiler/router.py |
| POST | /api/compiler/workspace/templates | workspace_template_capture:518 | backend/app/compiler/router.py |
| POST | /api/compiler/workspace/templates/{template_id}/rollout | workspace_template_rollout:534 | backend/app/compiler/router.py |
| GET | /api/compiler/workspace/{pid} | workspace_get:508 | backend/app/compiler/router.py |
| POST | /api/compiler/workspace/{pid}/alternates | workspace_alternate:572 | backend/app/compiler/router.py |
| POST | /api/compiler/workspace/{pid}/protect | workspace_protect:593 | backend/app/compiler/router.py |
| POST | /api/compiler/workspace/{pid}/revision-requests | workspace_revision_add:582 | backend/app/compiler/router.py |
| POST | /api/compiler/workspace/{pid}/unprotect | workspace_unprotect:598 | backend/app/compiler/router.py |
| GET | /api/dashboard | dashboard:108 | backend/app/api/routes_core.py |
| POST | /api/dataset/export | export_dataset:467 | backend/app/api/routes_core.py |
| GET | /api/downloader/batches | list_batches:316 | backend/app/downloader/router.py |
| POST | /api/downloader/batches | create_batch:296 | backend/app/downloader/router.py |
| GET | /api/downloader/batches/{batch_id} | get_batch:457 | backend/app/downloader/router.py |
| POST | /api/downloader/batches/{batch_id}/cancel | cancel_batch:464 | backend/app/downloader/router.py |
| POST | /api/downloader/batches/{batch_id}/jobs/{job_id}/cancel | cancel_job:479 | backend/app/downloader/router.py |
| POST | /api/downloader/batches/{batch_id}/jobs/{job_id}/retry | retry_job:486 | backend/app/downloader/router.py |
| POST | /api/downloader/batches/{batch_id}/retry | retry_batch:471 | backend/app/downloader/router.py |
| WEBSOCKET | /api/downloader/batches/{batch_id}/ws | batch_ws:494 | backend/app/downloader/router.py |
| DELETE | /api/downloader/files | permanently_delete_downloaded_files:376 | backend/app/downloader/router.py |
| GET | /api/downloader/files | list_downloaded_files:320 | backend/app/downloader/router.py |
| GET | /api/downloader/health | health:219 | backend/app/downloader/router.py |
| GET | /api/downloader/local/folders | local_folders:256 | backend/app/downloader/router.py |
| POST | /api/downloader/local/folders | local_create_folder:263 | backend/app/downloader/router.py |
| POST | /api/downloader/local/open | local_open:287 | backend/app/downloader/router.py |
| POST | /api/downloader/local/pick | local_pick:278 | backend/app/downloader/router.py |
| GET | /api/downloader/local/roots | local_roots:251 | backend/app/downloader/router.py |
| POST | /api/downloader/local/validate | local_validate:270 | backend/app/downloader/router.py |
| POST | /api/downloader/naming/preview | naming_preview:238 | backend/app/downloader/router.py |
| POST | /api/downloader/parse | parse:234 | backend/app/downloader/router.py |
| GET | /api/downloader/validate-url | validate_url:245 | backend/app/downloader/router.py |
| GET | /api/editorial/plans | plans:127 | backend/app/api/routes_editorial.py |
| POST | /api/editorial/plans | create_plan:132 | backend/app/api/routes_editorial.py |
| GET | /api/editorial/plans/{plan_id} | plan:137 | backend/app/api/routes_editorial.py |
| POST | /api/editorial/plans/{plan_id}/compiler-project | compiler_project:156 | backend/app/api/routes_editorial.py |
| GET | /api/editorial/plans/{plan_id}/download | automatic_render_download:142 | backend/app/api/routes_editorial.py |
| GET | /api/editorial/plans/{plan_id}/otio | export_otio:161 | backend/app/api/routes_editorial.py |
| POST | /api/editorial/plans/{plan_id}/quality-check | quality_check:167 | backend/app/api/routes_editorial.py |
| POST | /api/editorial/plans/{plan_id}/selection | plan_selection:151 | backend/app/api/routes_editorial.py |
| GET | /api/editorial/presets | presets:67 | backend/app/api/routes_editorial.py |
| GET | /api/editorial/templates | templates:112 | backend/app/api/routes_editorial.py |
| POST | /api/editorial/templates/{kind} | save_template:117 | backend/app/api/routes_editorial.py |
| DELETE | /api/editorial/templates/{kind}/{template_id} | remove_template:122 | backend/app/api/routes_editorial.py |
| GET | /api/editorial/videos | videos:72 | backend/app/api/routes_editorial.py |
| GET | /api/editorial/videos/{video_id}/auto-status | automatic_status:82 | backend/app/api/routes_editorial.py |
| GET | /api/editorial/videos/{video_id}/evidence | evidence:77 | backend/app/api/routes_editorial.py |
| POST | /api/editorial/videos/{video_id}/retry-selection | retry_automatic_selection:87 | backend/app/api/routes_editorial.py |
| POST | /api/editorial/videos/{video_id}/trimmer-export | direct_trimmer_export:93 | backend/app/api/routes_editorial.py |
| GET | /api/editorial/videos/{video_id}/trimmer-export-status | direct_trimmer_export_status:103 | backend/app/api/routes_editorial.py |
| GET | /api/enhancement/previews/{preview_id}/{kind} | stream_preview:30 | backend/app/api/routes_enhancement.py |
| POST | /api/enhancement/videos/{video_id}/preview | create_preview:20 | backend/app/api/routes_enhancement.py |
| POST | /api/enhancement/videos/{video_id}/selection | select_preview:39 | backend/app/api/routes_enhancement.py |
| GET | /api/exports | list_exports:128 | backend/app/api/routes_final.py |
| GET | /api/exports/{export_id} | get_export:137 | backend/app/api/routes_final.py |
| GET | /api/exports/{export_id}/download | download_export:146 | backend/app/api/routes_final.py |
| GET | /api/exports/{export_id}/stream | stream_export:162 | backend/app/api/routes_final.py |
| GET | /api/final-videos | list_finals:27 | backend/app/api/routes_final.py |
| POST | /api/final-videos | create_final:19 | backend/app/api/routes_final.py |
| GET | /api/final-videos/{final_video_id} | get_final:32 | backend/app/api/routes_final.py |
| PATCH | /api/final-videos/{final_video_id} | update_final:37 | backend/app/api/routes_final.py |
| POST | /api/final-videos/{final_video_id}/allocations | allocations:91 | backend/app/api/routes_final.py |
| POST | /api/final-videos/{final_video_id}/export | export:96 | backend/app/api/routes_final.py |
| GET | /api/final-videos/{final_video_id}/export-info | export_info:105 | backend/app/api/routes_final.py |
| GET | /api/final-videos/{final_video_id}/metadata | final_metadata:42 | backend/app/api/routes_final.py |
| POST | /api/final-videos/{final_video_id}/preview | preview:113 | backend/app/api/routes_final.py |
| POST | /api/final-videos/{final_video_id}/reorder | reorder:86 | backend/app/api/routes_final.py |
| POST | /api/final-videos/{final_video_id}/segments | add_segment:56 | backend/app/api/routes_final.py |
| DELETE | /api/final-videos/{final_video_id}/segments/{segment_id} | delete_segment:68 | backend/app/api/routes_final.py |
| PATCH | /api/final-videos/{final_video_id}/segments/{segment_id} | update_segment:62 | backend/app/api/routes_final.py |
| POST | /api/final-videos/{final_video_id}/segments/{segment_id}/replace | replace_segment:80 | backend/app/api/routes_final.py |
| POST | /api/final-videos/{final_video_id}/segments/{segment_id}/reset | reset_segment:74 | backend/app/api/routes_final.py |
| POST | /api/final-videos/{final_video_id}/select-segments | select_segments:51 | backend/app/api/routes_final.py |
| GET | /api/hardware | hardware:129 | backend/app/api/routes_core.py |
| GET | /api/health | health:30 | backend/app/api/routes_core.py |
| POST | /api/integration/batch-from-download | batch_from_download:59 | backend/app/api/routes_integration.py |
| POST | /api/integration/batches/{batch_id}/import | import_into_batch:52 | backend/app/api/routes_integration.py |
| GET | /api/integration/downloads | downloads:18 | backend/app/api/routes_integration.py |
| GET | /api/integration/downloads/{dl_batch_id} | download_batch:31 | backend/app/api/routes_integration.py |
| GET | /api/integration/folder | folder:36 | backend/app/api/routes_integration.py |
| GET | /api/integration/library | media_library:24 | backend/app/api/routes_integration.py |
| GET | /api/intelligence/ai-runtime | get_ai_runtime_status:106 | backend/app/api/routes_intelligence.py |
| POST | /api/intelligence/ai-runtime/prepare | prepare_ai_runtime:117 | backend/app/api/routes_intelligence.py |
| POST | /api/intelligence/ai-runtime/prepare-yolox-evaluation | prepare_yolox_evaluation_runtime:123 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/calibrations | list_calibrations:232 | backend/app/api/routes_intelligence.py |
| POST | /api/intelligence/calibrations | save_calibration:237 | backend/app/api/routes_intelligence.py |
| DELETE | /api/intelligence/calibrations/{node_key} | delete_calibration:256 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/calibrations/{node_key} | get_calibration:245 | backend/app/api/routes_intelligence.py |
| POST | /api/intelligence/duplicates/fingerprint-scan | scan_visual_duplicates:704 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/duplicates/preanalysis-review | get_preanalysis_duplicate_reviews:639 | backend/app/api/routes_intelligence.py |
| POST | /api/intelligence/duplicates/preanalysis-review/{review_id} | decide_preanalysis_duplicate_review:645 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/duplicates/queue | get_duplicate_queue:656 | backend/app/api/routes_intelligence.py |
| POST | /api/intelligence/duplicates/queue | enqueue_duplicate_library:662 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/duplicates/reports | list_duplicate_reports:669 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/duplicates/reports/{video_id} | get_duplicate_report:675 | backend/app/api/routes_intelligence.py |
| POST | /api/intelligence/duplicates/retry-failed | retry_failed_duplicate_scans:697 | backend/app/api/routes_intelligence.py |
| POST | /api/intelligence/duplicates/retry/{video_id} | retry_duplicate_video:687 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/duplicates/strategy-review | get_strategy_duplicate_reviews:618 | backend/app/api/routes_intelligence.py |
| POST | /api/intelligence/duplicates/strategy-review/{review_id} | decide_strategy_duplicate_review:624 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/health | get_intelligence_health:93 | backend/app/api/routes_intelligence.py |
| POST | /api/intelligence/metadata/compare | compare_metadata:184 | backend/app/api/routes_intelligence.py |
| POST | /api/intelligence/metadata/normalize | normalize_metadata:176 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/metadata/queue | get_monitoring_metadata_queue:588 | backend/app/api/routes_intelligence.py |
| POST | /api/intelligence/metadata/queue | enqueue_monitoring_metadata_library:594 | backend/app/api/routes_intelligence.py |
| POST | /api/intelligence/metadata/retry-failed | retry_failed_monitoring_metadata:611 | backend/app/api/routes_intelligence.py |
| POST | /api/intelligence/metadata/retry/{video_id} | retry_monitoring_metadata_video:601 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/road-references | list_road_references:196 | backend/app/api/routes_intelligence.py |
| POST | /api/intelligence/road-references | create_road_reference:202 | backend/app/api/routes_intelligence.py |
| DELETE | /api/intelligence/road-references/{node_key}/{scene_key} | delete_road_reference:223 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/road-references/{node_key}/{scene_key} | get_road_reference:211 | backend/app/api/routes_intelligence.py |
| POST | /api/intelligence/traffic/analyze | submit_traffic_analysis:434 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/traffic/autonomous/{job_id}/{kind} | autonomous_transport_export:482 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/traffic/jobs/{job_id} | get_traffic_job:558 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/traffic/jobs/{job_id}/export.xlsx | export_traffic_report:734 | backend/app/api/routes_intelligence.py |
| POST | /api/intelligence/traffic/jobs/{job_id}/feedback | save_traffic_feedback:718 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/traffic/jobs/{job_id}/report | get_traffic_job_report:550 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/traffic/jobs/{job_id}/snapshots/{filename} | get_traffic_snapshot:580 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/traffic/jobs/{job_id}/status | get_traffic_job_status:542 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/traffic/reports | list_traffic_reports:495 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/traffic/sessions | list_traffic_sessions:500 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/traffic/sessions/{job_id}/events | get_traffic_events:528 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/traffic/sessions/{job_id}/windows | get_traffic_windows:522 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/transport/architecture | get_transport_architecture:189 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/videos | list_intelligence_videos:267 | backend/app/api/routes_intelligence.py |
| GET | /api/intelligence/videos/{video_id}/frame | get_intelligence_video_frame:395 | backend/app/api/routes_intelligence.py |
| GET | /api/live | liveness:567 | backend/app/main.py |
| POST | /api/location-groups | create_group:310 | backend/app/api/routes_batch.py |
| DELETE | /api/location-groups/{group_id} | delete_group:341 | backend/app/api/routes_batch.py |
| GET | /api/location-groups/{group_id} | get_group:316 | backend/app/api/routes_batch.py |
| PATCH | /api/location-groups/{group_id} | update_group:321 | backend/app/api/routes_batch.py |
| GET | /api/meta | meta:57 | backend/app/api/routes_core.py |
| GET | /api/models | models:182 | backend/app/api/routes_core.py |
| POST | /api/models | add_model:438 | backend/app/api/routes_core.py |
| POST | /api/models/detector/retry | retry_detector_models:280 | backend/app/api/routes_core.py |
| POST | /api/models/install-default | install_default_onnx:360 | backend/app/api/routes_core.py |
| POST | /api/models/pretrained/retry-install | retry_pretrained_install:269 | backend/app/api/routes_core.py |
| GET | /api/models/temporal-video | temporal_video_models:291 | backend/app/api/routes_core.py |
| POST | /api/models/temporal-video/retry | retry_temporal_video_models:299 | backend/app/api/routes_core.py |
| POST | /api/models/upload | upload_onnx_model:306 | backend/app/api/routes_core.py |
| PATCH | /api/models/{model_id} | update_model:451 | backend/app/api/routes_core.py |
| POST | /api/open-folder | open_folder:482 | backend/app/api/routes_core.py |
| GET | /api/projects | list_projects:91 | backend/app/api/routes_core.py |
| POST | /api/projects | create_project:86 | backend/app/api/routes_core.py |
| DELETE | /api/projects/{project_id} | delete_project:75 | backend/app/api/routes_batch.py |
| GET | /api/projects/{project_id} | get_project:96 | backend/app/api/routes_core.py |
| PATCH | /api/projects/{project_id} | update_project:103 | backend/app/api/routes_core.py |
| GET | /api/projects/{project_id}/zip | project_zip:86 | backend/app/api/routes_batch.py |
| GET | /api/projects/{project_id}/zip/summary | project_zip_summary:81 | backend/app/api/routes_batch.py |
| GET | /api/settings | get_settings:136 | backend/app/api/routes_core.py |
| PATCH | /api/settings | update_settings:145 | backend/app/api/routes_core.py |
| GET | /api/sources | get_sources:1381 | backend/app/api/routes_sources.py |
| POST | /api/sources/cloud/import | start_cloud_source_import:7393 | backend/app/api/routes_sources.py |
| GET | /api/sources/cloud/jobs | list_cloud_source_jobs:7445 | backend/app/api/routes_sources.py |
| GET | /api/sources/cloud/jobs/{job_id} | get_cloud_source_job:7459 | backend/app/api/routes_sources.py |
| PUT | /api/sources/folder | save_folder:7172 | backend/app/api/routes_sources.py |
| PUT | /api/sources/institution | save_institution:7059 | backend/app/api/routes_sources.py |
| DELETE | /api/sources/institution/pending | clear_institution_pending:7161 | backend/app/api/routes_sources.py |
| GET | /api/sources/institution/pending | institution_pending:7156 | backend/app/api/routes_sources.py |
| POST | /api/sources/institution/poll | poll_institution:7125 | backend/app/api/routes_sources.py |
| POST | /api/sources/institution/test | test_institution:7119 | backend/app/api/routes_sources.py |
| GET | /api/sources/monitor/status | monitor_status:7167 | backend/app/api/routes_sources.py |
| GET | /api/sources/youtube/alerts | get_youtube_alerts:3887 | backend/app/api/routes_sources.py |
| POST | /api/sources/youtube/alerts/{alert_id}/ack | acknowledge_youtube_alert:3893 | backend/app/api/routes_sources.py |
| POST | /api/sources/youtube/channels | add_channel:6771 | backend/app/api/routes_sources.py |
| DELETE | /api/sources/youtube/channels/{channel_id} | remove_channel:6794 | backend/app/api/routes_sources.py |
| GET | /api/sources/youtube/decisions | list_youtube_video_decisions:4066 | backend/app/api/routes_sources.py |
| POST | /api/sources/youtube/discover | discover_youtube:1494 | backend/app/api/routes_sources.py |
| GET | /api/sources/youtube/health | youtube_connector_health:3853 | backend/app/api/routes_sources.py |
| POST | /api/sources/youtube/inspect | inspect_video:6903 | backend/app/api/routes_sources.py |
| PUT | /api/sources/youtube/key | set_youtube_key:6747 | backend/app/api/routes_sources.py |
| GET | /api/sources/youtube/manager/export | export_youtube_source_manager:6804 | backend/app/api/routes_sources.py |
| PUT | /api/sources/youtube/node-keywords | save_youtube_node_keywords:1399 | backend/app/api/routes_sources.py |
| POST | /api/sources/youtube/refresh | refresh_channels:6918 | backend/app/api/routes_sources.py |
| POST | /api/sources/youtube/report-intake | register_youtube_sources_from_report:4555 | backend/app/api/routes_sources.py |
| GET | /api/sources/youtube/report-video-jobs | list_youtube_report_video_jobs:4735 | backend/app/api/routes_sources.py |
| POST | /api/sources/youtube/report-video-jobs/{job_id}/authorize | authorize_one_shot_download:6682 | backend/app/api/routes_sources.py |
| POST | /api/sources/youtube/resolve-channel | resolve_youtube_channel:1485 | backend/app/api/routes_sources.py |
| PUT | /api/sources/youtube/settings | save_youtube_settings:6762 | backend/app/api/routes_sources.py |
| GET | /api/sources/youtube/sources | list_youtube_sources:4078 | backend/app/api/routes_sources.py |
| POST | /api/sources/youtube/sources | save_youtube_source:4819 | backend/app/api/routes_sources.py |
| POST | /api/sources/youtube/sources/import-list | import_youtube_source_list:5006 | backend/app/api/routes_sources.py |
| POST | /api/sources/youtube/sources/run-due | run_due_youtube_sources:6704 | backend/app/api/routes_sources.py |
| DELETE | /api/sources/youtube/sources/{source_id} | delete_youtube_source:5391 | backend/app/api/routes_sources.py |
| POST | /api/sources/youtube/sources/{source_id}/authorize-download | authorize_youtube_source_download:5281 | backend/app/api/routes_sources.py |
| PUT | /api/sources/youtube/sources/{source_id}/enabled | set_youtube_source_enabled:5325 | backend/app/api/routes_sources.py |
| POST | /api/sources/youtube/sources/{source_id}/identify | identify_youtube_source:5259 | backend/app/api/routes_sources.py |
| POST | /api/sources/youtube/sources/{source_id}/retry | retry_youtube_source:5345 | backend/app/api/routes_sources.py |
| POST | /api/sources/youtube/sources/{source_id}/run | run_youtube_source:6699 | backend/app/api/routes_sources.py |
| GET | /api/sources/youtube/summary | youtube_inventory_summary:3814 | backend/app/api/routes_sources.py |
| POST | /api/sources/youtube/test-key | test_youtube_key:6753 | backend/app/api/routes_sources.py |
| DELETE | /api/sources/youtube/videos | clear_youtube_metadata:6894 | backend/app/api/routes_sources.py |
| GET | /api/sources/youtube/videos/export | export_youtube_inventory:6844 | backend/app/api/routes_sources.py |
| POST | /api/storage/cleanup | cleanup:104 | backend/app/api/routes_storage.py |
| GET | /api/storage/cleanup-preview | cleanup_preview:79 | backend/app/api/routes_storage.py |
| POST | /api/system/batches/{batch_id}/retry-failed | retry_failed_batch:205 | backend/app/api/routes_system.py |
| GET | /api/system/diagnostics | diagnostics:26 | backend/app/api/routes_system.py |
| POST | /api/system/exports/{export_id}/retry | retry_export:215 | backend/app/api/routes_system.py |
| GET | /api/system/frontend-status | frontend_status:732 | backend/app/main.py |
| GET | /api/system/jobs | jobs:145 | backend/app/api/routes_system.py |
| GET | /api/system/operations-health | operations_health:228 | backend/app/api/routes_system.py |
| GET | /api/system/process-control | process_control_status:471 | backend/app/api/routes_system.py |
| POST | /api/system/process-control/{action} | process_control_action:532 | backend/app/api/routes_system.py |
| GET | /api/system/runtime-capabilities | runtime_capabilities:135 | backend/app/api/routes_system.py |
| GET | /api/system/storage-integrity | storage_integrity_status:464 | backend/app/api/routes_system.py |
| GET | /api/templates | templates:72 | backend/app/api/routes_core.py |
| GET | /api/templates/{code} | template:77 | backend/app/api/routes_core.py |
| GET | /api/training | training_summary:198 | backend/app/api/routes_training.py |
| GET | /api/training/annotation-workspace | annotation_workspace:2193 | backend/app/api/routes_training.py |
| GET | /api/training/annotations | list_annotations:2305 | backend/app/api/routes_training.py |
| POST | /api/training/annotations | save_annotation:2313 | backend/app/api/routes_training.py |
| POST | /api/training/annotations/auto-label | auto_label_frame:2236 | backend/app/api/routes_training.py |
| GET | /api/training/datasets/versions | list_dataset_versions:2354 | backend/app/api/routes_training.py |
| POST | /api/training/datasets/versions | create_dataset_version:2780 | backend/app/api/routes_training.py |
| POST | /api/training/datasets/versions/{version_id}/activate | activate_dataset_version:2822 | backend/app/api/routes_training.py |
| GET | /api/training/datasets/versions/{version_id}/export | export_dataset_version:2840 | backend/app/api/routes_training.py |
| POST | /api/training/datasets/versions/{version_id}/train-rtdetrv4 | start_rtdetrv4_training:3034 | backend/app/api/routes_training.py |
| POST | /api/training/datasets/versions/{version_id}/train-yolox | start_yolox_training:3272 | backend/app/api/routes_training.py |
| GET | /api/training/evaluation/runs | list_drone_evaluation_runs:2524 | backend/app/api/routes_training.py |
| POST | /api/training/evaluation/runs | start_drone_evaluation:2492 | backend/app/api/routes_training.py |
| GET | /api/training/evaluation/runs/{run_id} | get_drone_evaluation_run:2538 | backend/app/api/routes_training.py |
| POST | /api/training/evaluation/runs/{run_id}/set-baseline | set_drone_evaluation_baseline:2547 | backend/app/api/routes_training.py |
| POST | /api/training/examples | upload_example:215 | backend/app/api/routes_training.py |
| POST | /api/training/examples/from-platform | register_platform_output_reference:1979 | backend/app/api/routes_training.py |
| DELETE | /api/training/examples/{example_id} | delete_example:2037 | backend/app/api/routes_training.py |
| GET | /api/training/export | export_reference_dataset:3412 | backend/app/api/routes_training.py |
| POST | /api/training/external-datasets/{dataset_id}/{version}/train-rtdetrv4 | start_external_dataset_rtdetrv4_training:3139 | backend/app/api/routes_training.py |
| GET | /api/training/pipeline/status | training_pipeline_status:921 | backend/app/api/routes_training.py |
| GET | /api/training/reference-imports | list_reference_imports:1077 | backend/app/api/routes_training.py |
| POST | /api/training/reference-imports | create_reference_import:1086 | backend/app/api/routes_training.py |
| GET | /api/training/reference-imports/{job_id}/frames/{video_id}/{filename} | get_reference_import_frame:1190 | backend/app/api/routes_training.py |
| GET | /api/training/reference-imports/{job_id}/items | list_reference_import_items:1170 | backend/app/api/routes_training.py |
| POST | /api/training/reference-imports/{job_id}/items/{video_id}/review | review_reference_import_item:1205 | backend/app/api/routes_training.py |
| POST | /api/training/reference-imports/{job_id}/items/{video_id}/shot-quality-label | label_reference_for_shot_quality:1258 | backend/app/api/routes_training.py |
| POST | /api/training/reference-imports/{job_id}/retry | retry_reference_import:1146 | backend/app/api/routes_training.py |
| POST | /api/training/reindex | reindex_missing_features:2062 | backend/app/api/routes_training.py |
| GET | /api/training/rtdetrv4/training/status | rtdetrv4_training_status:3013 | backend/app/api/routes_training.py |
| GET | /api/training/shot-quality | shot_quality_summary:1425 | backend/app/api/routes_training.py |
| POST | /api/training/shot-quality/examples | upload_shot_quality_example:1462 | backend/app/api/routes_training.py |
| POST | /api/training/shot-quality/train | start_shot_quality_training:1957 | backend/app/api/routes_training.py |
| GET | /api/training/shot-quality/training/status | shot_quality_training_status:1907 | backend/app/api/routes_training.py |
| POST | /api/training/yolox/jobs/{job_id}/promote | promote_yolox_model:3356 | backend/app/api/routes_training.py |
| GET | /api/training/yolox/training/status | yolox_training_status:3244 | backend/app/api/routes_training.py |
| GET | /api/trimmer/queue-live | trimmer_queue_live:40 | backend/app/api/routes_batch.py |
| GET | /api/trimmer/queue-status | trimmer_queue_status:34 | backend/app/api/routes_batch.py |
| GET | /api/v2/artifacts | list_artifacts:246 | backend/app/api/routes_uaip.py |
| POST | /api/v2/artifacts/dependencies | add_artifact_dependency:270 | backend/app/api/routes_uaip.py |
| POST | /api/v2/artifacts/register | register_artifact:251 | backend/app/api/routes_uaip.py |
| GET | /api/v2/artifacts/{artifact_id}/dependencies | get_artifact_dependencies:280 | backend/app/api/routes_uaip.py |
| POST | /api/v2/bootstrap/ollama | launch_ollama_bootstrap:210 | backend/app/api/routes_uaip.py |
| GET | /api/v2/bootstrap/status | bootstrap_status:181 | backend/app/api/routes_uaip.py |
| GET | /api/v2/dataset-manager | status:51 | backend/app/api/routes_dataset_manager.py |
| GET | /api/v2/dataset-manager/catalog | dataset_download_catalog:156 | backend/app/api/routes_dataset_manager.py |
| POST | /api/v2/dataset-manager/catalog/{dataset_id}/download | dataset_download_start:174 | backend/app/api/routes_dataset_manager.py |
| GET | /api/v2/dataset-manager/datasets/{dataset_id}/{version} | dataset_detail:99 | backend/app/api/routes_dataset_manager.py |
| POST | /api/v2/dataset-manager/datasets/{dataset_id}/{version}/extract | dataset_extract:117 | backend/app/api/routes_dataset_manager.py |
| POST | /api/v2/dataset-manager/datasets/{dataset_id}/{version}/license | dataset_license:130 | backend/app/api/routes_dataset_manager.py |
| POST | /api/v2/dataset-manager/datasets/{dataset_id}/{version}/prepare | dataset_prepare:143 | backend/app/api/routes_dataset_manager.py |
| POST | /api/v2/dataset-manager/datasets/{dataset_id}/{version}/verify | dataset_verify:104 | backend/app/api/routes_dataset_manager.py |
| GET | /api/v2/dataset-manager/download-jobs | dataset_download_jobs:161 | backend/app/api/routes_dataset_manager.py |
| GET | /api/v2/dataset-manager/download-jobs/{job_id} | dataset_download_job:166 | backend/app/api/routes_dataset_manager.py |
| POST | /api/v2/dataset-manager/download-jobs/{job_id}/resume | dataset_download_resume:185 | backend/app/api/routes_dataset_manager.py |
| GET | /api/v2/dataset-manager/uploads | uploads:56 | backend/app/api/routes_dataset_manager.py |
| POST | /api/v2/dataset-manager/uploads/init | upload_init:61 | backend/app/api/routes_dataset_manager.py |
| GET | /api/v2/dataset-manager/uploads/{upload_id} | upload_status:67 | backend/app/api/routes_dataset_manager.py |
| PUT | /api/v2/dataset-manager/uploads/{upload_id}/chunks/{index} | upload_chunk:72 | backend/app/api/routes_dataset_manager.py |
| POST | /api/v2/dataset-manager/uploads/{upload_id}/complete | upload_complete:91 | backend/app/api/routes_dataset_manager.py |
| GET | /api/v2/datasets | list_datasets:234 | backend/app/api/routes_uaip.py |
| POST | /api/v2/datasets | add_dataset:238 | backend/app/api/routes_uaip.py |
| GET | /api/v2/jobs | list_jobs:140 | backend/app/api/routes_uaip.py |
| POST | /api/v2/jobs/artifact-integrity | create_artifact_audit_job:156 | backend/app/api/routes_uaip.py |
| POST | /api/v2/jobs/system-diagnostics | create_diagnostics_job:151 | backend/app/api/routes_uaip.py |
| GET | /api/v2/jobs/{job_id} | get_job:145 | backend/app/api/routes_uaip.py |
| POST | /api/v2/jobs/{job_id}/cancel | cancel_job:164 | backend/app/api/routes_uaip.py |
| POST | /api/v2/jobs/{job_id}/retry | retry_job:170 | backend/app/api/routes_uaip.py |
| GET | /api/v2/models | list_models:224 | backend/app/api/routes_uaip.py |
| GET | /api/v2/models/{model_id}/preflight | model_preflight:228 | backend/app/api/routes_uaip.py |
| GET | /api/v2/monitoring/daily | daily_monitoring:171 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/monitoring/daily/assets | daily_assets:372 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/monitoring/daily/assets/{asset_id} | daily_asset:377 | backend/app/api/routes_uaip_operations.py |
| POST | /api/v2/monitoring/daily/briefing-project | briefing_project:260 | backend/app/api/routes_uaip_operations.py |
| POST | /api/v2/monitoring/daily/comparison-project | comparison_project:219 | backend/app/api/routes_uaip_operations.py |
| POST | /api/v2/monitoring/daily/compiler-project | daily_compiler_project:198 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/monitoring/daily/official-statistics | daily_statistics:284 | backend/app/api/routes_uaip_operations.py |
| PUT | /api/v2/monitoring/daily/official-statistics | daily_statistics_save:290 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/monitoring/daily/output | daily_output:296 | backend/app/api/routes_uaip_operations.py |
| POST | /api/v2/monitoring/daily/preview | daily_preview:274 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/monitoring/daily/production-status | production_status:236 | backend/app/api/routes_uaip_operations.py |
| POST | /api/v2/monitoring/daily/protect-master | protect_master:327 | backend/app/api/routes_uaip_operations.py |
| POST | /api/v2/monitoring/daily/render | daily_render:192 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/monitoring/daily/schedule | daily_schedule:343 | backend/app/api/routes_uaip_operations.py |
| PUT | /api/v2/monitoring/daily/schedule | daily_schedule_save:348 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/monitoring/daily/source-options | source_options:228 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/monitoring/daily/template | daily_template:304 | backend/app/api/routes_uaip_operations.py |
| PUT | /api/v2/monitoring/daily/template | daily_template_save:310 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/monitoring/daily/templates | daily_templates:316 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/monitoring/daily/versions | daily_versions:321 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/monitoring/hourly | hourly_monitoring:79 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/monitoring/hourly-ui | hourly_ui:71 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/monitoring/hourly.csv | hourly_monitoring_csv:87 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/monitoring/registry | monitoring_registry:66 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/monitoring/telegram/status | telegram_status:107 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/multipc/catalog | catalog:79 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/configure | configure:228 | backend/app/api/routes_multipc.py |
| GET | /api/v2/multipc/coordinator | coordinator_status:53 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/coordinator/provision-shadow | coordinator_provision_shadow:58 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/import | ingest:238 | backend/app/api/routes_multipc.py |
| GET | /api/v2/multipc/maintenance-digest | maintenance_digest:290 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/manifest/assign | assign:219 | backend/app/api/routes_multipc.py |
| GET | /api/v2/multipc/manifest/draft | manifest_draft:68 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/manifest/draft | save_manifest_draft:73 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/manifest/new | new:211 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/manifest/progress-suggestion | progress_suggestion:244 | backend/app/api/routes_multipc.py |
| GET | /api/v2/multipc/nodes | node_registry:85 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/nodes/add | node_add:111 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/nodes/alias | node_alias:192 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/nodes/critical | node_critical:171 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/nodes/import | node_registry_import:203 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/nodes/priority | node_priority:121 | backend/app/api/routes_multipc.py |
| GET | /api/v2/multipc/registry | registry_status:285 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/registry/claim-transfer | registry_claim_transfer:341 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/registry/register-transfer | registry_register_transfer:331 | backend/app/api/routes_multipc.py |
| GET | /api/v2/multipc/replication | replication_status:351 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/replication | replication_config:356 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/snapshot | snapshot:233 | backend/app/api/routes_multipc.py |
| GET | /api/v2/multipc/status | status:50 | backend/app/api/routes_multipc.py |
| GET | /api/v2/multipc/summary | summary:65 | backend/app/api/routes_multipc.py |
| GET | /api/v2/multipc/transfers | transfer_list:253 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/transfers/cleanup | transfer_cleanup:277 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/transfers/restore | transfer_restore:268 | backend/app/api/routes_multipc.py |
| POST | /api/v2/multipc/transfers/stage | transfer_stage:259 | backend/app/api/routes_multipc.py |
| GET | /api/v2/ontology/transport | transport_ontology:287 | backend/app/api/routes_uaip.py |
| GET | /api/v2/operations/doctor | doctor:354 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/operations/hourly-production | hourly_production_status:33 | backend/app/api/routes_uaip_operations.py |
| PUT | /api/v2/operations/hourly-production | hourly_production_config:38 | backend/app/api/routes_uaip_operations.py |
| POST | /api/v2/operations/maintenance | maintenance:62 | backend/app/api/routes_uaip_operations.py |
| POST | /api/v2/operations/maintenance/cleanup | cleanup_scratch:448 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/operations/maintenance/policy | maintenance_policy_get:392 | backend/app/api/routes_uaip_operations.py |
| PUT | /api/v2/operations/maintenance/policy | maintenance_policy_put:397 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/operations/network | network_status:102 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/operations/reporting/status | reporting_status:403 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/operations/rolling-compilation | rolling_compilation_status:44 | backend/app/api/routes_uaip_operations.py |
| PUT | /api/v2/operations/rolling-compilation | rolling_compilation_config:49 | backend/app/api/routes_uaip_operations.py |
| POST | /api/v2/operations/rolling-compilation/run | rolling_compilation_run:55 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/operations/status | operation_status:11 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/operations/telegram | telegram_config_get:409 | backend/app/api/routes_uaip_operations.py |
| PUT | /api/v2/operations/telegram | telegram_config_put:415 | backend/app/api/routes_uaip_operations.py |
| POST | /api/v2/operations/telegram/diagnose | telegram_diagnose:452 | backend/app/api/routes_uaip_operations.py |
| POST | /api/v2/operations/telegram/disconnect | telegram_disconnect:434 | backend/app/api/routes_uaip_operations.py |
| POST | /api/v2/operations/telegram/test | telegram_test:441 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/operations/throughput | operation_throughput:28 | backend/app/api/routes_uaip_operations.py |
| GET | /api/v2/preferences/{namespace} | persistent_preferences_get:468 | backend/app/api/routes_uaip_operations.py |
| PUT | /api/v2/preferences/{namespace} | persistent_preferences_put:474 | backend/app/api/routes_uaip_operations.py |
| POST | /api/v2/provisioning/items/{item_id}/retry | retry_provisioning_item:125 | backend/app/api/routes_uaip.py |
| POST | /api/v2/provisioning/operator-setup | start_operator_provisioning:88 | backend/app/api/routes_uaip.py |
| GET | /api/v2/provisioning/profiles | provisioning_profiles:82 | backend/app/api/routes_uaip.py |
| POST | /api/v2/provisioning/start | start_provisioning:105 | backend/app/api/routes_uaip.py |
| GET | /api/v2/provisioning/status | provisioning_status:77 | backend/app/api/routes_uaip.py |
| POST | /api/v2/reporting/bundle/hourly | hourly:14 | backend/app/api/routes_reporting.py |
| GET | /api/v2/reporting/bundle/status | status:20 | backend/app/api/routes_reporting.py |
| POST | /api/v2/reporting/bundle/{kind} | bundle:8 | backend/app/api/routes_reporting.py |
| GET | /api/v2/resources | resource_status:177 | backend/app/api/routes_uaip.py |
| GET | /api/v2/social/telegram/files | files:20 | backend/app/api/routes_social.py |
| GET | /api/v2/social/telegram/jobs | jobs:24 | backend/app/api/routes_social.py |
| POST | /api/v2/social/telegram/send | send:28 | backend/app/api/routes_social.py |
| GET | /api/v2/social/telegram/status | status:16 | backend/app/api/routes_social.py |
| POST | /api/v2/strategy/configure | configure:19 | backend/app/api/routes_strategy.py |
| POST | /api/v2/strategy/disconnect | disconnect:29 | backend/app/api/routes_strategy.py |
| POST | /api/v2/strategy/driver | driver:39 | backend/app/api/routes_strategy.py |
| GET | /api/v2/strategy/status | status:12 | backend/app/api/routes_strategy.py |
| POST | /api/v2/strategy/sync | sync:35 | backend/app/api/routes_strategy.py |
| POST | /api/v2/strategy/test | test:15 | backend/app/api/routes_strategy.py |
| GET | /api/v2/uaip/status | uaip_status:48 | backend/app/api/routes_uaip.py |
| GET | /api/v2/workflows | workflows:63 | backend/app/api/routes_uaip.py |
| GET | /api/videos/{video_id} | get_video:189 | backend/app/api/routes_batch.py |
| PATCH | /api/videos/{video_id} | update_video:194 | backend/app/api/routes_batch.py |
| POST | /api/videos/{video_id}/analyze | analyze_video:207 | backend/app/api/routes_batch.py |
| GET | /api/videos/{video_id}/candidates | candidates:216 | backend/app/api/routes_batch.py |
| POST | /api/videos/{video_id}/candidates | add_candidate:222 | backend/app/api/routes_batch.py |
| POST | /api/videos/{video_id}/reviewed | video_reviewed:199 | backend/app/api/routes_batch.py |
| GET | /api/videos/{video_id}/stream | stream_video:228 | backend/app/api/routes_batch.py |
| GET | /api/videos/{video_id}/thumbnail | video_thumbnail:237 | backend/app/api/routes_batch.py |
| POST | /api/videos/{video_id}/verify-all | verify_all_video:285 | backend/app/api/routes_batch.py |
| GET | /multi-pc/ | multipc_page:653 | backend/app/main.py |
| GET | /sources | sources_redirect:771 | backend/app/main.py |
| GET | /sources/ | sources_page:776 | backend/app/main.py |
| GET | /strategy/ | strategy_page:648 | backend/app/main.py |
| GET | /{full_path:path} | spa:785 | backend/app/main.py |

## Model registry (seluruh entri)

| ID / model | Fungsi | Runtime | Status deklaratif | Auto install | Lisensi kode / bobot |
|---|---|---|---|---|---|
| libre_rtdetrv4_s_coco / RT-DETRv4-S COCO (LibreYOLO ONNX) | preferred_general_object_detection | onnxruntime_cpu | catalogued | True | Apache-2.0 (RT-DETRv4 upstream) / Apache-2.0 (LibreYOLO model bundle) |
| opencv_zoo_yolox_s / YOLOX-S OpenCV Zoo COCO | fallback_general_object_detection | opencv_dnn | fallback_existing_or_bootstrap_managed | True | Apache-2.0 / Apache-2.0 (pinned OpenCV Zoo package notice; verify hash at install) |
| yolox_tiny / YOLOX-Tiny | low_resource_detection | onnx_or_opencv_dnn | catalogued | False | Apache-2.0 / checkpoint-specific review required |
| yolox_m_l / YOLOX-M/L | higher_compute_detection | onnx_or_pytorch | catalogued | False | Apache-2.0 / checkpoint-specific review required |
| yolo11 / YOLO11 | detection_obb_segmentation_training | training_tools_cpu_pytorch | provisioning_managed_agpl_candidate | True | AGPL-3.0 / AGPL-3.0 official YOLO11 pretrained asset |
| dfine_s / D-FINE-S COCO | detection_comparison | pytorch | catalogued | False | Apache-2.0 (repository; verify release) / COCO checkpoint terms require verification |
| rt_detr_r18 / RT-DETR-R18 | lightweight_transformer_detection | pytorch_or_onnx | catalogued | False | Apache-2.0 (repository; verify release) / verify exact checkpoint |
| pp_yoloe / PP-YOLOE | alternative_detection_runtime | paddle | catalogued | False | Apache-2.0 / verify exact checkpoint |
| groundingdino / GroundingDINO | open_vocabulary_detection_review | pytorch | catalogued_license_review | False | Apache-2.0 (repository) / unverified until exact release selected |
| pp_liteseg / PP-LiteSeg | lightweight_semantic_segmentation | paddle | catalogued | False | Apache-2.0 / verify exact checkpoint |
| bisenetv2 / BiSeNetV2 | lightweight_semantic_segmentation | pytorch | catalogued | False | repository-specific / verify exact checkpoint |
| mmsegmentation_mask2former / MMSegmentation / Mask2Former | advanced_semantic_instance_segmentation | pytorch | catalogued | False | Apache-2.0 (framework) / verify exact checkpoint |
| sam2 / SAM2 | prompted_video_instance_segmentation | pytorch | catalogued | False | Apache-2.0 / release-specific checkpoint verification required |
| s3d_kinetics400 / S3D Kinetics-400 | temporal_scene_context | pytorch | existing_optional_suite | False | BSD-3-Clause / dataset/upstream terms review required |
| swin3d_t / Swin3D-T | advanced_temporal_context | pytorch | existing_optional_suite | False | BSD-3-Clause / dataset/upstream terms review required |
| raft / RAFT | dense_optical_flow | pytorch | catalogued | False | BSD-3-Clause / verify official checkpoint and upstream training data |
| moondream_vision / Moondream Vision | local_vision_language_review | ollama | managed_by_bootstrap | True | Apache-2.0 model card (verify exact tag/digest) / verify exact pulled model digest |
| paddleocr / PaddleOCR / PP-OCR | local_ocr | paddle | provisioning_managed | True | Apache-2.0 (repository) / model-asset-specific notice must be retained and reviewed for redistribution |
| tesseract / Tesseract OCR | ocr_fallback | native | catalogued | False | Apache-2.0 / not_applicable |
| realesrgan / Real-ESRGAN | image_super_resolution_advisory | pytorch | catalogued | False | BSD-3-Clause (repository) / verify exact checkpoint |

## Dataset registry (seluruh entri)

| ID / nama | Versi | Status | Lisensi / batasan | Sumber |
|---|---|---|---|---|
| coco / COCO 2017 annotations (metadata only) | 2017 | manual_optional | Annotations: CC BY 4.0; images excluded from automatic download | https://cocodataset.org/#home |
| songdo_vision_2026_v2 / Songdo Vision v2 — 4K drone traffic vehicle detection | 2026-v2 | catalogued_open | CC BY 4.0 | https://zenodo.org/records/21728430 |
| au_air_ccby4 / AU-AIR — Multi-modal UAV Low-Altitude Traffic Surveillance | 2019 | catalogued_open | CC BY 4.0 | https://bozcani.github.io/auairdataset/ |
| mobdrone_ccby / MOBDrone — Drone-view Man Overboard Dataset | 1.0.0 | catalogued_open | CC BY 4.0 | https://zenodo.org/records/5996890 |
| m3ot_ccby4 / M3OT — Multi-Drone Multi-Modality Vehicle Tracking | 2025 | catalogued_open | CC BY 4.0 | https://figshare.com/articles/dataset/M3OT_A_Multi-Drone_Multi-Modality_dataset_for_Multi-Object_Tracking/28308887 |
| songdo_traffic_ccby4 / Songdo Traffic — Georeferenced Drone Vehicle Trajectories | 2025-v2 | catalogued_open | CC BY 4.0 | https://zenodo.org/records/17924857 |
| uavid_ncsa4 / UAVid — Urban UAV Semantic Segmentation | 2020 | catalogued_research_only | CC BY-NC-SA 4.0 | https://research.utwente.nl/en/datasets/uavid-dataset/ |
| midair_ncsa4 / Mid-Air — Multi-modal Low-Altitude Drone Flight Dataset | 2019 | catalogued_research_only | CC BY-NC-SA 4.0 | https://midair.ulg.ac.be/ |
| webuav3m_ncsa4 / WebUAV-3M — Large-Scale UAV Multi-Object Tracking | 2023 | catalogued_research_only | CC BY-NC-SA 4.0 | https://github.com/983632847/WebUAV-3M |
| okutama_action_nc / Okutama-Action — Aerial View Action Video Dataset | 2017 | catalogued_research_only | CC BY-NC-SA 3.0 | https://okutama-action.org/ |
| visdrone_release_rights_pending / VisDrone Benchmark — Aerial Detection/Tracking | 2019-2021 | manual_rights_review_required | Release-specific terms; commercial rights not established | https://aiskyeye.com/ |
| uavdt_rights_pending / UAVDT — UAV Benchmark for Vehicle Detection and Tracking | 2018 | manual_rights_review_required | CC BY 4.0 (Zenodo record 14575517) | https://zenodo.org/records/14575517 |
| uav123_rights_pending / UAV123 — UAV Single-Object Tracking Benchmark | 2016 | manual_rights_review_required | License terms not clearly stated on public benchmark page | https://www.robots.ox.ac.uk/~joao/cir/ |
| dronecrowd_research / DroneCrowd — ECCV2020 UAV Crowd Counting Challenge | eccv2020-challenge | manual_rights_review_required | Benchmark/research terms; confirm exact rights before production use | https://github.com/VisDrone/VisDrone-Dataset |
| dewil_rights_pending / DEWIL — Stabilized Drone Video Dataset | 2024-v1 | catalogued_open | CC BY 4.0 (Zenodo record 15736122) | https://zenodo.org/records/15736122 |
| dut_vtuav_rights_pending / DUT-VTUAV — Visible-Thermal UAV Tracking | 2022 | manual_rights_review_required | License requires author/source confirmation | https://zhang-pengyu.github.io/DUT-VTUAV/ |
| mini_drone_epfl_research / EPFL Mini-drone Video Dataset | 2015 | catalogued_research_only | EPFL research-purpose only; no commercial distribution | https://www.epfl.ch/labs/mmspg/downloads/mini-drone/ |
| songdo_traffic_sample_ccby4 / Songdo Traffic — one-day sample (2022-10-04) | 2025-v2-day-2022-10-04 | catalogued_open | CC BY 4.0 | https://zenodo.org/records/17924857 |

## Provisioning manifest

| Item | Jenis | Otomatis | Minimum RAM (GiB, jika ditentukan) | Runtime / paket |
|---|---|---|---|---|
| yolox_s_baseline / YOLOX-S OpenCV Zoo detector fallback | yolox_model | True | — | — |
| onnx_runtime_cpu / ONNX Runtime CPU and ONNX tooling | python_environment | True | 2.0 | onnxruntime==1.32.0, onnx>=1.16,<2 |
| rtdetrv4_s_primary / RT-DETRv4-S COCO primary ONNX checkpoint | rtdetrv4_model | True | 2.0 | — |
| openvino_cpu_runtime / OpenVINO CPU runtime for compatible Intel processors | python_environment | True | 3.0 | openvino>=2026,<2027 |
| classical_ml_runtime / Scikit-learn, XGBoost, LightGBM, CatBoost and columnar data | python_environment | True | 3.5 | scikit-learn>=1.6,<2, xgboost>=2.1,<4, lightgbm>=4.5,<5, catboost>=1.2,<2, polars>=1.20,<2, pyarrow>=19,<25 |
| torch_mobile_s3d / PyTorch CPU, TorchVision, MobileNetV3 and S3D | torch_suites | False | 3.5 | — |
| s3d_temporal_checkpoint / S3D Kinetics-400 temporal checkpoint (download-only cache) | torch_checkpoint | False | 3.0 | — |
| training_tools / Training, augmentation and Hugging Face local tooling | python_environment | False | 3.5 | transformers>=4.50,<5, huggingface_hub>=0.28,<2, safetensors>=0.4,<1, timm>=1,<2, kornia>=0.7,<1, albumentations>=1.4,<3, Pillow>=10,<13 |
| yolo11_runtime / YOLO11 isolated adapter runtime (shared local PyTorch) | python_environment | False | 3.5 | matplotlib>=3.8,<4, opencv-python>=4.10,<5, Pillow>=10,<13, PyYAML>=6,<7, requests>=2.31,<3, scipy>=1.13,<2, psutil>=5.9,<8, ultralytics-thop>=2.0.18,<3, numpy>=1.26,<3, polars>=1.20,<2, py-cpuinfo>=9,<10 |
| yolo11n_agpl / YOLO11n detector and public pretrained weights (AGPL-3.0) | yolo11_model | False | 4.0 | — |
| paddle_ocr_runtime / PaddlePaddle and PaddleOCR isolated runtime | python_environment | True | 4.5 | paddleocr==3.7.0 |
| ollama_moondream_vision / Ollama local runtime and Moondream vision model | ollama_model | True | 5.5 | — |
| coco_val2017_dataset / COCO 2017 public annotation metadata (images excluded) | coco_dataset | False | 1.0 | — |

Regenerasi: `python scripts/architecture/generate_traceability.py`. File JSON menyimpan metadata lengkap, termasuk URL sumber, lisensi, hash jika ada dan dependensi manifest.
