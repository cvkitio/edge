# Windows release test, run on the test VM by release/targets/windows.sh:
#   powershell -NoProfile -ExecutionPolicy Bypass -File windows-test.ps1 -Zip <zip> -Name <bundle folder>
# Unpacks the zip the way a user does, runs the launcher, the smoke test and 90 s of `cvkit.cmd demo`.
param([Parameter(Mandatory)][string]$Zip, [Parameter(Mandatory)][string]$Name)
$ErrorActionPreference = 'Continue'   # native stderr (GStreamer warnings) must not abort; exit codes are checked
Set-Location $PSScriptRoot
Expand-Archive -Force $Zip -DestinationPath . -ErrorAction Stop
$b = Join-Path $PSScriptRoot $Name
"unpacked: {0:N0} MB" -f ((Get-ChildItem -Recurse $b | Measure-Object -Property Length -Sum).Sum / 1MB)

# 1. The launcher, as a user runs it
& "$b\cvkit.cmd" paths
if ($LASTEXITCODE -ne 0) { throw "cvkit.cmd paths failed ($LASTEXITCODE)" }

# 2. Smoke test: the service on the sample video with the bundled nats-server; a detection event on NATS
& "$b\python\python.exe" -I smoke.py --bundle $b --timeout 600
$smoke = $LASTEXITCODE

# 3. cvkit.cmd demo for 90 s, as a user would try it first
$env:CVKIT_CONFIG_DIR = Join-Path $PSScriptRoot 'demo-config'
$env:CVKIT_DATA_DIR = Join-Path $PSScriptRoot 'demo-data'
$p = Start-Process -FilePath "$b\cvkit.cmd" -ArgumentList 'demo' -RedirectStandardOutput demo-out.txt `
     -RedirectStandardError demo-err.txt -PassThru -WindowStyle Hidden
Start-Sleep -Seconds 90
# Stop what the demo started (cmd.exe running cvkit.cmd, python.exe, nats-server.exe), not this script,
# whose own command line also names the bundle.
Get-CimInstance Win32_Process |
  Where-Object { $_.ProcessId -ne $PID -and ($_.ExecutablePath -like "$b\*" -or $_.CommandLine -like "*$b\cvkit.cmd*") } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
"---- cvkit.cmd demo (90 s) ----"
$demo = Get-Content demo-out.txt, demo-err.txt
$demo | Select-String -Pattern 'start (person|car|bicycle)|summary|config|provider|ERROR|Traceback' |
  Select-Object -First 15 | ForEach-Object { $_.Line }
if ($smoke -ne 0) { throw "smoke test failed ($smoke)" }
if (-not ($demo | Select-String -Pattern 'start (person|car|bicycle)')) { throw "cvkit.cmd demo printed no detection" }
"WINDOWS TEST PASS"
exit 0
