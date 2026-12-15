[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
Write-Host '[DEPRECATED] Frontend repair/build sekarang dimiliki satu worker oleh scripts/ops/startup.py.'
Write-Host '[INFO] Launcher ini sengaja tidak membuat proses npm/Vite kedua.'
exit 0
