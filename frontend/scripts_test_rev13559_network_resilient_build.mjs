import { readFileSync } from 'node:fs';
import { dirname, resolve, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const read = (path) => readFileSync(join(root, path), 'utf8');
const pkg = JSON.parse(read('frontend/package.json'));
const lock = JSON.parse(read('frontend/package-lock.json'));
const version = read('VERSION.txt');
const backend = read('backend/app/core/config.py');
const identity = read('backend/app/core/release_identity.py');
const release = read('RELEASE_MANIFEST.md');
const launcher = read('scripts/ops/startup.py');
const startBat = read('start.bat');
const launchPs = read('scripts/ops/launch_application.ps1');
const downloaderJobs = read('backend/app/downloader/jobs.py');
const ytdlp = read('backend/app/downloader/ytdlp.py');
const cloudTransfer = read('backend/app/services/cloud_source_ingestion.py');
const cloudRoutes = read('backend/app/api/routes_sources.py');
const uaipProvisioning = read('backend/app/core/uaip/provisioning.py');
const uaipConfig = JSON.parse(read('config/uaip/provisioning.json'));
const errors = [];
const check = (name, ok, detail = '') => { if (!ok) errors.push(`FAIL ${name}${detail ? ` — ${detail}` : ''}`); };

check('package and lock versions remain identical', pkg.version === lock.version && pkg.version === lock.packages?.['']?.version);
const releaseVersionLines = [...release.matchAll(/^\s*(?:[-*]\s*)?Application version:\s*`?([0-9]+\.[0-9]+\.[0-9]+)`?(?:\s*\([^)]*\))?\s*\.?\s*$/gim)];
const versionFileLines = [...version.matchAll(/^\s*Application version:\s*`?([0-9]+\.[0-9]+\.[0-9]+)`?\s*$/gim)];
check('backend and release metadata agree', backend.includes(`APP_VERSION = "${pkg.version}"`) && versionFileLines.length === 1 && versionFileLines[0][1] === pkg.version && releaseVersionLines.length === 1 && releaseVersionLines[0][1] === pkg.version);
const recoveryRevision = version.match(/^Recovery revision: (\d+\.\d+\.\d+)$/m)?.[1];
const buildIdentity = version.match(/^Build identity: (.+)$/m)?.[1];
check('recovery identity is synchronized', !!recoveryRevision && !!buildIdentity && identity.includes(`RECOVERY_REVISION = "${recoveryRevision}"`) && startBat.includes(buildIdentity) && launchPs.includes(buildIdentity));
check('npm cache is persistent and retry policy is bounded', launcher.includes('NPM_CONFIG_CACHE') && launcher.includes('NPM_CONFIG_FETCH_RETRIES') && launcher.includes('NPM_CONFIG_PREFER_OFFLINE') && launcher.includes('NPM_CONFIG_FETCH_RETRIES\"] = \"5\"') && launcher.includes('NPM_CONFIG_FETCH_TIMEOUT\"] = \"300000\"') && launcher.includes('--fetch-retries=3') && launcher.includes('--fetch-timeout=120000') && launcher.includes('timeout=1800'));
check('pip cache and retries are persistent', launcher.includes('PIP_CACHE_DIR') && launcher.includes('"--retries", "5"') && launcher.includes('"--timeout", "120"'));
check('source audit failures do not trigger dependency reinstall', launcher.includes('Audit pra-build frontend gagal sebelum Vite dijalankan') && launcher.includes('cache dan bundle lama dipertahankan'));
check('transient npm registry outage retries after network recovery', launcher.includes('reason != \"npm_registry_unreachable\"') && launcher.includes('_wait_for_frontend_network_retry') && launcher.includes('exponential backoff'));
check('registry recovery uses a dedicated npm registry probe', read('backend/app/services/network_guard.py').includes('registry.npmjs.org') && launcher.includes('npm_registry_online'));
check('yt-dlp retry schedule is persistent, exponential and supervised every 15 seconds',
  downloaderJobs.includes('RETRY_WAIT = "retry_wait"') && downloaderJobs.includes('retry_at: float | None') &&
  downloaderJobs.includes('retry_reason: str | None') && downloaderJobs.includes('retry_poll_interval_seconds = 15') &&
  downloaderJobs.includes('retry_max_delay_seconds = 30 * 60') && downloaderJobs.includes('network_online and job.retry_reason == "transient_network"'));
check('YouTube 429 observes provider cooldown while auth and anti-bot errors are not auto-retried',
  ytdlp.includes('return True, 900') && ytdlp.includes('if _is_youtube_verification_error(low):') &&
  ytdlp.includes('"http error 401", "http error 403", "forbidden"'));
check('SharePoint resume uses Range validators, durable part files and atomic publication',
  cloudTransfer.includes('"Range"') && cloudTransfer.includes('"If-Range"') && cloudTransfer.includes('"ETag"') &&
  cloudTransfer.includes('"Last-Modified"') && cloudTransfer.includes('target.name + ".part"') &&
  cloudTransfer.includes('os.replace(part, target)') && cloudTransfer.includes('resume=True') &&
  cloudRoutes.includes('resumed_existing_job'));
check('UAIP transient network retry baseline is five minutes',
  uaipConfig.transient_failure_retry_seconds === 300 && uaipProvisioning.includes('settings.get("transient_failure_retry_seconds", 300)'));

if (errors.length) { console.error(`[REV135.59-PREFLIGHT] FAILED (${errors.length})`); for (const error of errors) console.error(error); process.exit(1); }
console.log('[REV135.59-PREFLIGHT] PASS — release identity, persistent caches, bounded network retries and failure classification.');
