import { useState } from 'react';
import Footer from './Footer';

export default function Login({ onSuccess, onBack }) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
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
        <a
          className="login-head brand-home"
          href="/"
          title="На главную страницу"
        >
          <span className="brand-mark">TD</span>
          <div>
            <p className="brand-name">TechDebtManager</p>
            <p className="brand-sub">SonarQube + Semgrep → GigaChat → React</p>
          </div>
        </a>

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
            minLength={2}
            maxLength={50}
            pattern="[A-Za-zА-Яа-яЁё0-9_.@\-]{2,50}"
            spellCheck={false}
            autoCapitalize="none"
            title="2–50 символов: буквы, цифры и _ . - @"
          />
        </label>

        <label className="login-field">
          <span>Пароль</span>
          <div className="login-password">
            <input
              type={showPassword ? 'text' : 'password'}
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              autoComplete="current-password"
              required
            />
            <button
              type="button"
              className="password-toggle"
              onClick={() => setShowPassword((value) => !value)}
              aria-label={showPassword ? 'Скрыть пароль' : 'Показать пароль'}
              aria-pressed={showPassword}
              title={showPassword ? 'Скрыть пароль' : 'Показать пароль'}
            >
              {showPassword ? (
                <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
                  <path
                    d="M3 3l18 18M10.6 10.7a2 2 0 0 0 2.8 2.8M9.9 5.2A9.7 9.7 0 0 1 12 5c5 0 9 4.5 9 7 0 1-.6 2.1-1.7 3.2M6.2 6.3C3.9 7.9 3 10 3 12c0 2.5 4 7 9 7 1.2 0 2.4-.3 3.4-.7"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.8"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  />
                </svg>
              ) : (
                <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
                  <path
                    d="M3 12c0-2.5 4-7 9-7s9 4.5 9 7-4 7-9 7-9-4.5-9-7z"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.8"
                    strokeLinejoin="round"
                  />
                  <circle cx="12" cy="12" r="2.6" fill="none" stroke="currentColor" strokeWidth="1.8" />
                </svg>
              )}
            </button>
          </div>
        </label>

        <button type="submit" className="login-submit" disabled={submitting}>
          {submitting ? 'Проверяю…' : 'Войти'}
        </button>

        {error && <p className="login-error">{error}</p>}

        <a
          className="login-back"
          href="/"
          onClick={(event) => {
            if (onBack) {
              event.preventDefault();
              onBack();
            }
          }}
        >
          ← На главную
        </a>
      </form>
      <Footer />
    </div>
  );
}
