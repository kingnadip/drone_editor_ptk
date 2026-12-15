import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const read = (path) => readFileSync(new URL(path, import.meta.url), "utf8");
const batchModal = read("./src/trimmer/components/CreateBatchModal.jsx");
const settings = read("./src/trimmer/pages/Settings.jsx");
const operations = read("./src/trimmer/pages/Operations.jsx");
const worker = read("../backend/app/workers/batch_worker.py");
const resources = read("../backend/app/core/uaip/resources.py");
const scheduler = read("../backend/app/services/shared_ai/scheduler.py");

// Batch concurrency is intentionally one per project/batch. The global control
// exposes 1–3 simultaneous analyses across distinct nodes/projects.
assert.match(batchModal, /concurrency: 1/);
assert.match(batchModal, /maksimal satu video pada satu waktu/);
assert.doesNotMatch(batchModal, /Math\.min\(f\.concurrency, h\.max_concurrency/);
assert.match(settings, /global_trimmer_concurrency/);
assert.match(settings, /options=\{\[1, 2, 3\]/);
assert.match(settings, /adaptive_trimmer_concurrency/);
assert.match(operations, /api\.trimmerQueueStatus/);
assert.match(operations, /tc\.effective_limit/);
assert.match(worker, /ThreadPoolExecutor\(max_workers=3/);
assert.match(worker, /_effective_worker_limit\(capacity\(\)/);
assert.match(worker, /_get_worker_detector\(\)/);
assert.match(resources, /"max_trimmer_concurrency": max_ai_jobs/);
assert.match(scheduler, /_AdaptiveResourceGate/);
assert.match(scheduler, /max_workers=max\(1, min\(3, workers\)\)/);

console.log("[REV135.18-ADAPTIVE-CONCURRENCY] PASS — one analysis per batch and adaptive 1–3 global slots for distinct nodes/projects.");
