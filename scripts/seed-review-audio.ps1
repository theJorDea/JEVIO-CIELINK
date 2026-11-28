# Creates one explicitly synthetic QA call; never reads a microphone or customer data.
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
Push-Location (Join-Path $PSScriptRoot '..')
try {
    $python = '.\.venv\Scripts\python.exe'
    $root = if ($env:CIELINK_RECORDINGS_DIR) { $env:CIELINK_RECORDINGS_DIR } else { 'local-data/recordings' }
    $id = 'demo-review-audio-v1'
    & $python -c "import sys; from cielink.review import ReviewStore; sys.exit(0 if ReviewStore().detail('demo-review-audio-v1') is None else 10)"
    if ($LASTEXITCODE -eq 10) { Write-Host 'Synthetic demo already exists.'; return }
    if ($LASTEXITCODE -ne 0) { throw 'Review database unavailable.' }
    $lines = @(
        @('caller', 'Здравствуйте! Хочу подключить домашний интернет.'),
        @('agent', 'Здравствуйте! Назовите улицу и номер дома, пожалуйста.'),
        @('caller', 'Улица Пушкина, дом один, корпус три. Ой, простите, корпус пять.'),
        @('agent', 'Проверила: улица Пушкина, дом один, корпус пять. Подключение доступно.'),
        @('caller', 'А сколько платить в месяц?'),
        @('agent', 'Тысяча семьсот рублей в месяц.'),
        @('caller', 'Спасибо, пока подумаю.')
    )
    $dir = New-Item -Force -ItemType Directory -Path (Join-Path $root $id)
    $synth = New-Object -ComObject SAPI.SpVoice
    $ru = @($synth.GetVoices() | Where-Object { $_.GetDescription() -match 'Irina|Russian' })
    if (!$ru) { throw 'Install a Russian SAPI voice first.' }
    $synth.Voice = $ru[0]
    $manifest = @()
    for ($i = 0; $i -lt $lines.Count; $i++) {
        $role, $text = $lines[$i]
        $file = "$i.wav"
        $wav = New-Object -ComObject SAPI.SpFileStream
        try {
            $wav.Open((Join-Path $dir.FullName $file), 3)
            $synth.AudioOutputStream = $wav
            $synth.Rate = if ($role -eq 'agent') { 1 } else { 0 }
            $null = $synth.Speak($text)
        } finally { $wav.Close() }
        $manifest += @{role=$role; text=$text; file=$file}
    }
    $manifest | ConvertTo-Json | Set-Content (Join-Path $dir.FullName 'script.json') -Encoding utf8
    @'
import json, os, wave, asyncio
from pathlib import Path
from cielink.review import ReviewStore
from cielink.gemini_address import check_address
sid = 'demo-review-audio-v1'
root = Path(os.getenv('CIELINK_RECORDINGS_DIR', 'local-data/recordings'))
lines = json.loads((root/sid/'script.json').read_text(encoding='utf-8-sig'))
store = ReviewStore(); store.start_session(sid); offset = 300
for item in lines:
    path = Path(sid)/item['file']; text = item['text']; role = item['role']
    with wave.open(str(root/path)) as audio:
        duration = round(1000 * audio.getnframes() / audio.getframerate())
    store.add_track(sid, role, path, offset)
    if role == 'caller':
        store.append_event(sid,'final',offset,text)
    else:
        store.append_event(sid,'reply_generated',offset-100,text)
        store.append_event(sid,'playback_started',offset,None)
        store.append_event(sid,'playback_ended',offset+duration,text)
    offset += duration + 550
facts = asyncio.run(check_address('\u0443\u043b\u0438\u0446\u0430 \u041f\u0443\u0448\u043a\u0438\u043d\u0430, \u0434\u043e\u043c 1, \u043a\u043e\u0440\u043f\u0443\u0441 5'))
store.finish_session(sid, 'no_action', address=facts['address'],coverage_status=facts['coverage_status'],offer=facts['offer'])
# A short-lived seed process must not exit before its post-call worker finishes.
import time
for _ in range(80):
    status = store.detail(sid).get('analysis', {}).get('status')
    if status not in ('queued', 'running'): break
    time.sleep(.25)
print('Created synthetic call:',sid,'analysis:',status)
'@ | & $python -
    if ($LASTEXITCODE -ne 0) { throw 'Failed to import synthetic audio.' }
} finally { Pop-Location }
