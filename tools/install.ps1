<#
.SYNOPSIS
  Set up no-net-code-query on this machine. Run once after cloning: double-click install.cmd in the repo folder, or
  from a terminal  .\install.cmd [options below]  (it runs this script in Windows PowerShell).

  Everything stays inside this repo folder (git-ignored):
    .venv\              Python environment
    cache\models\hf\    Nemotron weights (pinned)     cache\tools\   pip cache, parsers
    cache\db\           indexes                       cache\logs\    logs
    .env                your settings (written by the interactive step)

  At the end it starts nncq in the background and opens the dashboard (a short guided tour, then Add a codebase).
  When an agent (Copilot CLI, Claude Code, ...) later starts nncq itself, that copy takes over from the background one.

.PARAMETER Lite        Lite mode: no torch, no models, no GPU (~150 MB instead of ~14 GB). Keyword search, the
                      symbol graph and the data cross-reference only. Run again with -Full later to upgrade in place.
.PARAMETER Full        Full mode: CUDA torch and the two models (~14 GB, NVIDIA GPU): adds meaning search.
                      Neither -Lite nor -Full: asked (default: the current mode, else full with an NVIDIA GPU, else
                      lite); with -Yes the default is taken.
.PARAMETER Cpu         Full mode on CPU-only torch (no NVIDIA GPU; indexing will be very slow).
.PARAMETER Agents      Set up these agents without asking: copilot,claude,vs (MCP server + nncq-user skill).
.PARAMETER Python      Base interpreter for the venv (3.11-3.13); stops with an error if it is unusable. Default: the
                      first usable of py -3.12 / -3.13 / -3.11, every python on PATH, then a Python this script
                      downloaded earlier (cache\tools\python). If none is usable it offers to download Python 3.12
                      (standalone uv into cache\tools\uv; no admin rights, nothing written outside the repo).
                      Deleting cache\tools\python then breaks .venv: run install.cmd again.
.PARAMETER SeedModels  A Hugging Face hub cache dir that already holds the Nemotron models: copy, don't download.
.PARAMETER Yes         Accept defaults for every prompt (non-interactive).
.PARAMETER EnvOnly     Only create .venv and install nncq; skip `nncq install` (no .env, models, workspace or agents).
                      demo\demo.cmd uses this on first run.
.PARAMETER NoStart     Don't start the background server or open the dashboard at the end.
#>
param(
  [switch]$Lite,
  [switch]$Full,
  [switch]$Cpu,
  [string]$Agents = "",
  [string]$Python = "",
  [string]$SeedModels = "",
  [switch]$Yes,
  [switch]$EnvOnly,
  [switch]$NoStart
)
$ErrorActionPreference = "Stop"
# what this script sets in $env: is put back when it ends (Done), however it ends: run directly in a pwsh session it
# would otherwise stay there, and everything started from that terminal later (agents, their nncq, a browser) would
# keep temp files inside this folder, which then can't be deleted
$EnvKeep = @{}
foreach ($k in "TEMP", "TMP", "PIP_CACHE_DIR", "PIP_DISABLE_PIP_VERSION_CHECK", "PIP_PREFER_BINARY", "HF_HOME",
               "UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "UV_PYTHON_BIN_DIR") {
  $EnvKeep[$k] = [Environment]::GetEnvironmentVariable($k, "Process")
}
function Restore-Env {
  foreach ($k in $EnvKeep.Keys) { [Environment]::SetEnvironmentVariable($k, $EnvKeep[$k], "Process") }
}
$Root = Split-Path $PSScriptRoot -Parent          # this script lives in tools\; everything else is relative to the repo
Set-Location $Root

# double-clicked (Explorer -> cmd -> this): keep the window open at the end, so the result can be read
$Clicked = $false
try {
  $me = Get-CimInstance Win32_Process -Filter "ProcessId=$PID"
  $cmd = Get-CimInstance Win32_Process -Filter "ProcessId=$($me.ParentProcessId)"
  $up = Get-CimInstance Win32_Process -Filter "ProcessId=$($cmd.ParentProcessId)"
  $Clicked = $cmd.Name -eq "cmd.exe" -and $up -and $up.Name -eq "explorer.exe"
} catch { }
function Done([int]$code) {
  Restore-Env
  if ($Clicked) {
    Write-Host ""
    Read-Host $(if ($code) { "Install failed (exit $code). Press Enter to close" } else { "Done. Press Enter to close" }) | Out-Null
  }
  exit $code
}
trap { Write-Host "!! $_" -ForegroundColor Red; Done 1 }

