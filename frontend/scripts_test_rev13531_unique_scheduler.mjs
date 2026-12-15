import fs from "node:fs";
import assert from "node:assert/strict";

const batch = fs.readFileSync("src/trimmer/pages/BatchDetail.jsx", "utf8");
assert.match(batch, /label="Proses per batch"/);
assert.match(batch, /1 video aktif/);
assert.match(batch, /paralel hingga 3 proyek/i);

const create = fs.readFileSync("src/trimmer/components/CreateBatchModal.jsx", "utf8");
assert.match(create, /satu video per batch/i);
assert.match(create, /simpul transportasi yang berbeda/i);

const settings = fs.readFileSync("src/trimmer/pages/Settings.jsx", "utf8");
assert.match(settings, /Target worker global lintas proyek/);
assert.match(settings, /global_trimmer_concurrency/);
assert.match(settings, /Maksimal satu video aktif dari satu simpul\/proyek\/batch/i);

const worker = fs.readFileSync("../backend/app/workers/batch_worker.py", "utf8");
assert.match(worker, /_active_projects/);
assert.match(worker, /_active_batches/);
assert.match(worker, /one video per unique node, project and batch/i);
assert.match(worker, /candidate_node_keys \& \(active_node_keys \| selected_nodes\)/);

const power = fs.readFileSync("../backend/app/core/power_awake.py", "utf8");
assert.match(power, /ctypes\.WinDLL\("kernel32", use_last_error=True\)/);
assert.match(power, /wintypes\.DWORD/);

const installer = fs.readFileSync("../scripts/ops/install_24_7.ps1", "utf8");
assert.equal((installer.match(/-RepetitionInterval/g) || []).length, 0);
assert.doesNotMatch(installer, /<BootTrigger>/);
assert.match(installer, /<LogonType>InteractiveToken<\/LogonType>/);
assert.match(installer, /<LogonTrigger>/);
assert.match(installer, /<LogonType>InteractiveToken<\/LogonType>/);
assert.match(installer, /<Count>255<\/Count>/);
assert.match(installer, /DVP-UAIP-Backend-24x7/);
assert.match(installer, /DVP-UAIP-Dashboard-AtLogOn/);

const browser = fs.readFileSync("../scripts/ops/browser_launch.ps1", "utf8");
assert.match(browser, /--disable-background-timer-throttling/);
assert.match(browser, /--disable-renderer-backgrounding/);
assert.match(browser, /--disable-backgrounding-occluded-windows/);
assert.match(browser, /chrome_window_dedicated_profile/);
assert.match(browser, /chrome_window_reused_tab/);
assert.match(browser, /--new-tab/);
assert.match(browser, /--remote-debugging-port=9222/);
assert.match(browser, /function Refresh-DvpDashboard/);
assert.match(browser, /function Find-DvpChrome/);

console.log("Rev135.31 unattended runtime and unique project/node scheduler contract: PASS");
