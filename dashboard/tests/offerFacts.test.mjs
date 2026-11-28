import { test } from 'node:test';
import assert from 'node:assert/strict';
import { offerFacts } from '../src/offerFacts.ts';

test('renders the saved advance, promo and recurring rates, and mandatory costs separately', () => {
  assert.deepEqual(
    offerFacts({
      advance: '750.50',
      periods: [
        { monthly_price: '350', months: 3 },
        { monthly_price: 590, months: null },
      ],
      mandatory_charges: { equipment: 0 },
    }),
    [
      ['Аванс на счёт', '750,5 ₽'],
      ['Абонентская плата', '350 ₽/мес. (3 мес.)'],
      ['Абонентская плата · период 2', '590 ₽/мес.'],
      ['Доплата: Оборудование', '0 ₽'],
    ],
  );
});
test('never manufactures a price or reveals a technical ID as a fact', () => {
  for (const offer of [
    null,
    {},
    {
      offer_id: 'technical-id',
      advance: '',
      periods: [{ monthly_price: null }],
      mandatory_charges: { equipment: false },
    },
  ])
    assert.deepEqual(offerFacts(offer), []);
});
