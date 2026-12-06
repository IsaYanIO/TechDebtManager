import { useState } from 'react';

export default function Account({ user, onBack, onLogout }) {
  const [current, setCurrent] = useState('');
  const [next, setNext] = useState('');
  const [repeat, setRepeat] = useState('');
  const [error, setError] = useState('');
  const [done, setDone] = useState('');
  const [submitting, setSubmitting] = useState(false);

  async function handleSubmit(event) {
    event.preventDefault();
    setError('');
    setDone('');

    if (next.length < 6) {
      setError('Новый пароль должен быть не короче 6 символов');
      return;
    }
    if (next !== repeat) {
      setError('Новые пароли не совпадают');
      return;
    }

    setSubmitting(true);
    try {
      const response = await fetch('/api/auth/password', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ current_password: current, new_password: next }),
      });
      const data = await response.json().catch(() => null);

      if (!response.ok) {
        throw new Error(
          typeof data?.detail === 'string' ? data.detail : `HTTP ${response.status}`,
        );
      }

      setDone('Пароль изменён. Другие сессии этого аккаунта закрыты.');
      setCurrent('');
      setNext('');
      setRepeat('');
    } catch (err) {
      setError(
        err.message === 'Failed to fetch'
          ? 'API недоступен. Проверьте, что сервис api запущен.'
          : err.message,
      );
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="page">
      <section className="account-card">
        <div className="account-head">
          <div className="brand">
            <span className="brand-mark">TD</span>
            <div>
              <p className="brand-name">TechDebtManager</p>
              <p className="brand-sub">SonarQube → GigaChat → React</p>
            </div>
          </div>

          <button type="button" className="ghost-button" onClick={onBack}>
            ← К дашборду
          </button>
        </div>

        <h1>Аккаунт</h1>
        <p className="account-sub">
          Вы вошли как <b>{user.username}</b>. Здесь можно сменить пароль для входа в
          дашборд.
        </p>

        <form className="account-form" onSubmit={handleSubmit}>
          <label className="account-field">
            <span>Текущий пароль</span>
            <input
              type="password"
              value={current}
              onChange={(event) => setCurrent(event.target.value)}
              autoComplete="current-password"
              required
            />
          </label>

          <label className="account-field">
            <span>Новый пароль</span>
            <input
              type="password"
              value={next}
              onChange={(event) => setNext(event.target.value)}
              autoComplete="new-password"
              minLength={6}
              required
            />
          </label>

          <label className="account-field">
            <span>Повторите новый пароль</span>
            <input
              type="password"
              value={repeat}
              onChange={(event) => setRepeat(event.target.value)}
              autoComplete="new-password"
              minLength={6}
              required
            />
          </label>

          <div className="account-actions">
            <button type="submit" className="account-submit" disabled={submitting}>
              {submitting ? 'Сохраняю…' : 'Сменить пароль'}
            </button>
            <button type="button" className="ghost-button" onClick={onLogout}>
              Выйти из аккаунта
            </button>
          </div>
        </form>

        {error && <p className="login-error">{error}</p>}
        {done && <p className="account-done">{done}</p>}
      </section>
    </div>
  );
}
