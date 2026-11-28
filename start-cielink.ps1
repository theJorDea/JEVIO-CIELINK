param(
    [ValidateSet('silero', 'eleven-v4-turbo')]
    [string]$TtsEngine = 'silero',
    [switch]$NoRecording
)

$ErrorActionPreference = 'Stop'

$root = $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$voicePython = Join-Path $root 'voice-client\.venv\Scripts\python.exe'
$echo = Join-Path $root 'voice-client\.venv\Scripts\cielink-echo.exe'
$startedWindows = @()

function Require-File([string]$path, [string]$hint) {
    if (-not (Test-Path -LiteralPath $path)) {
        throw "Missing $path. $hint"
    }
}

Require-File $python 'Install the main project environment first.'
Require-File $voicePython 'Install the voice-client environment first.'
Require-File $echo 'Install the voice-client environment first.'

$device = (& $voicePython -c "import torch; print('cuda' if torch.cuda.is_available() else 'cpu')").Trim()

function Start-Terminal([string]$title, [string]$command) {
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes(
        "`$Host.UI.RawUI.WindowTitle = '$title'; Set-Location -LiteralPath '$root'; $command; exit `$LASTEXITCODE"
    ))
    $process = Start-Process powershell.exe -WorkingDirectory $root -ArgumentList @(
        '-NoExit', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', $encoded
    ) -PassThru
    $script:startedWindows += $process
    return $process
}

function Stop-StartedWindows {
    foreach ($process in @($script:startedWindows | Sort-Object Id -Descending)) {
        if ($process -and (Get-Process -Id $process.Id -ErrorAction SilentlyContinue)) {
            taskkill.exe /PID $process.Id /T /F 2>$null | Out-Null
        }
    }
}

function Test-Port([int]$port) {
    try {
        return [bool](Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction Stop)
    } catch {
        return $false
    }
}

function Wait-Port([int]$port, [int]$seconds = 30) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        if (Test-Port $port) { return }
        Start-Sleep -Milliseconds 250
    }
    throw "Service did not open port $port within $seconds seconds. Check its PowerShell window."
}

try {
    if ((Test-Port 8001) -or (Test-Port 5173)) {
        throw 'CIELINK needs ports 8001 and 5173. Close the existing local service before launching.'
    }

    if (-not (Test-Port 11434)) {
        $ollama = Get-Command ollama -ErrorAction SilentlyContinue
        if ($ollama) {
            Start-Terminal 'CIELINK Ollama' 'ollama serve'
            Start-Sleep -Seconds 2
        } else {
            Write-Warning 'Ollama не найден в PATH. LLM-ответы не заработают, пока Ollama не будет установлен и запущен.'
        }
    }

    $captureArg = if ($NoRecording) { '' } else { ' --record-review' }
    $recordingEnabled = if ($NoRecording) { '0' } else { '1' }
    $apiCommand = '$env:CIELINK_ALLOW_RAW_RECORDINGS = "{0}"; & "{1}" -m uvicorn cielink.api:app --host 127.0.0.1 --port 8001' -f $recordingEnabled, $python
    Start-Terminal 'CIELINK API' $apiCommand
    Wait-Port 8001

    Start-Terminal 'CIELINK Dashboard' 'Set-Location dashboard; npm.cmd run dev -- --port 5173 --strictPort'
    Wait-Port 5173
    Start-Process 'http://127.0.0.1:5173/' | Out-Null
    $reviewCommand = '$env:CIELINK_CALL_ANALYSIS = "0"; & "{0}" -m cielink.review --watch' -f $python
    Start-Terminal 'CIELINK Review' $reviewCommand | Out-Null

    Write-Host 'Dashboard: http://127.0.0.1:5173/'
    while ($true) {
        Write-Host "TTS: $TtsEngine. Local call recording: $(-not $NoRecording)."
        $liveCommand = '& "{0}" --device {1} --live --voice-url ws://127.0.0.1:8001/ws/voice --tts-engine {2} --no-tts-fallback{3}' -f $echo, $device, $TtsEngine, $captureArg
        $liveWindow = Start-Terminal 'CIELINK Live Voice' $liveCommand
        Wait-Process -InputObject $liveWindow -ErrorAction SilentlyContinue
        do {
            $next = (Read-Host 'Dashboard stays open. Enter: same voice, S: Silero, E: ElevenLabs, Q: quit').Trim().ToLowerInvariant()
        } until ($next -in '', 's', 'e', 'q')
        if ($next -eq 'q') { break }
        if ($next -eq 's') { $TtsEngine = 'silero' }
        if ($next -eq 'e') { $TtsEngine = 'eleven-v4-turbo' }
    }
} finally {
    Stop-StartedWindows
}
