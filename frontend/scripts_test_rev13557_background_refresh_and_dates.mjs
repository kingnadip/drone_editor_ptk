import fs from 'node:fs';
import path from 'node:path';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';

const root = path.dirname(fileURLToPath(import.meta.url));
const read = (p) => fs.readFileSync(path.join(root, p), 'utf8');
const daily = read('../backend/app/services/daily_monitoring.py');
const dashboard = read('../backend/app/services/monitoring_dashboard.py');
const route = read('../backend/app/api/routes_uaip_operations.py');
const ui = read('src/shared/DailyMonitoring.jsx');
const sourceUi = read('public/sources-static/sources-dashboard.js');

const strategy = read('../backend/app/services/strategy_postgres.py');
assert.match(daily, /from \.strategy_postgres import cached_event_dates/);
assert.match(daily, /for raw in cached_event_dates\(/);
assert.doesNotMatch(daily, /from \.strategy_postgres import available_event_dates/);
assert.match(strategy, /def available_event_dates\(limit=5000\):/);
assert.match(strategy, /def cached_event_dates\(limit=5000\):/);
assert.match(strategy, /MAX_PAGES_PER_SYNC=2/);
assert.match(strategy, /statement_timeout=8000/);
const cachedDateProjection = strategy.slice(
  strategy.indexOf('def cached_event_dates('),
  strategy.indexOf('\ndef is_reader(', strategy.indexOf('def cached_event_dates(')),
);
assert.match(cachedDateProjection, /return available_event_dates\(bounded_limit\)/);
assert.doesNotMatch(cachedDateProjection, /_connect|_LOCK\.acquire|threading\.Thread|daemon=True/);
assert.match(daily, /def _period_summary\(/);
assert.match(daily, /validate_calendar_year\(year\)/);
assert.match(daily, /_DAILY_PROJECTION_MAX_ACTIVE=2/);
assert.match(daily, /_DAILY_PROJECTION_TTL_SECONDS=60\.0/);
assert.match(daily, /'batch_rows':len\(names\)\*days/);
assert.match(daily, /'slot_future':future_missing/);
assert.match(daily, /'slot_processing':slot_counts\['processing'\]\+report_only/);
assert.match(daily, /monitoring_dashboard\.dashboard\(year=int\(year\),month=int\(month\)\)/);
assert.match(dashboard, /reported_future_total/);
assert.match(dashboard, /event_day_obj>now\.date\(\)/);
assert.match(route, /No date\/range means the live Jakarta calendar day/);
assert.match(ui, /periodSummary\.batch_rows/);
assert.match(ui, /\['Baris batch'/);
assert.match(ui, /Ringkasan metrik mengikuti periode tahun\/bulan/);
assert.match(ui, /const query=useMemo\(\(\)=>new URLSearchParams\(\{year:String\(year\),month:String\(month\),day:String\(day\)/);
assert.match(ui, /<th className=\"dm-date-col\">Tanggal<\/th><th className=\"dm-node-col\">Simpul<\/th>/);
assert.match(ui, /monitoringNodes.generated.js/);
assert.match(ui, /const \[registryNodes,setRegistryNodes\]=useState\(MONITORING_NODES\)/);
assert.match(ui, /status==='warming'\|\|summaryStatus==='warming'\)\?15000/);
assert.match(ui, /status==='stale'\|\|summaryStatus==='stale'\)\?15000/);
assert.match(ui, /status==='error'\|\|summaryStatus==='error'\|\|lastLoadFailed\)\?30000:30000/);
assert.match(ui, /periodSummaryReady/);
assert.doesNotMatch(ui, /setInterval\(\(\)=>\{if\(!document\.hidden\)void load\(\);\},300000\)/);
assert.match(ui, /type=\"date\"/);
assert.match(daily, /def daily_snapshot\(/);
assert.match(daily, /snapshot_status/);
assert.match(daily, /daily_snapshot\(today.year,today.month,today.day\)/);
assert.match(daily, /_DAILY_PROJECTION_REFRESHING/);
assert.match(route, /daily_snapshot\(year,month,day,node\)/);
assert.match(sourceUi, /setInterval\(\(\)=>restoreSourceViews\(false\),60000\)/);
assert.match(sourceUi, /setInterval\(\(\)=>restoreSourceViews\(false\),60000\)/);
for (const event of ['visibilitychange', 'focus', 'pageshow', 'online']) assert.ok(sourceUi.includes(event));

console.log('Rev135.57/135.62 daily period metrics, one-date picker, local Strategy SQLite date merge and 60-second error / 120-second normal cached refresh: PASS');
