from datetime import datetime
import sqlite3
import wave

from cielink import review


def test_numbers_survive_migration_reopen_and_vacuum(tmp_path):
    db = tmp_path / 'review.db'
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY,status TEXT,outcome TEXT,analysis_status TEXT,receipt TEXT,offer TEXT,findings TEXT)")
        c.executemany('INSERT INTO sessions(id) VALUES (?)', [('z',), ('a',)])
    s = review.ReviewStore(db)
    s.start_session('new', phone='+12345678', connection_type='verified')
    with s._connect() as c:
        c.execute("DELETE FROM sessions WHERE id='z'")
        c.commit()
        c.execute('VACUUM')
    rows = review.ReviewStore(db).list_sessions()
    assert [(r['id'], r['number']) for r in rows] == [('new', 3), ('a', 2)]
    assert rows[1]['started_at'] is rows[1]['duration_ms'] is rows[1]['phone'] is rows[1]['connection_type'] is None
    assert datetime.fromisoformat(rows[0]['started_at']).utcoffset().total_seconds() == 0
    assert (rows[0]['phone'], rows[0]['connection_type']) == ('+12345678', 'verified')


def test_gated_pcm_cache_and_track_alignment(tmp_path, monkeypatch):
    monkeypatch.setenv('CIELINK_RECORDINGS_DIR', str(tmp_path))
    monkeypatch.delenv('CIELINK_ALLOW_RAW_RECORDINGS', raising=False)
    s = review.ReviewStore(tmp_path / 'review.db')
    sid = s.start_session()
    s.append_event(sid, 'final', 50, 'hello')
    def wav(name, value):
        with wave.open(str(tmp_path / name), 'wb') as f:
            f.setparams((1, 2, 1000, 0, 'NONE', 'not compressed'))
            f.writeframes(value.to_bytes(2, 'little', signed=True) * 120)
    wav('caller.wav', 8192)
    wav('agent.wav', -32768)
    s.add_track(sid, 'caller', 'caller.wav', 0)
    s.add_track(sid, 'agent', 'agent.wav', 240)
    def snapshot():
        [summary] = s.list_sessions()
        card = s.detail(sid)
        assert all(summary[k] == card[k] for k in summary)
        return card
    hidden = snapshot()
    assert hidden['duration_ms'] == 360 and hidden['peaks'] == [] and not hidden['has_audio']
    assert all(t['duration_ms'] == 120 and not t['visible'] and not t['url'] for t in hidden['tracks'])
    monkeypatch.setenv('CIELINK_ALLOW_RAW_RECORDINGS', '1')
    visible = snapshot()
    assert visible['has_audio'] and all(t['visible'] and t['url'] for t in visible['tracks'])
    assert visible['peaks'] == [0.25] * 16 + [0.] * 16 + [1.] * 16
    with monkeypatch.context() as m:
        def no_decode(*args, **kwargs):
            raise AssertionError('reopened unchanged PCM')
        m.setattr(review, '_wave_metadata', no_decode)
        assert snapshot() == visible
        m.setenv('CIELINK_ALLOW_RAW_RECORDINGS', '0')
        assert snapshot() == hidden
    (tmp_path / 'agent.wav').unlink()
    changed = snapshot()
    assert changed['tracks'][1]['url'] is None and max(changed['peaks']) == .25
