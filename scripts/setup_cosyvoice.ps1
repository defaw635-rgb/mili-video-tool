param([switch]$SkipModel, [ValidateSet('huggingface','modelscope')][string]$Source='huggingface')
$ErrorActionPreference='Stop'
$root=Split-Path -Parent $PSScriptRoot
$env:PYTHONUTF8='1'
$env:PIP_DISABLE_PIP_VERSION_CHECK='1'
$envDir=Join-Path $root 'runtime_voice\smartcut-cosyvoice'
$python=Join-Path $envDir 'Scripts\python.exe'
$repo=Join-Path $root 'runtime_voice\CosyVoice'
if (-not(Test-Path $python)) {
  $candidate=@("$env:LOCALAPPDATA\Programs\Python\Python310\python.exe", "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe") | Where-Object {Test-Path $_} | Select-Object -First 1
  if(-not $candidate){throw 'Python 3.10 / 3.11 required; system Python was not modified.'}
  & $candidate -m venv $envDir
  if($LASTEXITCODE -ne 0){throw 'Could not create isolated CosyVoice environment'}
}
if(-not(Test-Path (Join-Path $repo '.git'))) {
  git clone --depth 1 --recurse-submodules --shallow-submodules https://github.com/QwenAudio/CosyVoice.git $repo
  if($LASTEXITCODE -ne 0){throw 'Official source download failed. Rerun to resume.'}
}
git -C $repo fetch --depth 1 origin 074ca6dc9e80a2f424f1f74b48bdd7d3fea531cc
if($LASTEXITCODE -ne 0){throw 'Could not fetch tested official revision'}
git -C $repo checkout --detach 074ca6dc9e80a2f424f1f74b48bdd7d3fea531cc
if($LASTEXITCODE -ne 0){throw 'Could not select tested official revision'}
git -C $repo submodule update --init --recursive
if($LASTEXITCODE -ne 0){throw 'Matcha-TTS submodule download failed'}
& $python -m pip install --no-cache-dir 'pip<26' 'setuptools<81' wheel
if($LASTEXITCODE -ne 0){throw 'pip initialization failed'}
& $python -m pip install --no-cache-dir torch==2.3.1 torchaudio==2.3.1 --index-url https://download.pytorch.org/whl/cu121
if($LASTEXITCODE -ne 0){throw 'CUDA PyTorch install failed'}
& $python -m pip install --no-cache-dir --no-build-isolation -r (Join-Path $root 'requirements_cosyvoice.txt')
if($LASTEXITCODE -ne 0){throw 'CosyVoice inference dependencies install failed'}
if(-not $SkipModel){ & $python (Join-Path $PSScriptRoot 'download_cosyvoice.py') --source $Source; if($LASTEXITCODE -ne 0){throw 'Model download failed; rerun to resume'} }
Write-Host 'CosyVoice environment is ready.'
