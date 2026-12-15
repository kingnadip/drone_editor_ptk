import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import process from 'node:process';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const read = (name) => fs.readFileSync(path.join(root, name), 'utf8');
const assert = (condition, message) => { if (!condition) throw new Error(message); };

const setupBat = read('SETUP_AI_STACK.bat');
const startBat = read('start.bat');
const manager = read('scripts/ops/ai_setup_menu.ps1');
const manifest = JSON.parse(read('bootstrap/uaip_provision_manifest.json'));
const provisioning = read('backend/app/core/uaip/provisioning.py');
const gate = read('backend/app/services/preanalysis_duplicate_gate.py');

assert(setupBat.includes('ai_setup_menu.ps1'), 'SETUP_AI_STACK must call the central manager');
assert(startBat.includes('ai_setup_menu.ps1') && startBat.includes('-StatusOnly') && startBat.includes('/ai-status'), 'start.bat /ai-status must be read-only');
assert(manager.includes("Invoke-LocalProfile") && manager.includes("$cli, '--profile', $SelectedProfile"), 'operator profiles must invoke the standalone local provisioning CLI');
assert(manager.includes("$cli --status-only"), 'manager must read persistent provisioning status locally');
assert(manager.includes("Invoke-LocalProfile 'resume' $false"), 'menu resume action must retry operator-selected items locally');
assert(manager.includes('tidak menunggu backend, API, frontend, atau dashboard') && manager.includes('backend-venv tidak pernah disentuh'), 'AI provisioning must use a separate control-plane and must not depend on a running API/backend');
assert(manager.includes('if ($StatusOnly)') && manager.indexOf('if ($StatusOnly)') < manager.indexOf('while ($true)'), 'status-only path must exit without opening the interactive menu');
assert(!/Invoke-RestMethod|Invoke-WebRequest.*api\/v2\/provisioning/.test(manager), 'standalone menu must not call provisioning API');
assert(manager.includes('Get-SystemPython') && manager.includes('Test-AIControlPython') && manager.includes('ai_control_probe.py'), 'manager must validate an isolated system Python control-plane through a diagnostic source file');
assert(read('scripts/ops/ai_control_probe.py').includes('DVP_AI_CONTROL_PYTHON_OK'), 'standalone probe must emit a success marker');
assert(manager.includes('Initialize-DvpAiProvisioningWorkspace') && manager.includes('AI-Standalone'), 'AI manager must remain available when main storage is missing');
assert(manager.includes('GUNAKAN-LOKASI-TERPISAH'), 'standalone provisioning requires explicit operator acknowledgement');
assert(!manager.includes('DVP_PYTHON_ENV') && !manager.includes('Move-Item') && !manager.includes('runtime_install_lock.ps1') && !manager.includes('backend/requirements.txt'), 'manager must never repair, move or install the shared backend environment');
assert(!/pip\s+install[^\n]*yt-dlp|yt-dlp\s+install/.test(manager), 'component/model provisioning must remain in the persistent provisioning CLI');
for (const profile of ['temporal_vision', 'training', 'ocr', 'local_vision', 'yolo11', 'all_safe', 'full']) {
  assert(provisioning.includes(`"${profile}"`), `missing profile ${profile}`);
}
const checkpoint = manifest.items.find((item) => item.item_id === 's3d_temporal_checkpoint');
assert(checkpoint?.requires_item === 'torch_mobile_s3d', 'S3D checkpoint must depend on validated Torch runtime');
assert(gate.includes('_find_exact_matches') && gate.includes('_canonical_keeper'), 'exact duplicate group must choose one deterministic keeper');
const cli = read('scripts/ops/ai_provision_cli.py');
assert(!read('scripts/ops/ai_control_probe.py').includes('paths.ensure()') && !cli.includes('paths.ensure()'), 'AI control-plane must never rewrite the main storage anchor');
assert(cli.includes('AI provisioning is isolated from the main application DB') && cli.includes('main application DB') && cli.includes('without a live API server'), 'CLI must initialize only the isolated UAIP ledger, not the main app DB');
assert(!cli.includes('db.init_db()') && cli.includes('store.init_db()'), 'CLI must never initialize or migrate the main application database');
assert(cli.includes('provisioning._execute_item'), 'CLI must execute provisioning items directly');
for (const obsolete of ['scripts/ops/INSTALL_OLLAMA_VISION.bat','scripts/ops/INSTALL_YOLO_TRAINING_OPTIONAL.bat','scripts/ops/INSTALL_PRETRAINED_VISION.bat','scripts/ops/INSTALL_ONNXRUNTIME_CPU_OPTIONAL.bat']) assert(!fs.existsSync(path.join(root,obsolete)), `${obsolete} must be consolidated in SETUP_AI_STACK.bat`);
assert(read('frontend/src/trimmer/pages/Models.jsx').includes('SETUP_AI_STACK.bat') && !read('frontend/src/trimmer/pages/Models.jsx').includes('sources-static/INSTALL_OLLAMA_VISION.bat'), 'UI must direct Ollama setup to the central AI manager');
console.log('Rev135.74.6 HF8 AI provisioning workspace/isolation contract: PASS');
