import fs from 'node:fs';
import assert from 'node:assert/strict';

const review = fs.readFileSync(new URL('./src/trimmer/pages/Review.jsx', import.meta.url), 'utf8');
const api = fs.readFileSync(new URL('./src/trimmer/services/api.js', import.meta.url), 'utf8');
const player = fs.readFileSync(new URL('./src/trimmer/components/VideoPlayer.jsx', import.meta.url), 'utf8');
const routes = fs.readFileSync(new URL('../backend/app/api/routes_batch.py', import.meta.url), 'utf8');
const timeline = fs.readFileSync(new URL('../backend/app/services/timeline_service.py', import.meta.url), 'utf8');

assert.match(review, /includeDeleted:\s*true/, 'Review must load soft-rejected candidates for restore');
assert.match(review, /✓ Pilih AI/, 'Each eligible candidate needs an explicit AI approval action');
assert.match(review, /Tolak AI/, 'Each active candidate needs an explicit reject action');
assert.match(review, /Pulihkan/, 'Rejected candidates need a restore action');
assert.match(review, /Detail skor, overlay & bukti audit/, 'Score and audit evidence must be inspectable');
assert.match(review, /retry-selection/, 'Operator-approved candidates can be re-evaluated by AI Editorial');
assert.match(api, /approveCandidate/);
assert.match(api, /rejectCandidate/);
assert.match(api, /restoreCandidate/);
assert.match(player, /showDetectionOverlay = true/);
assert.match(routes, /@router\.post\("\/candidates\/{candidate_id}\/approve"\)/);
assert.match(routes, /@router\.post\("\/candidates\/{candidate_id}\/restore"\)/);
assert.match(timeline, /def operator_approval_status\(/);
assert.match(timeline, /def restore_candidate\(/);
assert.match(timeline, /def approve_candidate\(/);
console.log('Rev135.77 review decision controls: OK');
