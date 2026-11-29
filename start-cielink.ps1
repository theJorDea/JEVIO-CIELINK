param(
    [ValidateSet('silero', 'eleven-v4-turbo', 'eleven-flash-v2.5')]
    [string]$TtsEngine = 'eleven-v4-turbo',
    [switch]$NoRecording,
    [switch]$LiveAdvisor,
    [ValidateSet('rules', 'none', 'ollama', 'polza', 'openai-compatible')]
    [string]$ConversationProvider,
    [ValidateRange(1, 65535)][int]$ApiPort = 8001,
    [ValidateRange(1, 65535)][int]$DashboardPort = 5173,
    [ValidateRange(1, 2147483647)][int]$SilenceMs = 1200
)

$ErrorActionPreference = 'Stop'

$root = $PSScriptRoot
$python = if ($env:CIELINK_BACKEND_PYTHON) { $env:CIELINK_BACKEND_PYTHON } else { Join-Path $root '.venv\Scripts\python.exe' }
$voicePython = if ($env:CIELINK_VOICE_PYTHON) { $env:CIELINK_VOICE_PYTHON } else { Join-Path $root 'voice-client\.venv\Scripts\python.exe' }
$startedWindows = @()

function Require-File([string]$path, [string]$hint) {
    if (-not (Test-Path -LiteralPath $path)) {
        throw "Missing $path. $hint"
    }
}

Require-File $python 'Install the main project environment first.'
Require-File $voicePython 'Install the voice-client environment first.'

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
    if ($ApiPort -eq $DashboardPort -or (Test-Port $ApiPort) -or (Test-Port $DashboardPort)) {
        throw "Choose two free ports with -ApiPort and -DashboardPort. Requested $ApiPort and $DashboardPort."
    }
    if (-not $ConversationProvider) {
        Push-Location -LiteralPath $root
        try {
            $ConversationProvider = (& $python -c "import cielink.api; from cielink.voice_llm import VoiceLLM; print(VoiceLLM.configured_provider())")
            if ($LASTEXITCODE) { throw 'Could not read the voice backend configuration.' }
        } finally {
            Pop-Location
        }
    }

    if ($ConversationProvider -eq 'ollama' -and -not (Test-Port 11434)) {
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
    $apiSettings = @('$env:CIELINK_LLM_PROVIDER = "{0}"' -f $ConversationProvider)
    if ($LiveAdvisor) { $apiSettings += '$env:CIELINK_LIVE_ADVISOR = "1"' }
    if ($LiveAdvisor -or $ConversationProvider -eq 'polza') {
        $apiSettings += @'
$advisorKeyPath = Join-Path (Get-Location).Path 'local-data/advisor-polza-key.dpapi'
if (-not ($env:CIELINK_ADVISOR_POLZA_API_KEY -or $env:POLZA_API_KEY) -and (Test-Path -LiteralPath $advisorKeyPath)) {
    $advisorSecret = (Get-Content -Raw -LiteralPath $advisorKeyPath).Trim() | ConvertTo-SecureString
    $env:CIELINK_ADVISOR_POLZA_API_KEY = [System.Net.NetworkCredential]::new('', $advisorSecret).Password
}
'@
    }
    $apiCommand = '$env:CIELINK_ALLOW_RAW_RECORDINGS = "{0}"{3}{1}{3}& "{2}" -m uvicorn cielink.api:app --host 127.0.0.1 --port {4}' -f $recordingEnabled, ($apiSettings -join [Environment]::NewLine), $python, [Environment]::NewLine, $ApiPort
    Start-Terminal 'CIELINK API' $apiCommand
    Wait-Port $ApiPort

    $dashboardCommand = '$env:CIELINK_DASHBOARD_API = "http://127.0.0.1:{0}"; $env:CIELINK_DASHBOARD_REVIEW_API = $env:CIELINK_DASHBOARD_API; Set-Location dashboard; npm.cmd run dev -- --port {1} --strictPort' -f $ApiPort, $DashboardPort
    Start-Terminal 'CIELINK Dashboard' $dashboardCommand
    Wait-Port $DashboardPort
    Start-Process "http://127.0.0.1:$DashboardPort/" | Out-Null
    $reviewCommand = '$env:CIELINK_CALL_ANALYSIS = "0"; & "{0}" -m cielink.review --watch' -f $python
    Start-Terminal 'CIELINK Review' $reviewCommand | Out-Null

    Write-Host "Dashboard: http://127.0.0.1:$DashboardPort/"
    while ($true) {
        Write-Host "TTS: $TtsEngine. Local call recording: $(-not $NoRecording)."
        $liveCommand = '$env:PYTHONPATH = (Join-Path (Get-Location).Path "voice-client/src") + [IO.Path]::PathSeparator + $env:PYTHONPATH; & "{0}" -m cielink_asr.echo --device {1} --live --voice-url ws://127.0.0.1:{4}/ws/voice --tts-engine {2} --no-tts-fallback --silence-ms {5}{3}' -f $voicePython, $device, $TtsEngine, $captureArg, $ApiPort, $SilenceMs
        $liveWindow = Start-Terminal 'CIELINK Live Voice' $liveCommand
        Wait-Process -InputObject $liveWindow -ErrorAction SilentlyContinue
        do {
            $next = (Read-Host 'Dashboard stays open. Enter: same voice, S: Silero, E: Turbo, F: Flash, Q: quit').Trim().ToLowerInvariant()
        } until ($next -in '', 's', 'e', 'f', 'q')
        if ($next -eq 'q') { break }
        if ($next -eq 's') { $TtsEngine = 'silero' }
        if ($next -eq 'e') { $TtsEngine = 'eleven-v4-turbo' }
        if ($next -eq 'f') { $TtsEngine = 'eleven-flash-v2.5' }
    }
} finally {
    Stop-StartedWindows
}
