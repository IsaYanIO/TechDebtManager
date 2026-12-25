import { useEffect } from 'react';

const STEPS = [
  {
    title: 'Откройте окно проверки',
    text: 'Нажмите «+ Проверить репозиторий» и вставьте ссылку на репозиторий GitHub или GitLab. Ветку можно не указывать: если она есть в ссылке, поле заполнится само.',
  },
  {
    title: 'Добавьте токен для приватного репозитория',
    text: 'Поле «Токен GitHub/GitLab» необязательное. Оно нужно только для закрытых репозиториев.',
  },
  {
    title: 'Запустите сканирование',
    text: 'Нажмите «Скачать и проверить». Сканер скачает код и пройдёт шаги: клонирование → SonarQube → Semgrep → ML-оценка рисков → объяснения GigaChat.',
  },
  {
    title: 'Дождитесь результата',
    text: 'Окно проверки можно свернуть в мини-панель и продолжить работу. Когда проверка закончится, отчёт откроется сам.',
  },
  {
    title: 'Читайте отчёт',
    text: 'В отчёте: KPI, ранжированные проблемы с объяснениями, приоритизация, roadmap модернизации и сравнение с прошлой проверкой. Кнопки «Перепроверить», «История действий» и «Удалить проект» — рядом.',
  },
  {
    title: 'Повторные проверки',
    text: 'Повторная проверка того же репозитория не занимает новое место по тарифу. Новый результат добавляется в историю проекта, а прошлые проверки сохраняются.',
  },
];

export default function HelpDialog({ open, onClose }) {
  useEffect(() => {
    if (!open) return undefined;
    const onKeyDown = (event) => {
      if (event.key === 'Escape') onClose();
    };
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    window.addEventListener('keydown', onKeyDown);
    return () => {
      document.body.style.overflow = previousOverflow;
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [open, onClose]);

  return (
    <div
      className={`overlay ${open ? 'open' : ''}`}
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <section
        className="check-dialog help-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="help-title"
      >
        <header className="check-head">
          <div>
            <p className="check-eyebrow">Мини-обучение</p>
            <h2 id="help-title">Как пользоваться сканером</h2>
          </div>
          <button
            type="button"
            className="icon-button"
            onClick={onClose}
            aria-label="Закрыть обучение"
          >
            ×
          </button>
        </header>

        <ol className="help-steps">
          {STEPS.map((step) => (
            <li key={step.title}>
              <b>{step.title}</b>
              <p>{step.text}</p>
            </li>
          ))}
        </ol>

        <div className="help-actions">
          <button type="button" className="primary" onClick={onClose}>
            Понятно
          </button>
        </div>
      </section>
    </div>
  );
}
