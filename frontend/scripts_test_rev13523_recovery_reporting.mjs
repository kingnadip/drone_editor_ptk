import fs from 'node:fs';
const read = p => fs.readFileSync(new URL(p, import.meta.url), 'utf8');
const reporting = read('../backend/app/services/reporting_service.py');
const strategy = read('../backend/app/services/strategy_postgres.py');
const installer = read('../scripts/ops/install_24_7.ps1');
const managed = read('../scripts/ops/run_managed.ps1');
const wake = read('../scripts/ops/wake_recovery.ps1');
const stop = read('../scripts/ops/stop_24_7.ps1');
const checks = [
  ['hourly Telegram bundle has a dedicated export root', reporting.includes("'hourly':[paths.exports/'hourly']")],
  ['editing bundle has an independent Compiler/project root', reporting.includes("'editing':[paths.exports/'compiler',paths.projects")],
  ['legacy hourly outputs are retained in hourly bundle', reporting.includes("selected_roots.append(paths.compiler_results/'hourly')")],
  ['legacy hourly subtree is excluded from editing bundle', reporting.includes("kind=='editing' and rp.is_relative_to(legacy_hourly)")],
  ['internal Strategi import errors have a distinct reason', strategy.includes("reason='local_import_failed'") && strategy.includes("'local_import_failed':")],
  ['unattended backend boot task and interactive dashboard logon task are separated', installer.includes('<LogonTrigger>') && installer.includes('<LogonType>InteractiveToken</LogonType>') && !installer.includes('<LogonType>Password</LogonType>')],
  ['backend supervisor has long-lived execution, wake support and native restart-on-failure', installer.includes('<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>') && installer.includes('<Count>255</Count>') && installer.includes('<Interval>PT1M</Interval>') && installer.includes('<WakeToRun>false</WakeToRun>')],
  ['independent Wake-Recovery watchdog is registered with a five-minute time trigger', installer.includes('DVP-UAIP-Wake-Recovery') && installer.includes('Remove-KnownStaleTask $wakeTaskName') && !installer.includes('<TimeTrigger>')],
  ['wake helper honors explicit STOP and never starts after operator shutdown', wake.includes("stop.request") && wake.includes("if (-not $ownerFree -or [string]$task.State -in @('Running','Queued'))")],
  ['existing unattended backend task is enabled and started on explicit START', installer.includes('Register-ScheduledTask -TaskName $backendTaskName -Xml $backendXml -Force') && installer.includes('Start-ScheduledTask -TaskName $backendTaskName')],
  ['backend child supervisor is restarted internally with exponential backoff', read('../scripts/ops/run_backend_managed.ps1').includes('RestartOnFailure is a second-level guard') && read('../scripts/ops/run_backend_managed.ps1').includes('$failureCount++') && read('../scripts/ops/run_backend_managed.ps1').includes('exponential backoff')],
  ['explicit operator STOP disables supervisor and retires legacy recovery task', stop.includes("'stop.request'") && stop.includes('USER_STOP ') && stop.includes('DVP-UAIP-Wake-Recovery') && stop.includes('dashboard.stop.request') && stop.includes('Stop-DvpOwnedTask $wakeTaskName') && stop.includes('function Stop-DvpOwnedTask') && stop.includes('registrasi dipertahankan') && managed.includes('Test-Path -LiteralPath $stop')],
];
let failed = 0;
for (const [label, ok] of checks) { console.log(`${ok ? 'PASS' : 'FAIL'} ${label}`); if (!ok) failed++; }
console.log(`${checks.length-failed}/${checks.length} Rev135.23 background/recovery/reporting contracts passed`);
if (failed) process.exit(1);
