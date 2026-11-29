param(
    [ValidateSet('cpu', 'cu128')][string]$TorchBuild = 'cpu',
    [string]$EnvironmentPath = ''
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path $PSScriptRoot -Parent
if (-not $EnvironmentPath) { $EnvironmentPath = Join-Path $repo 'voice-client/.venv-jury' }
$voicePython = Join-Path $EnvironmentPath 'Scripts/python.exe'
Push-Location -LiteralPath $repo
try {
    if (-not (Test-Path -LiteralPath $voicePython)) {
        & uv venv --python 3.11 $EnvironmentPath
        if ($LASTEXITCODE) { throw 'Could not create Python 3.11 environment.' }
    }
    & uv pip install --python $voicePython --index-url "https://download.pytorch.org/whl/$TorchBuild" "torch==2.8.0+$TorchBuild" "torchaudio==2.8.0+$TorchBuild"
    if ($LASTEXITCODE) { throw 'PyTorch installation failed.' }
    & uv pip install --python $voicePython -c 'scripts/jury-voice-constraints.txt' -e './voice-client[asr,qwen-tts]' 'qwen-tts==0.1.1' 'torch==2.8.0' 'torchaudio==2.8.0' 'sounddevice>=0.5,<1' 'httpx>=0.27,<1' 'websockets>=15,<18' 'num2words>=0.5.14,<1'
    if ($LASTEXITCODE) { throw 'GigaAM / voice installation failed.' }
    & $voicePython -c "import torch, torchaudio, sounddevice, qwen_tts, gigaam; print('CUDA:', torch.cuda.is_available())"
    if ($LASTEXITCODE) { throw 'Could not import the voice runtime.' }
    if ($TorchBuild -eq 'cu128') {
        & $voicePython -c "import sys, torch; sys.exit(0 if torch.cuda.is_available() else 1)"
        if ($LASTEXITCODE) { throw 'CUDA is unavailable. Check the NVIDIA driver or install -TorchBuild cpu.' }
    }
    Write-Output "Voice Python: $voicePython"
} finally {
    Pop-Location
}
