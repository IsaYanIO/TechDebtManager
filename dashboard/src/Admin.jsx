import { useCallback, useEffect, useState } from 'react';

async function apiRequest(url, options = {}) {
  const response = await fetch(url, {
    cache: 'no-store',
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
    ...options,
  });
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(
      typeof data?.detail === 'string' ? data.detail : `HTTP ${response.status}`,
    );
  }
  return data;
}

function formatDate(value) {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat('ru-RU', {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
  }).format(date);
}

function formatPrice(value) {
  const number = Number(value);
  if (!Number.isFinite(number) || number <= 0) return '0 ₽';
  return `${new Intl.NumberFormat('ru-RU').format(number)} ₽`;
}

export default function Admin({ user, onBack, onLogout }) {
  const [users, setUsers] = useState([]);
  const [roles, setRoles] = useState([]);
  const [plans, setPlans] = useState([]);
  const [repos, setRepos] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [done, setDone] = useState('');
  const [busy, setBusy] = useState(false);

  const [newUsername, setNewUsername] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [newRole, setNewRole] = useState('user');
  const [newPlan, setNewPlan] = useState('free');

  const loadUsers = useCallback(async () => {
    try {
      const data = await apiRequest('/api/admin/users');
      setUsers(data.users || []);
      setRoles(data.roles || []);
      setPlans(data.plans || []);
      setError('');
    } catch (err) {
      setError(err.message === 'Failed to fetch' ? 'API недоступен' : err.message);
    } finally {
      setLoading(false);
    }
  }, []);

  const loadRepos = useCallback(async () => {
    try {
      const data = await apiRequest('/api/admin/repos');
      setRepos(data.projects || []);
    } catch (err) {
      setError(err.message === 'Failed to fetch' ? 'API недоступен' : err.message);
    }
  }, []);

  useEffect(() => {
    loadUsers();
    loadRepos();
  }, [loadUsers, loadRepos]);

  const roleTitle = (code) =>
    roles.find((item) => item.code === code)?.title ||
    (code === 'admin' ? 'Администратор' : 'Пользователь');

  async function handleCreate(event) {
    event.preventDefault();
    setError('');
    setDone('');
    if (newUsername.trim().length < 2) {
      setError('Логин должен быть не короче 2 символов');
      return;
    }
    if (newPassword.length < 6) {
      setError('Пароль должен быть не короче 6 символов');
      return;
    }
    const isAdmin = newRole === 'admin';
    setBusy(true);
    try {
      await apiRequest('/api/admin/users', {
        method: 'POST',
        body: JSON.stringify({
          username: newUsername.trim(),
          password: newPassword,
          role: newRole,
          plan: isAdmin ? null : newPlan,
        }),
      });
      setDone(`Пользователь ${newUsername.trim()} создан`);
      setNewUsername('');
      setNewPassword('');
      setNewRole('user');
      setNewPlan('free');
      await loadUsers();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleRoleChange(target, role) {
    setError('');
    setDone('');
    setBusy(true);
    try {
      await apiRequest(`/api/admin/users/${target.id}`, {
        method: 'PATCH',
        body: JSON.stringify({ role }),
      });
      setDone(`Роль пользователя ${target.username} изменена`);
      await loadUsers();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handlePlanChange(target, plan) {
    setError('');
    setDone('');
    setBusy(true);
    try {
      await apiRequest(`/api/admin/users/${target.id}`, {
        method: 'PATCH',
        body: JSON.stringify({ plan }),
      });
      setDone(`Тариф пользователя ${target.username} изменён`);
      await loadUsers();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleResetPassword(target) {
    setError('');
    setDone('');
    const password = window.prompt(
      `Новый пароль для ${target.username} (не короче 6 символов):`,
    );
    if (password === null) return;
    if (password.length < 6) {
      setError('Пароль должен быть не короче 6 символов');
      return;
    }
    setBusy(true);
    try {
      await apiRequest(`/api/admin/users/${target.id}`, {
        method: 'PATCH',
        body: JSON.stringify({ password }),
      });
      setDone(`Пароль пользователя ${target.username} изменён`);
      await loadUsers();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleGrantAccess(project, userId) {
    if (!userId) return;
    setError('');
    setDone('');
    setBusy(true);
    try {
      await apiRequest(
        `/api/admin/repos/${encodeURIComponent(project.project_key)}/access`,
        { method: 'POST', body: JSON.stringify({ user_id: userId }) },
      );
      setDone('Доступ выдан');
      await loadRepos();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleRevokeAccess(project, person) {
    if (
      !window.confirm(
        `Забрать доступ к «${project.repo || project.project_key}» у ${person.username}?`,
      )
    ) {
      return;
    }
    setError('');
    setDone('');
    setBusy(true);
    try {
      await apiRequest(
        `/api/admin/repos/${encodeURIComponent(project.project_key)}/access/${person.user_id}`,
        { method: 'DELETE' },
      );
      setDone('Доступ закрыт');
      await loadRepos();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleDelete(target) {
    setError('');
    setDone('');
    if (!window.confirm(`Удалить пользователя ${target.username}?`)) return;
    setBusy(true);
    try {
      await apiRequest(`/api/admin/users/${target.id}`, { method: 'DELETE' });
      setDone(`Пользователь ${target.username} удалён`);
      await loadUsers();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="page">
      <section className="account-card admin-card">
        <div className="account-head">
          <div className="brand">
            <span className="brand-mark">TD</span>
            <div>
              <p className="brand-name">TechDebtManager</p>
              <p className="brand-sub">SonarQube + Semgrep → GigaChat → React</p>
            </div>
          </div>

          <button type="button" className="ghost-button" onClick={onBack}>
            ← К дашборду
          </button>
        </div>

        <h1>Панель администратора</h1>
        <p className="account-sub">
          Управление пользователями и тарифами. Вы вошли как <b>{user.username}</b>.
        </p>

        <form className="admin-create" onSubmit={handleCreate}>
          <p className="theme-title">Новый пользователь</p>
          <div className="admin-create-row">
            <label className="account-field">
              <span>Логин</span>
              <input
                type="text"
                value={newUsername}
                onChange={(event) => setNewUsername(event.target.value)}
                autoComplete="off"
                minLength={2}
                maxLength={50}
                required
              />
            </label>
            <label className="account-field">
              <span>Пароль</span>
              <input
                type="password"
                value={newPassword}
                onChange={(event) => setNewPassword(event.target.value)}
                autoComplete="new-password"
                minLength={6}
                required
              />
            </label>
            <label className="account-field">
              <span>Роль</span>
              <select
                value={newRole}
                onChange={(event) => setNewRole(event.target.value)}
              >
                {roles.map((item) => (
                  <option key={item.code} value={item.code}>
                    {item.title}
                  </option>
                ))}
              </select>
            </label>
            <label className="account-field">
              <span>Тариф</span>
              {newRole === 'admin' ? (
                <select value="none" disabled aria-label="Тариф не нужен">
                  <option value="none">без тарифа (админ)</option>
                </select>
              ) : (
                <select
                  value={newPlan}
                  onChange={(event) => setNewPlan(event.target.value)}
                >
                  {plans.map((item) => (
                    <option key={item.code} value={item.code}>
                      {item.title} — до {item.max_repos} реп.
                    </option>
                  ))}
                </select>
              )}
            </label>
            <button type="submit" className="account-submit" disabled={busy}>
              {busy ? 'Создаю…' : 'Создать'}
            </button>
          </div>
        </form>

        {loading ? (
          <div className="empty empty-loading">
            <span className="loader-ring" aria-hidden="true" />
            Загружаю пользователей…
          </div>
        ) : (
          <div className="admin-table">
            <div className="admin-row admin-row-head">
              <span>Пользователь</span>
              <span>Роль</span>
              <span>Тариф</span>
              <span>Создан</span>
              <span>Сессии</span>
              <span>Действия</span>
            </div>
            {users.map((item) => {
              const self = item.id === user.id;
              const isAdmin = item.role === 'admin';
              return (
                <div className="admin-row" key={item.id}>
                  <span className="admin-name">
                    <span className="user-avatar">
                      {item.username.slice(0, 1).toUpperCase()}
                    </span>
                    {item.username}
                    {self && <span className="admin-self">это вы</span>}
                  </span>
                  <span>
                    <select
                      value={item.role}
                      onChange={(event) => handleRoleChange(item, event.target.value)}
                      disabled={busy || self}
                      aria-label={`Роль пользователя ${item.username}`}
                    >
                      {roles.map((role) => (
                        <option key={role.code} value={role.code}>
                          {role.title}
                        </option>
                      ))}
                    </select>
                  </span>
                  <span className="admin-plan-cell">
                    {isAdmin ? (
                      <span className="admin-no-plan">без тарифа</span>
                    ) : (
                      <>
                        <select
                          value={item.plan?.code || 'free'}
                          onChange={(event) => handlePlanChange(item, event.target.value)}
                          disabled={busy}
                          aria-label={`Тариф пользователя ${item.username}`}
                        >
                          {plans.map((plan) => (
                            <option key={plan.code} value={plan.code}>
                              {plan.title} — до {plan.max_repos} реп.
                            </option>
                          ))}
                        </select>
                        <span className="admin-usage">
                          использовано {item.used_repos ?? 0} из{' '}
                          {item.plan?.max_repos ?? '—'}
                        </span>
                      </>
                    )}
                  </span>
                  <span>{formatDate(item.created_at)}</span>
                  <span>{item.active_sessions}</span>
                  <span className="admin-actions">
                    <button
                      type="button"
                      className="ghost-button"
                      onClick={() => handleResetPassword(item)}
                      disabled={busy}
                    >
                      Сменить пароль
                    </button>
                    <button
                      type="button"
                      className="ghost-button project-remove"
                      onClick={() => handleDelete(item)}
                      disabled={busy || self}
                    >
                      Удалить
                    </button>
                  </span>
                </div>
              );
            })}
          </div>
        )}

        <div className="admin-plans">
          <p className="theme-title">Доступы к репозиториям</p>
          <p className="admin-hint">
            Пользователь видит репозитории своей организации (подписки) и те,
            к которым выдали доступ подписке. Администратор видит все репозитории.
          </p>
          {repos.length === 0 ? (
            <p className="admin-hint">Репозиториев пока нет.</p>
          ) : (
            <div className="repo-access-list">
              {repos.map((project) => {
                const access = project.access || [];
                const candidates = users.filter(
                  (item) =>
                    item.role !== 'admin' &&
                    !access.some((person) => person.user_id === item.id),
                );
                return (
                  <div className="repo-access" key={project.project_key}>
                    <div className="repo-access-head">
                      <b>{project.repo || project.project_key}</b>
                      {project.branch && (
                        <span className="admin-usage">ветка: {project.branch}</span>
                      )}
                    </div>
                    <p className="admin-usage">{project.project_key}</p>
                    <div className="repo-access-users">
                      {access.map((person) => (
                        <span className="repo-access-chip" key={person.user_id}>
                          {person.username}
                          {person.owner && <span className="admin-self">владелец</span>}
                          {!person.owner && (
                            <button
                              type="button"
                              className="repo-access-remove"
                              onClick={() => handleRevokeAccess(project, person)}
                              disabled={busy}
                              aria-label={`Забрать доступ у ${person.username}`}
                              title="Забрать доступ"
                            >
                              ×
                            </button>
                          )}
                        </span>
                      ))}
                      {access.length === 0 && (
                        <span className="admin-usage">только администратор</span>
                      )}
                    </div>
                    {candidates.length > 0 && (
                      <select
                        value=""
                        onChange={(event) =>
                          handleGrantAccess(project, Number(event.target.value))
                        }
                        disabled={busy}
                        aria-label={`Дать доступ к ${project.repo || project.project_key}`}
                      >
                        <option value="">Дать доступ пользователю…</option>
                        {candidates.map((item) => (
                          <option key={item.id} value={item.id}>
                            {item.username}
                          </option>
                        ))}
                      </select>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>

        <div className="admin-plans">
          <p className="theme-title">Сетка тарифов</p>
          <div className="admin-plans-table">
            <div className="admin-plan-row admin-plan-head">
              <span>Тариф</span>
              <span>Кол-во репозиториев</span>
              <span>Цена руб./мес.</span>
              <span>Целевой сегмент</span>
            </div>
            {plans.map((plan) => (
              <div className="admin-plan-row" key={plan.code}>
                <span>
                  <b>{plan.title}</b>
                </span>
                <span>до {plan.max_repos}</span>
                <span>{formatPrice(plan.price_rub)}</span>
                <span>{plan.target_segment}</span>
              </div>
            ))}
          </div>
        </div>

        <p className="admin-hint">
          Тариф ограничивает число репозиториев, которые подписка может
          просканировать. Повторная проверка того же репозитория место не занимает.
          Чтобы проверить новый репозиторий при заполненном лимите, удалите старый
          проект. У администратора тарифа нет, лимит на него не действует.
        </p>

        {error && <p className="login-error">{error}</p>}
        {done && <p className="account-done">{done}</p>}

        <div className="account-actions">
          <button type="button" className="ghost-button" onClick={onLogout}>
            Выйти из аккаунта
          </button>
        </div>
      </section>
    </div>
  );
}
