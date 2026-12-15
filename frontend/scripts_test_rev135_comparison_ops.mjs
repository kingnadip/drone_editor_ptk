import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
const read=p=>readFileSync(new URL(p,import.meta.url),'utf8');
const daily=read('./src/shared/DailyMonitoring.jsx');const ops=read('./src/trimmer/pages/UAIPOperations.jsx');
for(const needle of ['/monitoring/daily/comparison-project','hour_a:','hour_b:','comparisonLayout','thumbnail_url','comparisonLink.slots_per_side'])assert.ok(daily.includes(needle),needle);
for(const needle of ['/operations/maintenance/policy','/operations/maintenance/cleanup','/operations/telegram/test','type="password"','setToken(\'\')','scratch_retention_days','planning_days'])assert.ok(ops.includes(needle),needle);
assert.ok(!ops.includes('localStorage.setItem(\'token\''));
console.log('PASS comparison and 24/7 maintenance source contracts');
