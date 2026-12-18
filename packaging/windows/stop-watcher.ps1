# Used by the installer and uninstaller: stops the watcher of the bbcptui in a
# folder, with the copy it runs. Exits with 1 if something else from the
# folder still runs, such as the window, which only the user should close.
param([string]$Folder)
$prefix = $Folder.TrimEnd('\') + '\'
function Ours($process) {
    $process.ExecutablePath -and $process.ExecutablePath.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)
}
foreach ($process in Get-CimInstance Win32_Process) {
    if ((Ours $process) -and $process.CommandLine -like '*bbcptui_app.watch*') {
        taskkill.exe /T /F /PID $process.ProcessId | Out-Null
    }
}
Start-Sleep -Milliseconds 500
if (Get-CimInstance Win32_Process | Where-Object { Ours $_ }) { exit 1 }
exit 0
