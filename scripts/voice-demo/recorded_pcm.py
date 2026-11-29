"""Serve only exact, previously delivered ElevenLabs waveforms for offline QA."""
import hashlib
import json
from pathlib import Path
import sqlite3
import numpy as np
import soundfile as sf
from demo_audio_cases import MODELS, SPEAKERS


class RecordedPCM:
    sample_rate=16000

    def __init__(self, source, scenario, model, state):
        from cielink_asr.tts import ELEVEN_MODELS
        self.speaker=SPEAKERS['agent']
        self.model_id=ELEVEN_MODELS[MODELS[model]]
        self.state=state
        self.clips={}
        self.used=[]
        folder=source/(scenario+'-'+model)
        trace=json.loads((folder/'trace.json').read_text(encoding='utf-8'))
        if trace['operator']!=model or trace['fault']:
            raise ValueError('Source operator differs or its recording was incomplete')
        sid=trace['sid']
        with sqlite3.connect(f'file:{source/"review.db"}?mode=ro',uri=True) as db:
            engine=db.execute('SELECT tts_engine FROM sessions WHERE id=? AND status=?',(sid,'finished')).fetchone()
            if not engine or engine[0]!=MODELS[model]:
                raise ValueError('Source session does not record the requested model')
            rel=db.execute("SELECT path FROM tracks WHERE session_id=? AND role='assistant'",(sid,)).fetchone()[0]
        pcm,rate=sf.read(source/'recordings'/rel,dtype='float32')
        if rate!=self.sample_rate or pcm.ndim!=1:
            raise ValueError('Source must be mono 16 kHz')
        spoken={}
        current=None
        for logline in (folder/'console.log').read_text(encoding='utf-8').splitlines():
            if logline.startswith('Assistant: '):
                current=logline.removeprefix('Assistant: ')
                spoken[current]=current
            elif logline.startswith('[Текст озвучки] '):
                spoken[current]=logline.removeprefix('[Текст озвучки] ')
        def add(raw, audio, reply_id):
            audible=np.flatnonzero(np.abs(audio)>.001)
            if len(audible)<320 or raw not in spoken:
                raise ValueError('No recorded speech or spoken source text')
            clip=audio[max(0,int(audible[0])-160):min(len(audio),int(audible[-1])+321)].copy()
            self.clips[spoken[raw]]=(clip, dict(source_sid=sid,source_reply_id=reply_id,
                source_model=model,speaker=self.speaker,sha256=hashlib.sha256(clip.tobytes()).hexdigest()))
        add(next(iter(spoken)),pcm[:trace['notes'][0]['frame']],'greeting')
        for entry in trace['turns']:
            rid=entry['reply_id']
            events=[e for e in trace['events'] if e.get('reply_id')==rid]
            begin=next((e['frame'] for e in events if e['type']=='playback_started'),None)
            end=next((e['frame'] for e in events if e['type']=='playback_ended'),None)
            if begin is None or end is None or any(e['type']=='playback_interrupted' for e in events):
                continue
            lo=max(0,begin-320)
            add(entry['reply'],pcm[lo:min(len(pcm),end+320)],rid)

    def stream(self, text, cancel):
        if text not in self.clips:
            self.state['cache_miss']=text
            raise ValueError(f'Exact PCM unavailable for {text!r}')
        audio,origin=self.clips[text]
        self.used.append(dict(spoken=text,**origin))
        for i in range(0,len(audio),1280):
            if cancel.is_set():
                break
            yield audio[i:i+1280]

    def close(self):
        pass
