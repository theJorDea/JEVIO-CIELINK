import test from 'node:test';
import assert from 'node:assert/strict';
import { markerLanes, playbackPosition, transcript, segmentAt, timestamp, trackPeaks, visibleTimelineMarkers } from '../src/callTimelineModel.ts';

const event = (type, offset_ms, text) => ({type, offset_ms, text});
test('participant peaks preserve silence and absolute offsets on the common ruler', () => {
  const clip = (role, start, samples) => ({
    role, start, buffer: {sampleRate: 4, numberOfChannels: 1, getChannelData: () => samples},
  });
  const {mix, channels} = trackPeaks([
    clip('caller', 0, [0, -.5, 0, 0]),
    clip('agent', 1000, [0, .75, 0, .25]),
  ], 2000, 8);
  assert.deepEqual(channels.get('caller'), [0, .5, 0, 0, 0, 0, 0, 0]);
  assert.deepEqual(channels.get('agent'), [0, 0, 0, 0, 0, .75, 0, .25]);
  assert.deepEqual(mix, [0, .5, 0, 0, 0, .75, 0, .25]);
});
test('close analysis markers stack without changing their playback offsets', () => {
  const points = [500, 540, 8000, 11000].map(offset_ms => ({offset_ms}));
  assert.deepEqual(markerLanes(points, 10000, 600).map(({finding, lane}) => [finding.offset_ms, lane]),
    [[500, 0], [540, 1], [8000, 0]]);
});
test('journal dots mirror the visible pins, including neutral, in recording order', () => {
  const points = [420, 700, 100, 70, -1, 400, 8000, 210].map((offset_ms, i) =>
    ({offset_ms, severity: i % 2 ? 'critical' : 'neutral'}));
  const row = visibleTimelineMarkers(points, 1000);
  assert.deepEqual(row.map(p => p.offset_ms), [70, 100, 210, 400, 420]);
  assert.deepEqual(markerLanes(points, 1000, 320).map(p => p.finding), row);
  assert.deepEqual(visibleTimelineMarkers(points, 0), []);
});
test('one transcript turn per generated/delivered reply; use playback start and keep repeated turns', () => {
  const turns = transcript([
    event('partial', 1, 'Ал'), event('final', 5, 'Алло'), event('reply_generated', 7, 'Да'),
    event('playback_started', 9), event('offer_verified', 10, '{}'), event('playback_ended', 12, 'Да'),
    event('reply_generated', 20, 'Да'), event('playback_interrupted', 25), event('reply_generated', 27, 'Адрес?')
  ]);
  assert.deepEqual(turns.map(t => [t.ms, t.text]), [[5, 'Алло'], [9, 'Да'], [20, 'Да'], [27, 'Адрес?']]);
  assert.match(turns[2].note, /Прервано/);
  assert.match(turns[3].note, /не подтверждено/);
});
test('text-only and standalone delivered replies survive', () => {
  const turns = transcript([event('text_displayed', 5, 'Текст'), event('playback_ended', 9, 'Да')]);
  assert.deepEqual(turns.map(t => t.ms), [5,9]);
  assert.match(turns[0].note, /текстом/);
});
test('seek schedules all overlapping and future tracks at correct offsets; skips expired ones', () => {
  assert.deepEqual([segmentAt(20,1,410), segmentAt(310,2,410), segmentAt(710,0.5,410), segmentAt(0,0.4,410)],
    [{delay:0,offset:.39}, {delay:0,offset:.1}, {delay:.3,offset:0}, null]);
  assert.equal(segmentAt(0,1,1000), null);
  assert.equal(timestamp(62599), '1:02.5');
});

test('both tracks share the source clock at each playback speed, including gaps, seeks and speed changes', () => {
  for (const rate of [0.5, 1, 1.5, 2, 3]) {
    assert.deepEqual(segmentAt(3000, 2, 1000, rate), { delay: 2 / rate, offset: 0 });
    assert.equal(playbackPosition(1000, 2 / rate, rate, 8000), 3000);
    assert.deepEqual(segmentAt(0, 5, 3000, rate), { delay: 0, offset: 3 });
    assert.equal(playbackPosition(3000, 20, rate, 4000), 4000);
  }
  const beforeChange = playbackPosition(1000, 0.5, 2, 8000);
  assert.equal(playbackPosition(beforeChange, 0.5, 3, 8000), 3500);
});
