$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ProjectRoot

$VenvDirectory = Join-Path $ProjectRoot ".venv"
$Python = Join-Path $VenvDirectory "Scripts\python.exe"
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    $SystemPython = (Get-Command python -ErrorAction Stop).Source
    & $SystemPython -m venv $VenvDirectory
    if ($LASTEXITCODE -ne 0) { throw "Could not create the project's Python environment." }
}

& $Python -m pip install -r requirements-build.txt
if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed." }

$VersionLine = Select-String -LiteralPath "src\apc_smart\app.py" -Pattern '^APP_VERSION = "([^"]+)"$' | Select-Object -First 1
if (-not $VersionLine) { throw "Could not read APP_VERSION from src\apc_smart\app.py." }
$AppVersion = $VersionLine.Matches[0].Groups[1].Value
$BuildName = "APC Smart Control $AppVersion"
$PanelPhoto = Join-Path $ProjectRoot "assets\sua1000i_panel.jpg"

& $Python -m PyInstaller --noconfirm --clean --onefile --windowed --name $BuildName --distpath "dist" --workpath "build\pyinstaller\$BuildName" --specpath "build" --paths "src" --add-data "$PanelPhoto;assets" "main.py"
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }

$BuiltExe = Join-Path $ProjectRoot "dist\$BuildName.exe"
$PackageRoot = Join-Path $ProjectRoot "build\packages\$AppVersion"
$PortableStage = Join-Path $PackageRoot "portable"
$SetupStage = Join-Path $PackageRoot "setup"
New-Item -ItemType Directory -Path $PortableStage, $SetupStage -Force | Out-Null

Copy-Item -LiteralPath $BuiltExe -Destination (Join-Path $PortableStage "APC Smart Control.exe") -Force
Copy-Item -LiteralPath "packaging\portable.ini.example" -Destination (Join-Path $PortableStage "portable.ini") -Force
Copy-Item -LiteralPath "packaging\PORTABLE.txt" -Destination (Join-Path $PortableStage "README.txt") -Force

Copy-Item -LiteralPath $BuiltExe -Destination (Join-Path $SetupStage "APC Smart Control.exe") -Force
Copy-Item -LiteralPath "packaging\Install.cmd", "packaging\Install.ps1", "packaging\Uninstall.cmd", "packaging\Uninstall.ps1", "packaging\INSTALL.txt" -Destination $SetupStage -Force

$PortableArchive = Join-Path $ProjectRoot "dist\$BuildName Portable.zip"
$SetupArchive = Join-Path $ProjectRoot "dist\$BuildName Setup.zip"
Compress-Archive -Path (Join-Path $PortableStage "*") -DestinationPath $PortableArchive -Force
Compress-Archive -Path (Join-Path $SetupStage "*") -DestinationPath $SetupArchive -Force

Write-Host ""
Write-Host "Built: $BuiltExe"
Write-Host "Portable package: $PortableArchive"
Write-Host "Setup package: $SetupArchive"
