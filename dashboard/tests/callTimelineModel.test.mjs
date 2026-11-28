import test from 'node:test';
import assert from 'node:assert/strict';
import { transcript, segmentAt, timestamp } from '../src/callTimelineModel.ts';

const event = (type, offset_ms, text) => ({type, offset_ms, text});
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
