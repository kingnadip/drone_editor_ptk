import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import assert from 'node:assert/strict';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const read = (name) => fs.readFileSync(path.join(root, name), 'utf8');
const polling = read('frontend/src/trimmer/hooks/useApi.js');
const operations = read('frontend/src/trimmer/pages/Operations.jsx');
const dashboard = read('frontend/src/trimmer/pages/Dashboard.jsx');
const batches = read('frontend/src/trimmer/pages/Batches.jsx');
const analysis = read('frontend/src/analysis/App.jsx');
const intelligence = read('frontend/src/trimmer/pages/Intelligence.jsx');
const review = read('frontend/src/trimmer/pages/Review.jsx');
const briefing = read('frontend/src/shared/BriefingStudio.jsx');
const worker = read('backend/app/workers/batch_worker.py');
const resources = read('backend/app/core/uaip/resources.py');

assert.match(polling, /document\.hidden/);
for (const event of ['visibilitychange', 'focus', 'pageshow', 'online']) {
  assert.ok(polling.includes(`addEventListener('${event}'`) || polling.includes(`addEventListener("${event}"`), `usePolling must refresh on ${event}`);
}
assert.match(operations, /usePolling\(refresh, 60000/);
assert.match(operations, /Pembaruan otomatis · 5 menit/);
assert.match(operations, /physical_cpu_cores|CPU fisik\/logis/);
assert.match(dashboard, /usePolling\(reload, 30000/);
assert.match(batches, /usePolling\(queue\.reload, 60000/);
assert.match(analysis, /}, 30000\)/);
assert.match(analysis, /window\.addEventListener\('pageshow', onRestore\)/);
assert.match(intelligence, /pollRef\.current = setInterval\(\(\) => \{ void poll\(\); \}, 3000\)/);
assert.doesNotMatch(intelligence, /setInterval\(\(\) => \{ if \(!document\.hidden\)/, 'background polling must continue while another app is foregrounded or the tab is hidden');
assert.match(review, /hasPendingItems \|\| batchActive \? 5000 : 60000/);
assert.match(review, /isBusy \? 5000 : 60000/);
assert.match(briefing, /usePolling\(/);
assert.doesNotMatch(briefing, /setInterval|300000/);
assert.match(briefing, /usePolling\(/); // Shared hook owns focus/visibility/online refresh lifecycle.
assert.match(worker, /global_limit = _effective_worker_limit\(resource_capacity, 3, requested_global\)/);
assert.match(worker, /active_node_keys/);
assert.match(worker, /active_project_ids/);
assert.match(resources, /def _fallback_host_metrics\(/);
assert.match(resources, /GlobalMemoryStatusEx/);
assert.match(resources, /GetSystemTimes/);
console.log('HF8 foreground/background refresh, lock/restore UI behavior, three-lane queue and stdlib resource telemetry: PASS');
