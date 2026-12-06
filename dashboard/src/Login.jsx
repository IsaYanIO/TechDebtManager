import { useState } from 'react';

export default function Login({ onSuccess }) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [submitting, setSubmitting] = useState(false);

  async function handleSubmit(event) {
    event.preventDefault();
    setSubmitting(true);
    setError('');

    try {
      const response = await fetch('/api/auth/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username, password }),
      });
      const data = await response.json().catch(() => null);

      if (!response.ok) {
        throw new Error(
          typeof data?.detail === 'string' ? data.detail : `HTTP ${response.status}`,
        );
      }

      onSuccess(data);
    } catch (err) {
      setError(
        err.message === 'Failed to fetch'
          ? 'API недоступен. Запустите сервис api: docker compose up -d api'
          : err.message,
      );
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="login-screen">
      <form className="login-card" onSubmit={handleSubmit}>
        <div className="login-head">
          <span className="brand-mark">TD</span>
          <div>
            <p className="brand-name">TechDebtManager</p>
            <p className="brand-sub">SonarQube → GigaChat → React</p>
          </div>
        </div>

        <div className="login-intro">
          <h1>Технический долг человеческим языком</h1>
          <p>Войдите, чтобы открыть результаты проверок репозиториев.</p>
        </div>

        <label className="login-field">
          <span>Логин</span>
          <input
            type="text"
            value={username}
            onChange={(event) => setUsername(event.target.value)}
            autoComplete="username"
            autoFocus
            required
          />
        </label>

        <label className="login-field">
          <span>Пароль</span>
          <input
            type="password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            autoComplete="current-password"
            required
          />
        </label>

        <button type="submit" className="login-submit" disabled={submitting}>
          {submitting ? 'Проверяю…' : 'Войти'}
        </button>

        {error && <p className="login-error">{error}</p>}
      </form>
    </div>
  );
}
