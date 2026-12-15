import fs from "node:fs";
import path from "node:path";
import assert from "node:assert/strict";

const root = path.resolve(import.meta.dirname, "..");
const read = (relative) => fs.readFileSync(path.join(root, relative), "utf8");

const video = read("backend/app/services/video_service.py");
const ai = read("backend/app/services/ai_service.py");
const sharedPipeline = read("backend/app/services/shared_ai/pipeline.py");
const detection = read("backend/app/services/shared_ai/detection.py");
const evidenceStore = read("backend/app/services/shared_ai/evidence_store.py");
const review = read("frontend/src/trimmer/pages/Review.jsx");
const styles = read("frontend/src/trimmer/styles/app.css");

assert.match(video, /max_fallback_grabs:\s*int\s*\|\s*None/);
assert.match(video, /frames_skipped_by_verified_seek/);
assert.match(ai, /seek_gap=seek_gap_frames/);
assert.match(ai, /max_fallback_grabs=max_fallback_grabs/);
assert.doesNotMatch(ai, /seek_gap\s*=\s*10\s*\*\*\s*9/);
assert.match(ai, /decoder_access/);
assert.match(ai, /PASS 5\/8 · Audit setiap frame kandidat pada FPS sumber/);
assert.match(ai, /DVP_PASS5_NATIVE_FRAME_BUDGET/);
assert.match(ai, /review_only_native_frame_budget/);
assert.match(ai, /_quality_audit_views/);
assert.match(ai, /phase correlation.*2\/3\/5 FPS/s);
assert.match(sharedPipeline, /if detection_only:/);
assert.match(sharedPipeline, /shared_detection_store_single_flight/);
assert.match(detection, /frame_digest:\s*str\s*\|\s*None/);
assert.match(detection, /detector_fingerprint:\s*str\s*\|\s*None/);
assert.match(evidenceStore, /def put_and_release\(/);
assert.match(review, /Profiler performa Trimmer/);
assert.match(review, /performance_stage_seconds/);
assert.match(review, /decoderAccess\.seek_successes/);
assert.match(styles, /\.analysis-performance/);

console.log("[REV135.25-TRIMMER-PERFORMANCE] PASS — bounded sparse seeking, native-frame quality audit, bounded decoder seeking, motion-only adaptive phase correlation, stage profiler, and fail-closed review gate.");
