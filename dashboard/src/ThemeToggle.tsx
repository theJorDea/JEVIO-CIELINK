import { useEffect, useState } from 'react';
import { Moon, Sun } from 'lucide-react';

const preferenceKey = 'cielink.theme';
type Theme = 'light' | 'dark';

function preferredTheme(): Theme {
  try {
    const preference = localStorage.getItem(preferenceKey);
    if (preference === 'dark' || preference === 'light') return preference;
  } catch { /* The system setting is available even when storage is disabled. */ }
  return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

export default function ThemeToggle() {
  const [theme, setTheme] = useState(preferredTheme);
  useEffect(() => {
    const system = window.matchMedia('(prefers-color-scheme: dark)');
    const sync = () => setTheme(preferredTheme());
    const storageChanged = (event: StorageEvent) => {
      if (event.key === preferenceKey || event.key === null) sync();
    };
    system.addEventListener('change', sync);
    window.addEventListener('storage', storageChanged);
    return () => {
      system.removeEventListener('change', sync);
      window.removeEventListener('storage', storageChanged);
    };
  }, []);
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    const color = getComputedStyle(document.documentElement).getPropertyValue('--canvas').trim();
    document.querySelector('meta[name="theme-color"]')?.setAttribute('content', color);
  }, [theme]);

  const dark = theme === 'dark';
  return <button type="button" className="theme-toggle" aria-label="Тёмная тема" aria-pressed={dark}
    title={dark ? 'Включить светлую тему' : 'Включить тёмную тему'} onClick={() => {
      const next = dark ? 'light' : 'dark';
      try { localStorage.setItem(preferenceKey, next); } catch { /* Keep the choice for this tab. */ }
      setTheme(next);
    }}>
    {dark ? <Sun size={17} aria-hidden="true" /> : <Moon size={17} aria-hidden="true" />}
  </button>;
}
