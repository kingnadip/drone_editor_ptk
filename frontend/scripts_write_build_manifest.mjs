import { createHash } from 'node:crypto';
import { readdir, readFile, writeFile } from 'node:fs/promises';
import { join, relative, resolve, sep } from 'node:path';

const root = resolve(process.cwd());
const args = process.argv.slice(2);
const distArg = args.find((arg) => arg.startsWith('--dist='));
const dist = resolve(root, distArg ? distArg.slice('--dist='.length) : 'dist');
const explicit = [
  'package.json', 'package-lock.json', 'vite.config.ts', 'tsconfig.json',
  'index.html', 'downloader/index.html', 'analysis/index.html',
  'trimmer/index.html', 'compiler/index.html', 'sources/index.html',
  'offline/index.html', 'scripts_build_frontend.mjs', 'scripts_write_build_manifest.mjs',
  'scripts_audit_local_assets.mjs', 'scripts_test_backend_target.mjs', 'scripts_test_rev1263_build_contract.mjs', 'scripts_test_rev13510_compiler.mjs', 'scripts_test_rev13515_compiler_layout.mjs', 'scripts_test_rev13516_hourly_shape.mjs', 'scripts_test_rev1270_ui_contract.mjs', 'scripts_test_rev1272_color_contrast.mjs', 'scripts_test_platform_motion.mjs', 'scripts_test_rev13537_build_preflight.mjs', 'scripts_test_rev1274_layout.mjs', 'scripts_test_platform_framework.mjs', 'scripts_test_rev133_uaip_contract.mjs', 'scripts_test_rev13526_startup_contract.mjs', 'scripts_test_rev13527_evaluation_lab.mjs', 'scripts_test_rev13528_trimmer_export.mjs', 'scripts_test_rev13536_runtime_diagnostics.mjs',
  'scripts_test_rev13533_startup_browser.mjs', 'scripts_test_rev13564_launcher_hotfix.mjs', 'scripts_test_rev13565_reconciliation_boot_recovery.mjs', 'scripts_test_rev13544_efficiency.mjs',
  'scripts_test_rev13545_ai_setup_contract.mjs', 'scripts_test_rev13548_contracts.mjs', 'scripts_test_rev13559_refresh_parallel_dispatch.mjs', 'scripts_test_rev13541_node_registry.mjs', 'scripts_test_rev13560_compiler_runtime.mjs', 'scripts_test_rev13557_rtdetrv4_training.mjs', 'scripts_test_rev13559_network_resilient_build.mjs', 'scripts_test_rev135746_hf8_release_ai_repair.mjs', 'scripts_test_rev135747_hf9_startup_ai_contract.mjs',
];
const sourceDirs = ['src', 'public', 'scripts'];
const excluded = new Set(['node_modules', 'dist', '.dist-staging', '.dist-previous', '.vite', '.git', '__pycache__', '.pytest_cache']);

async function walk(folder) {
  const out = [];
  let entries;
  try { entries = await readdir(folder, { withFileTypes: true }); }
  catch { return out; }
  for (const entry of entries) {
    if (excluded.has(entry.name)) continue;
    const path = join(folder, entry.name);
    if (entry.isDirectory()) out.push(...await walk(path));
    else if (entry.isFile()) out.push(path);
  }
  return out;
}

const fileSet = new Set();
for (const relativePath of explicit) {
  try { await readFile(join(root, relativePath)); fileSet.add(resolve(root, relativePath)); }
  catch { /* optional explicit input */ }
}
for (const dirname of sourceDirs) {
  for (const path of await walk(join(root, dirname))) fileSet.add(resolve(path));
}
const files = [...fileSet].sort((a, b) => {
  const left = relative(root, a).split(sep).join('/').toLowerCase();
  const right = relative(root, b).split(sep).join('/').toLowerCase();
  return left < right ? -1 : left > right ? 1 : 0;
});
const hash = createHash('sha256');
for (const path of files) {
  const rel = relative(root, path).split(sep).join('/');
  const name = Buffer.from(rel, 'utf8');
  const data = await readFile(path);
  const nameLength = Buffer.alloc(4); nameLength.writeUInt32BE(name.length);
  const dataLength = Buffer.alloc(8); dataLength.writeBigUInt64BE(BigInt(data.length));
  hash.update(nameLength).update(name).update(dataLength).update(data);
}
const pkg = JSON.parse(await readFile(join(root, 'package.json'), 'utf8'));
const manifest = {
  schema_version: 1,
  version: String(pkg.version || ''),
  source_fingerprint: hash.digest('hex'),
  source_file_count: files.length,
  built_at: new Date().toISOString(),
  build_tool: 'Vite',
};
await writeFile(join(dist, 'frontend-build-manifest.json'), `${JSON.stringify(manifest, null, 2)}\n`, 'utf8');
console.log(`[BUILD] Manifest frontend ditulis: v${manifest.version}, ${files.length} source files, ${manifest.source_fingerprint.slice(0, 16)}…`);
