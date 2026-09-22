$root=Split-Path -Parent $PSScriptRoot
Push-Location $root
try { & (Join-Path $root 'runtime_test\python\Scripts\python.exe') -c "import json; from app.tts_process import health; print(json.dumps(health(),ensure_ascii=False,indent=2))" } finally { Pop-Location }
