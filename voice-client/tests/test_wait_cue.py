from types import SimpleNamespace

import numpy as np
import pytest

from cielink_asr import wait_cue
from cielink_asr.tts import DEMO_VOICE, ELEVEN_MODELS


@pytest.mark.parametrize('model', ELEVEN_MODELS.values())
def test_cached_progress_voice_matches_model_and_can_be_interrupted(model):
    assert wait_cue.WaitCue.load(SimpleNamespace(speaker='other', model_id=model), 16000) is None
    clip = wait_cue.WaitCue.load(SimpleNamespace(speaker=DEMO_VOICE, model_id=model), 16000)
    assert 3200 < len(clip.audio) < 16000
    out = np.zeros((320, 1), dtype='float32')
    clip.start()
    assert clip.render(out) and clip.playing
    clip.stop()
    assert not clip.render(out)


def test_fast_answers_and_stale_comparisons_never_play_wait_audio(monkeypatch):
    cue = wait_cue.WaitCue(np.ones(100))
    turn = wait_cue.PendingVoiceReply(None, cue)
    now = [1.]
    monkeypatch.setattr(wait_cue.time, 'monotonic', lambda: now[0])
    try:
        turn.pending = 1, 1., .4
        turn.lookup = None
        now[0] = 4.
        assert turn.poll() is None and not cue.playing  # local transaction, no provider hint
        turn.inbox.put(('lookup', 1, None))
        turn.inbox.put(('reply', 1, 'ready'))
        assert turn.poll() == ('ready', .4) and not cue.used
        turn.pending = 2, 4., 2.
        turn.inbox.put(('lookup', 2, None))
        assert turn.poll() is None and not cue.playing
        now[0] = 5.
        assert turn.poll() is None and cue.playing
        turn.supersede()
        assert turn.poll() is None and not cue.playing
        turn.pending = 3, 1., 1.
        turn.inbox.put(('reply', 2, 'устаревший ответ'))
        turn.inbox.put(('lookup', 3, None))
        assert turn.poll() is None and not cue.playing  # only once per conversation
    finally:
        turn.close()
