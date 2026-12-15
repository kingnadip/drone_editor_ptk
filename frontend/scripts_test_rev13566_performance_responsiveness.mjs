import fs from "node:fs";
import assert from "node:assert/strict";

const read = (path) => fs.readFileSync(new URL(path, import.meta.url), "utf8");
const app = read("./src/trimmer/App.jsx");
const hook = read("./src/trimmer/hooks/useApi.js");
const api = read("./src/trimmer/services/api.js");
const daily = read("./src/shared/DailyMonitoring.jsx");

assert.match(app, /addEventListener\('pointerdown'/);
assert.doesNotMatch(app, /prefetchCommon|requestIdleCallback\(prefetchCommon|setTimeout\(prefetchCommon/);
assert.match(app, /addEventListener\('pointerover'/);
assert.match(app, /addEventListener\('pointerdown'/);
assert.match(app, /addEventListener\('focusin'/);

assert.match(hook, /new AbortController\(\)/);
assert.match(hook, /fnRef\.current\(controller\.signal\)/);
assert.match(hook, /active\.controller\?\.abort\(\)/);
assert.match(api, /externalSignal\?\.aborted/);
assert.match(api, /aborted\.name = "AbortError"/);

assert.match(daily, /scheduleNext\(result\)/);
assert.match(daily, /status==='warming'\|\|summaryStatus==='warming'\)\?15000/);
assert.doesNotMatch(daily, /setInterval\(\(\)=>\{if\(!document\.hidden\)void load\(\);\},300000\)/);
assert.match(daily, /periodSummaryReady/);
assert.match(daily, /period_summary_status/);

console.log("Rev135.66 performance responsiveness contracts: PASS");
