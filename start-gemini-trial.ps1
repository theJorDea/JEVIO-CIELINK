param([switch]$ReviewAudio, [switch]$AnalyzeNewCalls)
$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
$previous = $env:POLZA_API_KEY
$oldAudio = $env:CIELINK_ALLOW_RAW_RECORDINGS
$oldAnalysis = $env:CIELINK_CALL_ANALYSIS
$oldDialogue = $env:CIELINK_TRIAL_REMOTE_DIALOGUE
try {
    $env:CIELINK_TRIAL_REMOTE_DIALOGUE = '1'
    if ($ReviewAudio) { $env:CIELINK_ALLOW_RAW_RECORDINGS = '1' }
    if ($AnalyzeNewCalls) { $env:CIELINK_CALL_ANALYSIS = '1' }
    if (-not $env:POLZA_API_KEY) {
        $secret = Read-Host 'Polza API key' -AsSecureString
        if (-not $secret.Length) { throw 'API key required for Gemini dialogue.' }
        $env:POLZA_API_KEY = [System.Net.NetworkCredential]::new('', $secret).Password
    }
    & .\.venv\Scripts\python.exe -m uvicorn cielink.gemini_trial:app --host 127.0.0.1 --port 8011
} finally {
    $env:POLZA_API_KEY = $previous
    $env:CIELINK_ALLOW_RAW_RECORDINGS = $oldAudio
    $env:CIELINK_CALL_ANALYSIS = $oldAnalysis
    $env:CIELINK_TRIAL_REMOTE_DIALOGUE = $oldDialogue
    Pop-Location
}
