import assert from 'node:assert/strict';
import test from 'node:test';
import { auditMoments, displayedPhone } from '../src/callDetailModel.ts';

test('the detail formats a complete saved number and preserves genuinely partial numbers', () => {
  assert.equal(displayedPhone('+79001234567'), '+7 (900) 123-45-67');
  assert.equal(displayedPhone('8 (900) 123 45 67'), '8 (900) 123-45-67');
  assert.equal(displayedPhone('+7 ••• ••• 45 67'), '+7 ••• ••• 45 67');
  assert.equal(displayedPhone(null), null);
});

test('only timestamped audit evidence is grouped at its actual offset, separate from model findings', () => {
  const item = (code, start_ms, message) => ({ code, start_ms, message });
  assert.deepEqual(auditMoments([
    item('receipt_match', 70, 'Квитанция'), item('price_match', 15, 'Цена после акции'),
    item('price_unverified', 15, 'Взнос'), item('price_match', 15, 'Цена после акции'),
    item('price_match', null, 'Нет времени'), item(undefined, 9, 'Текст звонка'),
  ]), [
    {ms: 15, label: 'Условия предложения', messages: ['Цена после акции', 'Взнос']},
    {ms: 70, label: 'Номер квитанции', messages: ['Квитанция']},
  ]);
});

test('a receipt from another session cannot support an operation claim', () => {
  const warning = 'Квитанция относится к другой сессии.';
  assert.deepEqual(auditMoments([{code:'operation_match',start_ms:10,message:'Операция подтверждена.'}], warning),
    [{ms:10, label:'Действие в CRM', messages:[warning]}]);
});
