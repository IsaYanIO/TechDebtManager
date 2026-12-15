export const THEMES = [
  { id: 'dark', label: 'Тёмная', hint: 'Технологичная' },
  { id: 'light', label: 'Светлая', hint: 'Первая версия' },
];

// Тема хранится в браузере: у сервера нет настроек пользователя.
export function getTheme() {
  try {
    return localStorage.getItem('theme') === 'light' ? 'light' : 'dark';
  } catch {
    return 'dark';
  }
}

export function applyTheme(theme) {
  const next = theme === 'light' ? 'light' : 'dark';
  document.documentElement.dataset.theme = next;
  try {
    localStorage.setItem('theme', next);
  } catch {
    // Приватный режим может запрещать запись — тема просто не запомнится.
  }
  return next;
}
