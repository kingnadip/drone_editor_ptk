# Windows PowerShell 5.1-safe Scheduled Task inspection.
# Do not index/array-cast Task.Actions or enumerate Schedule.Service COM
# collections: those paths can throw "ArgumentException: Argument types do not match"
# on some Windows PowerShell 5.1 builds. Export-ScheduledTask returns XML text,
# which can be inspected without COM collection marshaling.
function Get-DvpTaskActionSummary {
    param([AllowNull()][object]$Task)

    $count = 0
    $firstArguments = ''
    $firstExecute = ''
    $firstWorkingDirectory = ''
    $inspectionError = ''

    if ($null -ne $Task) {
        try {
            $taskName = [string]$Task.TaskName
            $taskPath = [string]$Task.TaskPath
            if ([string]::IsNullOrWhiteSpace($taskName)) {
                throw 'TaskName tidak tersedia pada objek ScheduledTask.'
            }
            if ([string]::IsNullOrWhiteSpace($taskPath)) { $taskPath = '\' }

            $xmlText = Export-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction Stop
            if ($null -eq $xmlText -or [string]::IsNullOrWhiteSpace([string]$xmlText)) {
                throw 'Export-ScheduledTask tidak mengembalikan XML.'
            }
            [xml]$taskXml = [string]$xmlText
            $execNodes = $taskXml.SelectNodes("//*[local-name()='Exec']")
            foreach ($execNode in $execNodes) {
                if ($null -eq $execNode) { continue }
                $count++
                if ($count -eq 1) {
                    $commandNode = $execNode.SelectSingleNode("./*[local-name()='Command']")
                    $argumentsNode = $execNode.SelectSingleNode("./*[local-name()='Arguments']")
                    $workingNode = $execNode.SelectSingleNode("./*[local-name()='WorkingDirectory']")
                    if ($null -ne $commandNode) { $firstExecute = [string]$commandNode.InnerText }
                    if ($null -ne $argumentsNode) { $firstArguments = [string]$argumentsNode.InnerText }
                    if ($null -ne $workingNode) { $firstWorkingDirectory = [string]$workingNode.InnerText }
                }
            }
            if ($count -eq 0) { throw 'Task tidak mempunyai action Exec yang dapat dikenali.' }
        } catch {
            $inspectionError = [string]$_.Exception.Message
            $count = -1
            $firstArguments = ''
            $firstExecute = ''
            $firstWorkingDirectory = ''
        }
    }

    return [pscustomobject]@{
        Count = [int]$count
        FirstArguments = [string]$firstArguments
        FirstExecute = [string]$firstExecute
        FirstWorkingDirectory = [string]$firstWorkingDirectory
        Error = [string]$inspectionError
    }
}

function Test-DvpScheduledTaskRunning {
    param([Parameter(Mandatory=$true)][string]$TaskName)
    try {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
        return ($null -ne $task -and [string]$task.State -eq 'Running')
    } catch {
        return $false
    }
}


function Test-DvpWakeRecoveryAction {
    param([AllowNull()][string]$Arguments)

    if ([string]::IsNullOrWhiteSpace($Arguments)) { return $false }
    # Task Scheduler XML may preserve either slash style depending on how the
    # action was registered. Normalize separators and compare literally: paths
    # are not regular expressions, and a literal check avoids invalid \o escapes.
    $normalized = $Arguments.Replace('/', '\')
    return ($normalized.IndexOf('\scripts\ops\wake_recovery.ps1', [StringComparison]::OrdinalIgnoreCase) -ge 0)
}
