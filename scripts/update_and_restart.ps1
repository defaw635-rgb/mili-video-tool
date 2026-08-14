$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
$taskName = "MIXFLOW-Intranet-Server"
$python = Join-Path $root "runtime\python\python.exe"
$database = Join-Path $root "data\mixer_web.db"
$checker = Join-Path $PSScriptRoot "check_active_jobs.py"
$git = "C:\Program Files\Git\cmd\git.exe"

foreach ($required in @($python, $checker, $git, (Join-Path $root "ffmpeg.exe"), (Join-Path $root "ffprobe.exe"))) {
    if (-not (Test-Path -LiteralPath $required)) {
        throw "Required deployment file is missing: $required"
    }
}

$activeJobs = [int](& $python $checker $database)
if ($LASTEXITCODE -ne 0) {
    throw "Failed to inspect active jobs. Nothing was updated."
}
if ($activeJobs -gt 0) {
    throw "There are $activeJobs active video jobs. Wait for them to finish before updating."
}

$trackedChanges = @(& $git -C $root status --porcelain --untracked-files=no)
if ($LASTEXITCODE -ne 0) {
    throw "This folder is not a valid Git repository."
}
if ($trackedChanges.Count -gt 0) {
    throw "Tracked files have local changes. Commit or restore them before updating."
}

Write-Host "Pulling the latest main branch..."
& $git -C $root pull --ff-only origin main
if ($LASTEXITCODE -ne 0) {
    throw "git pull failed. The current website was left running."
}

Push-Location $root
try {
    & $python -m compileall -q app core scripts
    if ($LASTEXITCODE -ne 0) {
        throw "Python compile check failed. The current website was not restarted."
    }
    & $python -c "from app.main import create_app; create_app(); print('IMPORT_OK')"
    if ($LASTEXITCODE -ne 0) {
        throw "Application import check failed. The current website was not restarted."
    }
} finally {
    Pop-Location
}

$task = Get-ScheduledTask -TaskName $taskName -ErrorAction Stop
$taskRoot = [string]$task.Actions[0].WorkingDirectory
if (-not [string]::Equals($taskRoot.TrimEnd('\'), $root.TrimEnd('\'), [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "The Windows task points to a different folder: $taskRoot"
}

Write-Host "Restarting MIXFLOW..."
Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
Start-Sleep -Seconds 2
Start-ScheduledTask -TaskName $taskName

$port = 8000
$configPath = Join-Path $root "server_config.json"
if (Test-Path -LiteralPath $configPath) {
    $config = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json
    if ($config.port) { $port = [int]$config.port }
}

$deadline = (Get-Date).AddSeconds(30)
$statusCode = "000"
do {
    Start-Sleep -Seconds 1
    $statusCode = & curl.exe -s -o NUL -w "%{http_code}" "http://127.0.0.1:$port/health"
} while ($statusCode -ne "200" -and (Get-Date) -lt $deadline)

if ($statusCode -ne "200") {
    throw "The updated website did not become healthy within 30 seconds. Check logs/server/server.log."
}

Write-Host "Update and restart completed successfully."
Write-Host "Local URL: http://127.0.0.1:$port"

