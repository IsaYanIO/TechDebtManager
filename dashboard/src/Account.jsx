import { useEffect, useState } from 'react';
import { THEMES, applyTheme, getTheme } from './theme';
import UserMenu from './UserMenu';
import Footer from './Footer';

export default function Account({ user, onLogout, onHome, onDashboard, onAdmin }) {
  const [theme, setTheme] = useState(getTheme);
  const [current, setCurrent] = useState('');
  const [next, setNext] = useState('');
  const [repeat, setRepeat] = useState('');
  const [error, setError] = useState('');
  const [done, setDone] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [company, setCompany] = useState(null);
  const [companyError, setCompanyError] = useState('');

  // Компания пользователя и её сотрудники: данные отдаёт API только для своей компании.
  useEffect(() => {
    let active = true;
    fetch('/api/account/company', { cache: 'no-store' })
      .then((response) => (response.ok ? response.json() : null))
      .then((data) => {
        if (active && data) setCompany(data);
      })
      .catch(() => {
        if (active) setCompanyError('Не удалось загрузить данные компании');
      });
    return () => {
      active = false;
    };
  }, []);

  function chooseTheme(id) {
    setTheme(applyTheme(id));
  }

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
          <button
            type="button"
            className="brand brand-home"
            onClick={onHome}
            title="На главную страницу"
          >
            <span className="brand-mark">TD</span>
            <div>
              <p className="brand-name">TechDebtManager</p>
              <p className="brand-sub">SonarQube + Semgrep → GigaChat → React</p>
            </div>
          </button>

          <UserMenu
            user={user}
            items={[
              { label: 'Проверка репозиториев', onClick: onDashboard },
              onAdmin ? { label: 'Пользователи', onClick: onAdmin } : null,
              { label: 'Выйти', onClick: onLogout, className: 'user-menu-logout' },
            ]}
          />
        </div>

        <h1>Аккаунт</h1>
        <p className="account-sub">
          Вы вошли как <b>{user.username}</b>. Здесь можно сменить пароль для входа в
          дашборд.
        </p>

        <div className="theme-block">
          <p className="theme-title">Компания</p>
          {company ? (
            <>
              <p className="account-sub">
                <b>{company.name}</b>. Тариф: {company.plan?.title ?? '—'}.
                Просканировано репозиториев: {company.used_repos ?? 0}
                {company.plan?.unlimited
                  ? ' — без ограничений.'
                  : ` из ${company.plan?.max_repos ?? '—'}.`}
              </p>
              <p className="theme-title account-users-title">
                Пользователи компании ({company.users.length})
              </p>
              <ul className="company-users">
                {company.users.map((person) => (
                  <li className="company-user" key={person.id}>
                    <span className="user-avatar">
                      {person.username.slice(0, 1).toUpperCase()}
                    </span>
                    <span className="company-user-name">
                      {person.username}
                      {person.id === user.id && (
                        <span className="admin-self">это вы</span>
                      )}
                    </span>
                    <span className="company-user-role">{person.role_title}</span>
                  </li>
                ))}
              </ul>
            </>
          ) : (
            <p className="account-sub">
              {companyError || 'Загружаю данные компании…'}
            </p>
          )}
        </div>

        <div className="theme-block">
          <p className="theme-title">Тариф</p>
          {user.plan?.unlimited ? (
            <p className="account-sub">
              <b>{user.plan.title}</b>: без ограничений на число репозиториев.
              Просканировано: {user.used_repos ?? 0}.
            </p>
          ) : user.role === 'admin' ? (
            <p className="account-sub">
              Администратор — без тарифа, ограничений на число репозиториев нет.
            </p>
          ) : user.plan ? (
            <p className="account-sub">
              <b>{user.plan.title}</b>: не больше {user.plan.max_repos}{' '}
              {user.plan.max_repos === 1 ? 'репозитория' : 'репозиториев'}.
              Просканировано: {user.used_repos ?? 0} из {user.plan.max_repos}.
              Цена: {user.plan.price_rub > 0 ? `${user.plan.price_rub} ₽/мес.` : 'бесплатно'}.
              Чтобы проверить новый репозиторий при заполненном лимите, удалите
              старый проект.
            </p>
          ) : (
            <p className="account-sub">Тариф не назначен.</p>
          )}
        </div>

        <div className="theme-block">
          <p className="theme-title">Тема сайта</p>
          <div className="theme-switch" role="group" aria-label="Тема сайта">
            {THEMES.map((item) => (
              <button
                key={item.id}
                type="button"
                className={`theme-option${theme === item.id ? ' active' : ''}`}
                aria-pressed={theme === item.id}
                onClick={() => chooseTheme(item.id)}
              >
                <span className={`theme-swatch theme-swatch-${item.id}`} aria-hidden="true" />
                <span className="theme-text">
                  {item.label}
                  <span className="theme-hint">{item.hint}</span>
                </span>
              </button>
            ))}
          </div>
        </div>

        <p className="theme-title">Смена пароля</p>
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
      <Footer />
    </div>
  );
}