if ($Lite -and ($Full -or $Cpu)) { throw "-Lite does not go with -Full / -Cpu" }
if ($Cpu) { $Full = $true }
if (-not $Lite -and -not $Full) {
  # a double-click can't pass -Lite / -Full: ask, defaulting to the current mode, else to what this machine can run
  $envFile = Join-Path $Root ".env"
  $cur = if (Test-Path $envFile) {
    (Get-Content $envFile | Where-Object { $_ -match '^\s*NNCQ_MODE\s*=\s*(lite|full)\b' } | Select-Object -Last 1) -replace '^\s*NNCQ_MODE\s*=\s*(\w+).*$', '$1'
  } else { "" }
  $gpu = [bool](Get-Command nvidia-smi -ErrorAction SilentlyContinue)
  $dv = if ($cur) { $cur } elseif ($gpu) { "full" } else { "lite" }
  $mode = $dv
  if (-not $Yes -and -not [Console]::IsInputRedirected) {
    Write-Host ""
    Write-Host "  Search mode: how nncq finds code for a question$(if ($cur) { " (now: $cur)" })"
    Write-Host "    1) lite  keywords + symbol graph; any machine, ~150 MB$(if ($dv -eq 'lite') { '   <- default' })"
    Write-Host "    2) full  adds meaning search (embeddings, reranker); NVIDIA GPU, ~14 GB$(if ($dv -eq 'full') { '   <- default' })$(if (-not $gpu) { ' (no NVIDIA GPU found)' })"
    while ($true) {
      $a = (Read-Host "    [$dv]").Trim().ToLower()
      if (-not $a) { break }
      if ($a -in "1", "lite") { $mode = "lite"; break }
      if ($a -in "2", "full") { $mode = "full"; break }
      Write-Host "    1 or 2 (lite or full)"
    }
  }
  if ($mode -eq "lite") { $Lite = $true } else { $Full = $true }
}

$env:PIP_CACHE_DIR = Join-Path $Root "cache\tools\pip"
$env:PIP_DISABLE_PIP_VERSION_CHECK = "1"
$env:PIP_PREFER_BINARY = "1"
$env:HF_HOME = Join-Path $Root "cache\models\hf"
# keep build/temp files inside the repo too
$Tmp = Join-Path $Root "cache\tmp"
New-Item -ItemType Directory -Force $Tmp | Out-Null
$env:TMP = $Tmp; $env:TEMP = $Tmp

# Windows PowerShell 5.1 turns a native command's stderr into an ErrorRecord; with $ErrorActionPreference = "Stop" that
# kills the script even under 2>$null (py -3.12 with no 3.12 installed did exactly that). Every probe goes through here.
function Invoke-Probe([string]$Exe, [string[]]$ArgList) {
  $ErrorActionPreference = "Continue"   # function scope only
  try {
    $out = & $Exe @ArgList 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    return (@($out) | Where-Object { $_ } | Select-Object -Last 1)
  } catch { return $null }
}

# "3.12" if $Exe is a real Python 3.11-3.13, else $null (with the reason in $script:PyWhy)
function Get-OkPyVersion([string]$Exe) {
  $script:PyWhy = ""
  if (-not $Exe -or -not (Test-Path -LiteralPath $Exe -PathType Leaf)) { $script:PyWhy = "not found"; return $null }
  # the Microsoft Store alias (WindowsApps\python.exe) is a stub that only offers to install Python
  if ($Exe -like "*\WindowsApps\*") { $script:PyWhy = "Microsoft Store stub"; return $null }
  $v = Invoke-Probe $Exe @("-c", "import sys;print('%d.%d' % sys.version_info[:2])")
  if (-not $v -or $v -notmatch '^\d+\.\d+$') { $script:PyWhy = "does not run"; return $null }
  if ([version]$v -lt [version]"3.11" -or [version]$v -ge [version]"3.14") { $script:PyWhy = "is $v"; return $null }
  return $v
}

