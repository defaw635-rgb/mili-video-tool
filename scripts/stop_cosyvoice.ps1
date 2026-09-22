$ErrorActionPreference='Stop'
$root=Split-Path -Parent $PSScriptRoot
$env:PYTHONUTF8='1'
Push-Location $root
try {
  & (Join-Path $root 'runtime_test\python\Scripts\python.exe') -c "from app.tts_process import stop; print('TTS stopped:', stop())"
}
finally { Pop-Location }
