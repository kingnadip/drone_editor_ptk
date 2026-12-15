$ErrorActionPreference = 'Continue'
Write-Host '=== POWER STATES ==='; & powercfg.exe /a
Write-Host "`n=== ACTIVE POWER REQUESTS ==="; & powercfg.exe /requests
Write-Host "`n=== WAKE TIMERS ==="; & powercfg.exe /waketimers
Write-Host "`n=== LAST WAKE ==="; & powercfg.exe /lastwake
Write-Host "`n=== WAKE TIMER POLICY ==="; & powercfg.exe /QUERY SCHEME_CURRENT SUB_SLEEP RTCWAKE
Write-Host "`n=== DVP SCHEDULED TASKS ==="
Get-ScheduledTask -TaskName 'DVP-UAIP-24x7' -ErrorAction SilentlyContinue | Get-ScheduledTaskInfo | Format-List *
Get-ScheduledTask -TaskName 'DVP-UAIP-Wake-Recovery' -ErrorAction SilentlyContinue | Get-ScheduledTaskInfo | Format-List *
Write-Host "`nSYSTEM_REQUIRED harus muncul pada bagian SYSTEM di powercfg /requests ketika backend hidup. Lock screen dan layar mati boleh; automatic idle sleep dicegah."
Write-Host "Manual Sleep/hibernate tetap menghentikan CPU. WakeToRun hanya dapat melanjutkan setelah PC bangun dan tergantung dukungan RTC wake serta firmware/Windows."
Write-Host "Shutdown/off tidak dapat menjalankan pekerjaan lokal; Scheduled Task memulihkan pekerjaan tertunda setelah pengguna login."
