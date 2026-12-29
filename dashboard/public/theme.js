// Тема ставится до отрисовки, иначе страница мигнёт светлым фоном.
try {
  document.documentElement.dataset.theme =
    localStorage.getItem('theme') === 'light' ? 'light' : 'dark';
} catch (error) {
  document.documentElement.dataset.theme = 'dark';
}
