import { readFileSync } from 'node:fs';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = dirname(fileURLToPath(import.meta.url));
const review = readFileSync(resolve(root, 'src/trimmer/pages/Review.jsx'), 'utf8');
const exportDialog = readFileSync(resolve(root, 'src/compiler/components/ExportDialog.jsx'), 'utf8');
const multipc = readFileSync(resolve(root, 'src/trimmer/pages/MultiPcOperations.jsx'), 'utf8');
const checks = [
  ['drone 3-second rejection label', review.includes('DRONE_STATIONARY_3S') && review.includes('3 detik')],
  ['unverified drone motion is not auto-selected', review.includes('DRONE_MOTION_UNVERIFIED')],
  ['motion audit metrics visible', review.includes('longest_stationary_run_seconds') && review.includes('stationary_threshold_px_per_second')],
  ['Compiler export has project failover opt-in', exportDialog.includes('Automatic Multi-PC render failover') && exportDialog.includes('/api/v2/multipc/replication')],
  ['failover only runs on folder cluster', exportDialog.includes('clusterStatus?.mode !== "folder"')],
  ['Multi-PC operations explains return/failback/cleanup', multipc.includes('return receipt') && multipc.includes('fencing token') && multipc.includes('members')],
];
let failed = 0;
for (const [name, ok] of checks) {
  console.log(`${ok ? 'PASS' : 'FAIL'} ${name}`);
  if (!ok) failed += 1;
}
if (failed) process.exit(1);
console.log(`[REV135.14] ${checks.length} motion/failover UI contracts passed.`);
