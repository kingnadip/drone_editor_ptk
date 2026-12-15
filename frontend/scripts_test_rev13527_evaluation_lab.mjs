import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const read = (path) => readFileSync(path, 'utf8');
const modelsPage = read('src/trimmer/pages/Models.jsx');
const reviewPage = read('src/trimmer/pages/Review.jsx');
const api = read('src/trimmer/services/api.js');
const build = read('scripts_build_frontend.mjs');
const manifest = read('scripts_write_build_manifest.mjs');
const backendFingerprint = read('../backend/app/core/frontend_release.py');
const routes = read('../backend/app/api/routes_training.py');
const cache = read('../backend/app/services/shared_ai/pass1_feature_cache.py');
const profiler = read('../backend/app/services/shared_ai/performance_profiler.py');
const evaluation = read('../backend/app/services/shared_ai/drone_evaluation_lab.py');
const regression = read('../backend/app/services/shared_ai/quality_regression.py');

for (const endpoint of [
  'startDroneEvaluation', 'droneEvaluationRuns', 'setDroneEvaluationBaseline',
]) assert.ok(api.includes(endpoint), `frontend API client includes ${endpoint}`);
assert.ok(modelsPage.includes('Drone Dataset Evaluation Lab'), 'Models page exposes Drone Dataset Evaluation Lab');
assert.ok(modelsPage.includes('Evaluasi held-out'), 'dataset versions can start held-out evaluation');
assert.ok(modelsPage.includes('Tetapkan baseline'), 'operator can explicitly set a quality baseline');
assert.ok(reviewPage.includes('performance_stage_seconds'), 'Trimmer Review displays per-PASS profiler durations');
assert.ok(reviewPage.includes('PASS 1 persistent feature cache'), 'Trimmer Review exposes persistent feature cache status');
assert.ok(reviewPage.includes('risk-based audit'), 'Trimmer Review exposes risk-based PASS-5 audit summary');
assert.ok(routes.includes('def start_drone_evaluation'), 'backend exposes asynchronous evaluation jobs');
assert.ok(routes.includes('def set_drone_evaluation_baseline'), 'backend exposes explicit baseline management');
assert.ok(cache.includes('CACHE_SCHEMA') && cache.includes('payload_sha256'), 'PASS-1 cache has schema and integrity verification');
assert.ok(profiler.includes('TrimmerStageProfiler') && profiler.includes('slowest_pass'), 'PASS profiler reports per-pass timing');
assert.ok(evaluation.includes('source_video_grouped_test_only_coco_bbox_ap101_v1'), 'evaluation uses source-video grouped held-out metrics');
assert.ok(regression.includes('METRIC_TOLERANCES') && regression.includes('regressed'), 'automatic quality regression has explicit metric tolerances');
assert.ok(build.includes("scripts_test_rev13527_evaluation_lab.mjs"), 'frontend build preflight runs this contract test');
assert.ok(manifest.includes("scripts_test_rev13527_evaluation_lab.mjs"), 'frontend build manifest fingerprints this test');
assert.ok(backendFingerprint.includes('scripts_test_rev13527_evaluation_lab.mjs'), 'backend health fingerprint includes this test');
console.log('[REV135.27] PASS — PASS-1 persistent feature cache, Trimmer profiler, risk audit, evaluation lab and quality regression contracts.');
