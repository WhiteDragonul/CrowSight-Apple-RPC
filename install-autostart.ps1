# Creates a Startup shortcut so the app runs in the tray at login (no console window).
# Run once: powershell -ExecutionPolicy Bypass -File install-autostart.ps1
# Remove: delete "AppleMusicRPC.lnk" from shell:startup.
param(
    [string]$Target = "$PSScriptRoot\AppleMusicRPC.exe"
)

$startup = [Environment]::GetFolderPath("Startup")
$lnk = Join-Path $startup "AppleMusicRPC.lnk"
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($lnk)
$shortcut.TargetPath = $Target
$shortcut.WorkingDirectory = Split-Path $Target
$shortcut.Save()
Write-Output "Autostart created: $lnk"
