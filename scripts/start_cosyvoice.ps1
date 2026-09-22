$ErrorActionPreference='Stop'
$root=Split-Path -Parent $PSScriptRoot
Push-Location $root
try { & (Join-Path $root 'runtime_test\python\Scripts\python.exe') -c "from app.tts_process import start; print(start())"; if($LASTEXITCODE -ne 0){throw 'TTS start failed'} } finally { Pop-Location }
