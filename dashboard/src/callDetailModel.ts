import type { Finding } from './Evidence';

export function displayedPhone(phone?: string | null) {
  if (!phone?.trim()) return null;
  const digits = phone.replace(/[^\d]/g, '');
  if (/^\+?[\d ()-]+$/.test(phone.trim()) && /^[78]\d{10}$/.test(digits)) {
    const prefix = digits[0] === '7' ? '+7' : '8';
    return `${prefix} (${digits.slice(1, 4)}) ${digits.slice(4, 7)}-${digits.slice(7, 9)}-${digits.slice(9)}`;
  }
  return phone.trim();
}

const auditKinds: Record<string, string> = {
  price: 'Условия предложения',
  receipt: 'Номер квитанции',
  operation: 'Действие в CRM',
};

export function auditMoments(findings: readonly Finding[] = [], receiptWarning?: string | null) {
  const moments = new Map<string, { ms: number; label: string; messages: string[] }>();
  for (const finding of findings) {
    const ms = finding.start_ms;
    const code = typeof finding.code === 'string' && /^(price|operation|receipt)_(match|mismatch|unverified)$/.exec(finding.code);
    if (!code || typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0 || !finding.message.trim()) continue;
    const key = ms + ':' + code[1];
    const moment = moments.get(key) ?? { ms, label: auditKinds[code[1]], messages: [] };
    const message = code[1] !== 'price' && receiptWarning ? receiptWarning : finding.message;
    if (!moment.messages.includes(message)) moment.messages.push(message);
    moments.set(key, moment);
  }
  return [...moments.values()].sort((a, b) => a.ms - b.ms);
}
