$Names = @(
  'Drone Video Platform Automation',
  'Drone Video Platform Telegram Intake',
  'Drone Video WhatsApp Telegram Bridge'
)
foreach ($Name in $Names) {
  Unregister-ScheduledTask -TaskName $Name -Confirm:$false -ErrorAction SilentlyContinue
  Write-Host "Task dihapus (bila ada): $Name"
}
