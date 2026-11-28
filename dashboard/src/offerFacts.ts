const record = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);
const rubles = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 2 });

function amount(value: unknown) {
  if (typeof value !== 'string' && typeof value !== 'number') return null;
  if (!/^\d+(\.\d{1,2})?$/.test(String(value))) return null;
  const n = Number(value);
  return Number.isSafeInteger(Math.round(n * 100)) ? `${rubles.format(n)} ₽` : null;
}

/** Present only persisted offer fields, never reconstruct a tariff from the transcript. */
export function offerFacts(offer: unknown): [string, string][] {
  if (!record(offer)) return [];
  const facts: [string, string][] = [];
  const advance = amount(offer.advance);
  if (advance !== null) facts.push(['Аванс на счёт', advance]);
  if (Array.isArray(offer.periods)) {
    offer.periods.forEach((period, i) => {
      if (!record(period)) return;
      const price = amount(period.monthly_price);
      if (price === null) return;
      const months = period.months;
      const label = i === 0 ? 'Абонентская плата' : `Абонентская плата · период ${i + 1}`;
      const term =
        typeof months === 'number' && Number.isSafeInteger(months) && months > 0 ? ` (${months} мес.)` : '';
      facts.push([label, `${price}/мес.${term}`]);
    });
  }
  if (record(offer.mandatory_charges)) {
    const charges = Object.entries(offer.mandatory_charges);
    if (!charges.length) facts.push(['Обязательные доплаты', 'Нет']);
    for (const [key, value] of charges) {
      const price = amount(value);
      const label = key === 'connection' ? 'Подключение' : key === 'equipment' ? 'Оборудование' : key;
      if (price !== null) facts.push([`Доплата: ${label}`, price]);
    }
  }
  if (typeof offer.conditions === 'string' && offer.conditions.trim())
    facts.push(['Условия', offer.conditions]);
  return facts;
}
