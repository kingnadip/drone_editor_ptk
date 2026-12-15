import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const read = (relative) => fs.readFileSync(path.join(root, relative), 'utf8');
const main = read('backend/app/main.py');
const bootstrap = main.slice(main.indexOf('def bootstrap()'), main.indexOf('# Non-critical initialization'));
const uiSnapshot = read('backend/app/services/monitoring_ui_snapshot.py');
const daily = read('backend/app/services/daily_monitoring.py');
const strategy = read('backend/app/services/strategy_postgres.py');
const aiQueue = read('backend/app/services/ai_analysis_queue.py');
const calendar = read('backend/app/core/calendar_bounds.py');
const routes = read('backend/app/api/routes_uaip_operations.py');
const sourceRoutes = read('backend/app/api/routes_sources.py');
const downloaderRoutes = read('backend/app/downloader/router.py');
const strategyUi = read('frontend/public/sources-static/sources-dashboard.js');
const menu = read('frontend/src/menu/main.js');
const home = read('frontend/src/menu/HomeDashboard.jsx');
const analysis = read('frontend/src/analysis/App.jsx');
const runner = read('scripts/ops/run_backend_managed.ps1');
const managedRunner = read('scripts/ops/run_managed.ps1');
const taskInstaller = read('scripts/ops/install_24_7.ps1');
const startup = read('scripts/ops/startup.py');

// The ASGI listener waits only for storage validation and schema-critical DB init.
assert.match(bootstrap, /storage_integrity\.preflight/);
assert.match(bootstrap, /db\.init_db\(\)/);
for (const expensive of ['ensure_persistent_node_registry', 'synchronize_catalog', 'normalize_existing_project_names', 'recover_on_startup', 'hardware_service.detect']) {
  assert.ok(!bootstrap.includes(expensive), `blocking bootstrap still contains ${expensive}`);
}
for (const task of ['persistent_node_registry', 'uaip_catalogs', 'strategy_postgres', 'monitoring_ui_auto_refresh', 'legacy_workers']) {
  assert.ok(main.includes(`"${task}"`), `post-listener startup task missing ${task}`);
}

// Server-side date limits are authoritative, not merely HTML date-picker hints.
assert.match(calendar, /MIN_YEAR = 2000/);
assert.match(calendar, /MAX_YEAR = 2050/);
assert.match(daily, /validate_calendar_year\(year\)/);
assert.match(uiSnapshot, /validate_calendar_date\(raw_day/);
assert.match(routes, /bound_render_date/);
assert.match(routes, /bound_comparison_date/);
assert.match(sourceRoutes, /validate_calendar_date\(value, label='Tanggal sumber'\)/);
assert.match(downloaderRoutes, /validate_calendar_date\(value, label='Tanggal video'\)/);
assert.match(strategyUi, /Number\(y\)<2000\|\|Number\(y\)>2050/);

// Snapshot refresh continues without a browser; selected dates use bounded single-flight.
assert.match(uiSnapshot, /_AUTO_REFRESH_INTERVAL = 15\.0/);
assert.match(uiSnapshot, /def start_worker\(\)/);
assert.match(uiSnapshot, /def stop_worker\(/);
assert.match(uiSnapshot, /_MAX_INFLIGHT = 2/);
assert.match(daily, /_DAILY_PROJECTION_MAX_ACTIVE=2/);
assert.match(daily, /daily_snapshot\(today.year,today.month,today.day\)/);

// PostgreSQL is a read-only, bounded background poller; AI library walks are async.
assert.match(strategy, /MAX_PAGES_PER_SYNC=2/);
assert.match(strategy, /statement_timeout=8000/);
assert.match(strategy, /lock_timeout=2000/);
assert.match(aiQueue, /discovery = request_discovery\(\)/);
assert.doesNotMatch(aiQueue.slice(aiQueue.indexOf('def start_worker()'), aiQueue.indexOf('def stop_worker(')), /summary = discover_library\(\)/);
assert.match(runner, /DRONE_VIDEO_ANALYSIS_WORKERS = '3'/);
assert.match(startup, /DRONE_VIDEO_ANALYSIS_WORKERS", "3"/);
assert.match(managedRunner, /Microsoft\.Win32\.SystemEvents/);
assert.match(managedRunner, /SessionSwitchReason\]::SessionUnlock/);
assert.match(managedRunner, /Win32_SessionChangeEvent/);
assert.match(managedRunner, /remove_SessionSwitch/);
assert.match(taskInstaller, /SessionUnlock/);

// Foreground refresh is single-registration and never triggered on transition to hidden.
assert.match(menu, /if \(document\.hidden \|\| Date\.now\(\) - lastForegroundRefreshAt/);
assert.match(home, /if \(!document\.hidden\) refreshVisible\(true\)/);
assert.match(analysis, /if \(!document\.hidden\) void load\(\)/);
for (const [label, source] of [['menu', menu], ['home', home], ['analysis', analysis]]) {
  for (const event of ['focus', 'pageshow', 'online']) {
    const count = (source.match(new RegExp(`addEventListener\\(['"]${event}['"]\\s*,`, 'g')) || []).length;
    assert.equal(count, 1, `${label} should register ${event} exactly once`);
  }
}

console.log('[Rev135.75] PASS — quick ASGI bootstrap, server-side date bounds, independent snapshot refresh, bounded PostgreSQL/AI work, and single foreground refresh listeners.');
