$ErrorActionPreference = "Stop"

$ProgramsDirectory = [System.IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA "Programs")).TrimEnd("\")
$InstallDirectory = [System.IO.Path]::GetFullPath((Join-Path $ProgramsDirectory "APC Smart Control")).TrimEnd("\")
$ExpectedPrefix = $ProgramsDirectory + [System.IO.Path]::DirectorySeparatorChar
if (-not $InstallDirectory.StartsWith($ExpectedPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Refusing to remove a folder outside the current user's Programs directory."
}

if (Get-Process -Name "APC Smart Control" -ErrorAction SilentlyContinue) {
    throw "Close APC Smart Control before uninstalling it."
}

$DesktopDirectory = [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::DesktopDirectory)
Remove-Item -LiteralPath (Join-Path $DesktopDirectory "APC Smart Control.lnk") -Force -ErrorAction SilentlyContinue

$ProgramsMenu = [System.IO.Path]::GetFullPath([System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::Programs)).TrimEnd("\")
$StartMenuDirectory = [System.IO.Path]::GetFullPath((Join-Path $ProgramsMenu "APC Smart Control")).TrimEnd("\")
$MenuPrefix = $ProgramsMenu + [System.IO.Path]::DirectorySeparatorChar
if (-not $StartMenuDirectory.StartsWith($MenuPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Refusing to remove a folder outside the current user's Start menu."
}
Remove-Item -LiteralPath $StartMenuDirectory -Recurse -Force -ErrorAction SilentlyContinue

if (Test-Path -LiteralPath $InstallDirectory) {
    Remove-Item -LiteralPath $InstallDirectory -Recurse -Force
}

Write-Output "Application files and shortcuts were removed. Calibration settings were kept."
