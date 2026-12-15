import fs from "node:fs";
import assert from "node:assert/strict";

const batch = fs.readFileSync("src/trimmer/pages/BatchDetail.jsx", "utf8");
assert.match(batch, /label="Proses per batch"/);
assert.match(batch, /1 video aktif/);
assert.match(batch, /trimmer_export_status/);
assert.match(batch, /api\.downloadUrl\(x\.trimmer_export_id\)/);
assert.match(batch, /Tidak ada job otomatis; periksa pengaturan ekspor dan seleksi timeline/);

const batches = fs.readFileSync("src/trimmer/pages/Batches.jsx", "utf8");
assert.match(batches, /same_node_wait/);
assert.match(batches, /concurrency\?\.effective_limit/);

const worker = fs.readFileSync("../backend/app/workers/batch_worker.py", "utf8");
assert.match(worker, /trimmer_export\.request_export/);
assert.match(worker, /allow_quality_fallback=False/);
assert.match(worker, /schedule_auto_plan/);

const exporter = fs.readFileSync("../backend/app/services/export_service.py", "utf8");
assert.match(exporter, /ThreadPoolExecutor\(max_workers=3, thread_name_prefix="export-dispatch"\)/);

console.log("Rev135.30 parallel export frontend/source contract: PASS");
