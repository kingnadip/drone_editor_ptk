import fs from "node:fs";
import assert from "node:assert/strict";
const read = p => fs.readFileSync(new URL(p, import.meta.url), "utf8");
const start = read("../start.bat");
const launcher = read("../scripts/ops/launch_application.ps1");
const hidden = read("../scripts/ops/start_managed_hidden.ps1");
const browser = read("../scripts/ops/browser_launch.ps1");
const managed = read("../scripts/ops/run_managed.ps1");
const status = read("../scripts/ops/status_24_7.ps1");
const multipc = read("../backend/app/services/multipc.py");
const continuity = read("../backend/app/services/cluster_continuity.py");

// START is a one-shot diagnostic/request window. The persistent supervisor and
// browser manager are detached/hidden; START must not spawn a second long-lived CMD.
assert.match(start, /launch_application\.ps1/);
assert.match(start, /-WaitSeconds 600/);
assert.doesNotMatch(start, /wscript|cscript|\.vbs/i);
assert.match(start, /if not exist .*run_managed\.ps1.*goto :bad_scripts/i);
// The launcher may verify that the managed runner exists, but must not invoke it
// directly from CMD; launch_application/start_managed_hidden own that handoff.
assert.doesNotMatch(start, /(?:^|\r?\n)\s*(?:call|start)\b[^\r\n]*run_managed\.ps1/i);
assert.match(launcher, /start_managed_hidden\.ps1/);
assert.match(launcher, /Start-Process .*WindowStyle Hidden.*PassThru/);
assert.match(launcher, /api\/live/);
assert.match(launcher, /manual-start-supervisor\.log|direct-supervisor\.stdout\.log/);
assert.doesNotMatch(start, /request_start\.ps1|install_start_with_fallback\.ps1/);
assert.match(hidden, /Start-Process -FilePath \$psExe[\s\S]*-WindowStyle Hidden[\s\S]*-PassThru/);
assert.match(hidden, /run_managed\.ps1/);
assert.match(browser, /function Find-DvpChrome/);
assert.match(browser, /chrome_window_dedicated_profile/);
assert.match(browser, /--new-tab/);
assert.match(browser, /--remote-debugging-port=9222/);
assert.match(browser, /function Refresh-DvpDashboard/);
assert.match(browser, /function Close-DvpDashboardTabs/);
assert.match(browser, /browser_pid/);
assert.doesNotMatch(browser, /Add-Content/);
assert.match(browser, /Write-DvpSafeLog/);
assert.match(managed, /Open-DvpDashboard/);
assert.match(managed, /Win32_SessionChangeEvent WHERE EventType = 8/);
assert.match(managed, /Get-DvpChromeCrashRecordAfter/);
assert.match(browser, /function Get-DvpChromeCrashRecordAfter/);
assert.match(managed, /backend_or_platform_switch/);
assert.match(status, /managed-fallback\.json/);
assert.match(status, /browser_pid/);
assert.match(multipc, /SQLite remains local; the shared folder carries signed files, not a shared database/);
assert.match(multipc, /UAIP-exchange-v1/);
assert.match(continuity, /UAIP-continuity-v1/);
assert.match(continuity, /heartbeat/);
console.log("Rev135.48 PASS — BAT-only one-shot START, hidden persistent supervisor, dashboard recovery, safe logging, and local-SQLite Multi-PC exchange contract.");
