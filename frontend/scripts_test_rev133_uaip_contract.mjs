import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const read = (path) => readFileSync(path, 'utf8');
const pkg = JSON.parse(read('package.json'));
const backendConfig = read('../backend/app/core/config.py');
const backendVersion = backendConfig.match(/APP_VERSION\s*=\s*['"]([^'"]+)['"]/ )?.[1];
const page = read('src/trimmer/pages/UAIPControlPlane.jsx');
const app = read('src/trimmer/App.jsx');
const sidebar = read('src/shared/PlatformSidebar.jsx');
const stylesheet = read('src/trimmer/pages/uaip-control-plane.css');
const api = read('../backend/app/api/routes_uaip.py');
const taxonomy = read('../backend/app/services/shared_ai/canonical_vehicle_taxonomy.py');
const analysis = read('../backend/app/services/ai_analysis_queue.py');
const overlay = read('../backend/app/services/ai_service.py');
const manifest = JSON.parse(read('../config/uaip/rev133_manifest.json'));
const modelCatalog = JSON.parse(read('../backend/app/core/uaip/model_catalog.json'));

assert.ok(backendVersion && pkg.version === backendVersion, 'Rev133.2 frontend/backend release versions match');
assert.match(app, /case "uaip"/);
assert.match(sidebar, /to: "\/uaip"/);
assert.match(page, /UAIP Control Plane/);
assert.match(page, /Global Job Registry/);
assert.match(page, /Unified Artifact Registry/);
assert.match(page, /Dataset Registry/);
assert.match(page, /Retry install \/ self-test/);
assert.match(page, /Transport Ontology/);
assert.match(stylesheet, /uaip-page/);
for (const endpoint of ['/uaip/status', '/workflows', '/jobs', '/resources', '/models', '/datasets', '/artifacts', '/ontology/transport', '/bootstrap/status']) {
  assert.ok(page.includes(endpoint), `UI is wired to ${endpoint}`);
}
for (const endpoint of ['@router.get("/uaip/status")', '@router.get("/jobs")', '@router.get("/resources")', '@router.get("/models")', '@router.get("/datasets")', '@router.get("/artifacts")', '@router.get("/ontology/transport")', '@router.post("/bootstrap/ollama")']) {
  assert.ok(api.includes(endpoint), `Backend route exists: ${endpoint}`);
}
for (const label of ['train', 'airplane', 'boat', 'ship']) {
  assert.ok(taxonomy.includes(`"${label}"`), `Canonical ontology contains ${label}`);
  assert.ok(analysis.includes(`"${label}"`), `AI Analysis preserves ${label}`);
  assert.ok(overlay.includes(`"${label}"`), `Overlay classifier includes ${label}`);
  assert.ok(manifest.non_road_transport.classes.includes(label), `Release manifest preserves ${label}`);
}
assert.equal(manifest.inference_policy.non_road_transport_supported, true);
assert.equal(manifest.inference_policy.rare_classes_must_not_be_disabled, true);
assert.equal(manifest.non_road_transport.overlay, 'enabled_context_style');
assert.equal(manifest.non_road_transport.tracking, 'enabled_context_group');
assert.ok(modelCatalog.models.some((item) => item.model_id === 'sam2'));
assert.ok(modelCatalog.models.some((item) => item.model_id === 'moondream_vision'));
console.log('[UAIP-REV133] PASS — frontend route/API contracts and rare non-road transport preservation.');