$PyHome = Join-Path $Root "cache\tools\python"
function Find-RepoPython {
  if (-not (Test-Path $PyHome)) { return $null }
  foreach ($d in Get-ChildItem $PyHome -Directory -Filter "cpython-3.1*" -ErrorAction SilentlyContinue | Sort-Object Name -Descending) {
    $exe = Join-Path $d.FullName "python.exe"
    if (Get-OkPyVersion $exe) { return $exe }
  }
  return $null
}

# Python 3.12 into cache\tools\python via a pinned standalone uv in cache\tools\uv: no admin, no registry, no PATH,
# nothing under %USERPROFILE%.
function Install-RepoPython {
  $UvVer = "0.13.11"
  $arch = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
  if ($arch -eq "ARM64") {
    $triple = "aarch64-pc-windows-msvc"; $sha = "5713e09f307eca35e4dbf01decf0890938286837746995b43c818f2ad9930ab0"
  } else {
    $triple = "x86_64-pc-windows-msvc";  $sha = "a3d41202a941be98284f1bd00dd469e9a2450e2207885b1db85b8680ba843b8b"
  }
  $UvDir = Join-Path $Root "cache\tools\uv"
  $Uv = Join-Path $UvDir "uv.exe"
  if (-not (Test-Path $Uv)) {
    New-Item -ItemType Directory -Force $UvDir | Out-Null
    $zip = Join-Path $Tmp "uv-$triple.zip"
    $url = "https://github.com/astral-sh/uv/releases/download/$UvVer/uv-$triple.zip"
    Write-Host "== downloading uv $UvVer : $url"
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    $pp = $ProgressPreference; $ProgressPreference = "SilentlyContinue"   # 5.1's progress bar makes the download crawl
    try { Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing } finally { $ProgressPreference = $pp }
    $got = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLower()
    if ($got -ne $sha) { Remove-Item $zip -Force; throw "uv download checksum mismatch (got $got, want $sha)" }
    Expand-Archive -Path $zip -DestinationPath $UvDir -Force
    Remove-Item $zip -Force
    if (-not (Test-Path $Uv)) { throw "uv.exe missing after extracting $url" }
  }
  $env:UV_CACHE_DIR = Join-Path $UvDir "cache"
  $env:UV_PYTHON_INSTALL_DIR = $PyHome
  $env:UV_PYTHON_BIN_DIR = Join-Path $PyHome "bin"   # belt and braces: --no-bin already keeps it off ~\.local\bin
  Write-Host "== installing Python 3.12 into $PyHome"
  # uv reports progress on stderr: same 5.1 trap as Invoke-Probe, and stdout must not leak into the return value
  $eap = $ErrorActionPreference; $ErrorActionPreference = "Continue"
  try {
    & $Uv python install 3.12 --install-dir $PyHome --no-bin --no-registry 2>&1 | ForEach-Object { "   $_" } | Out-Host
    $rc = $LASTEXITCODE
  } finally { $ErrorActionPreference = $eap }
  if ($rc) { throw "uv python install 3.12 failed (exit $rc)" }
  $exe = Find-RepoPython
  if (-not $exe) { throw "Python 3.12 not found under $PyHome after install" }
  return $exe
}

if ($Python) {
  $ver = Get-OkPyVersion $Python
  if (-not $ver) { throw "-Python $Python is unusable ($script:PyWhy); need Python 3.11-3.13." }
} else {
  $seen = @{}
  $cands = New-Object System.Collections.Generic.List[string]
  if (Get-Command py -ErrorAction SilentlyContinue) {
    foreach ($v in "3.12", "3.13", "3.11") {
      $p = Invoke-Probe "py" @("-$v", "-c", "import sys;print(sys.executable)")
      if ($p) { $cands.Add($p) }
    }
  }
  foreach ($n in "python", "python3") {
    foreach ($c in @(Get-Command $n -CommandType Application -All -ErrorAction SilentlyContinue)) { $cands.Add($c.Source) }
  }
  foreach ($c in $cands) {
    if ($seen.ContainsKey($c)) { continue }; $seen[$c] = 1
    $ver = Get-OkPyVersion $c
    if ($ver) { $Python = $c; break }
    Write-Host "   skipping $c ($script:PyWhy)"
  }
  if (-not $Python) { $Python = Find-RepoPython }
  if (-not $Python) {
    Write-Host "No Python 3.11-3.13 found (py launcher, PATH, $PyHome)."
    $ok = $Yes
    if (-not $ok) {
      $a = Read-Host "Download Python 3.12 into this repo (cache\tools\python, ~60 MB, no admin)? [Y/n]"
      $ok = (-not $a) -or ($a -match '^[yY]')
    }
    if (-not $ok) { throw "Python 3.11-3.13 required. Install one, pass -Python <path>, or re-run and accept the download." }
    $Python = Install-RepoPython
  }
  $ver = Get-OkPyVersion $Python
  if (-not $ver) { throw "Python at $Python is unusable ($script:PyWhy)." }
}
Write-Host "== base python $ver : $Python"

