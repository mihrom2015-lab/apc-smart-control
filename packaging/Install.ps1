$ErrorActionPreference = "Stop"

$SourceExe = Join-Path $PSScriptRoot "APC Smart Control.exe"
if (-not (Test-Path -LiteralPath $SourceExe -PathType Leaf)) {
    throw "APC Smart Control.exe is missing from this package."
}

if (Get-Process -Name "APC Smart Control" -ErrorAction SilentlyContinue) {
    throw "Close APC Smart Control before installing or updating it."
}

$InstallDirectory = Join-Path $env:LOCALAPPDATA "Programs\APC Smart Control"
$InstallExe = Join-Path $InstallDirectory "APC Smart Control.exe"
New-Item -ItemType Directory -Path $InstallDirectory -Force | Out-Null
Copy-Item -LiteralPath $SourceExe -Destination $InstallExe -Force

$UninstallCmd = Join-Path $InstallDirectory "Uninstall.cmd"
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "Uninstall.cmd") -Destination $UninstallCmd -Force
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "Uninstall.ps1") -Destination (Join-Path $InstallDirectory "Uninstall.ps1") -Force

$DesktopDirectory = [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::DesktopDirectory)
$ProgramsDirectory = [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::Programs)
$StartMenuDirectory = Join-Path $ProgramsDirectory "APC Smart Control"
New-Item -ItemType Directory -Path $StartMenuDirectory -Force | Out-Null

$Shell = New-Object -ComObject WScript.Shell
$DesktopShortcut = $Shell.CreateShortcut((Join-Path $DesktopDirectory "APC Smart Control.lnk"))
$DesktopShortcut.TargetPath = $InstallExe
$DesktopShortcut.WorkingDirectory = $InstallDirectory
$DesktopShortcut.Description = "APC Smart Control"
$DesktopShortcut.Save()

$StartShortcut = $Shell.CreateShortcut((Join-Path $StartMenuDirectory "APC Smart Control.lnk"))
$StartShortcut.TargetPath = $InstallExe
$StartShortcut.WorkingDirectory = $InstallDirectory
$StartShortcut.Description = "APC Smart Control"
$StartShortcut.Save()

$UninstallShortcut = $Shell.CreateShortcut((Join-Path $StartMenuDirectory "Uninstall APC Smart Control.lnk"))
$UninstallShortcut.TargetPath = $UninstallCmd
$UninstallShortcut.WorkingDirectory = $env:TEMP
$UninstallShortcut.Description = "Uninstall APC Smart Control"
$UninstallShortcut.Save()

Write-Output "Installed to $InstallDirectory"
