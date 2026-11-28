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

function Stop-ExistingService([int]$port, [string]$commandPattern) {
    $connections = @(Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue)
    foreach ($connection in $connections) {
        $process = Get-CimInstance Win32_Process -Filter "ProcessId=$($connection.OwningProcess)"
        if ($process -and $process.CommandLine -match $commandPattern) {
            taskkill.exe /PID $connection.OwningProcess /T /F 2>$null | Out-Null
        }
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
    # Do not silently reuse an older CIELINK API or dashboard process.
    Stop-ExistingService 8001 'cielink\.api:app'
    Stop-ExistingService 5173 'vite'

    if (-not (Test-Port 11434)) {
        $ollama = Get-Command ollama -ErrorAction SilentlyContinue
        if ($ollama) {
            Start-Terminal 'CIELINK Ollama' 'ollama serve'
            Start-Sleep -Seconds 2
        } else {
            Write-Warning 'Ollama не найден в PATH. LLM-ответы не заработают, пока Ollama не будет установлен и запущен.'
        }
    }

    $apiCommand = ([char]38) + ' "{0}" -m uvicorn cielink.api:app --host 127.0.0.1 --port 8001' -f $python
    Start-Terminal 'CIELINK API' $apiCommand
    Wait-Port 8001

    Start-Terminal 'CIELINK Dashboard' 'Set-Location dashboard; npm.cmd run dev'
    Wait-Port 5173
    Start-Process 'http://127.0.0.1:5173/' | Out-Null

    $liveCommand = ([char]38) + ' "{0}" --device {1} --live --voice-url ws://127.0.0.1:8001/ws/voice --tts-engine eleven-v4-turbo' -f $echo, $device
    $liveWindow = Start-Terminal 'CIELINK Live Voice' $liveCommand

    Write-Host ''
    Write-Host 'CIELINK started.' -ForegroundColor Green
    Write-Host 'Dashboard: http://127.0.0.1:5173/'
    Write-Host 'Live client is running in a separate PowerShell window.'
    Write-Host 'Close the live window or press Ctrl+C there to stop all services started by this script.'
    Wait-Process -Id $liveWindow.Id
} finally {
    Stop-StartedWindows
}