$Py = Join-Path $Root ".venv\Scripts\python.exe"
if (Test-Path $Py) {
  # a running nncq from this .venv (the background server from the last install, `nncq start`) holds its files open:
  # pip could not replace them on Windows. An agent's own copy (stdio) is left alone; it reconnects after a restart.
  $stopped = Invoke-Probe $Py @("-m", "nncq", "stop")
  if ($stopped) { Write-Host "== $stopped" }
}
if (-not (Test-Path $Py)) {
  Write-Host "== creating .venv"
  & $Python -m venv (Join-Path $Root ".venv"); if ($LASTEXITCODE) { throw "venv creation failed" }
}

& $Py -m pip install --upgrade pip --quiet
if ($Lite) {
  Write-Host "== lite mode: skipping torch and models"
  $Extras = ".[dev]"
} else {
  Write-Host "== installing torch ($(if ($Cpu) {'cpu'} else {'cuda 12.8'}))"
  $TorchIndex = if ($Cpu) { "https://download.pytorch.org/whl/cpu" } else { "https://download.pytorch.org/whl/cu128" }
  # the local version (+cpu / +cu128) is pinned so re-running with or without -Cpu swaps the build
  $Torch = "torch==2.11.0+$(if ($Cpu) {'cpu'} else {'cu128'})"
  & $Py -m pip install $Torch --index-url $TorchIndex --quiet; if ($LASTEXITCODE) { throw "torch install failed" }
  $Extras = ".[gpu,dev]"
}

Write-Host "== installing nncq"
& $Py -m pip install -e $Extras --quiet; if ($LASTEXITCODE) { throw "nncq install failed" }
# nncq.cmd next to install.cmd: the one command from here on (.\nncq status, from anywhere by its full path). It
# finds this folder's environment itself; if that is gone or broken it says to run install.cmd again.
$NncqCmd = @(                    # goto, not an if ( ) block: a folder path with ")" in it would end the block
  '@echo off',
  'rem nncq: written by install.cmd. Usage: nncq ^<command^> (nncq --help). Works from any folder.',
  'if exist "%~dp0.venv\Scripts\nncq.exe" goto run',
  'echo nncq is not installed in "%~dp0", or the install is broken: run install.cmd there. 1>&2',
  'exit /b 1',
  ':run',
  '"%~dp0.venv\Scripts\nncq.exe" %*',
  'exit /b %ERRORLEVEL%'
)
[IO.File]::WriteAllText((Join-Path $Root "nncq.cmd"), (($NncqCmd -join "`r`n") + "`r`n"), [Text.Encoding]::ASCII)
Write-Host "   nncq.cmd: your nncq command (.\nncq status, .\nncq stop --all, .\nncq --help)"
if ($EnvOnly) { Done 0 }

$initArgs = @("-m", "nncq", "install")
if ($Lite) { $initArgs += "--lite" } else { $initArgs += "--full" }
if ($Agents) { $initArgs += @("--agents", $Agents) }
if ($SeedModels) { $initArgs += @("--seed-models", $SeedModels) }
if ($Yes) { $initArgs += "--yes" }
if ($NoStart) { $initArgs += "--no-start" }
Restore-Env        # nncq install needs none of it, and the server and browser it starts inherit its environment
& $Py @initArgs
Done $LASTEXITCODE
