import { useCallback, useEffect, useState } from 'react';
import UserMenu from './UserMenu';
import Footer from './Footer';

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

function formatDateTime(value) {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat('ru-RU', {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  }).format(date);
}

const AUDIT_ACTION_LABELS = {
  'user.create': 'Создание пользователя',
  'user.role': 'Смена роли',
  'user.plan': 'Смена тарифа пользователя',
  'user.password_reset': 'Сброс пароля',
  'user.password_change': 'Смена пароля',
  'user.delete': 'Удаление пользователя',
  'plan.create': 'Создание тарифа',
  'plan.update': 'Изменение тарифа',
  'plan.delete': 'Удаление тарифа',
  'company.create': 'Создание компании',
  'company.update': 'Изменение компании',
  'repo.access_grant': 'Выдача доступа',
  'repo.access_revoke': 'Отзыв доступа',
};

function formatAuditDetails(details) {
  if (!details || typeof details !== 'object') return '—';
  const parts = Object.entries(details).map(([key, value]) => {
    if (value === null || value === undefined) return `${key}: —`;
    if (typeof value === 'object') return `${key}: ${JSON.stringify(value)}`;
    return `${key}: ${value}`;
  });
  return parts.length > 0 ? parts.join('; ') : '—';
}

function sortIcon(active) {
  if (active === 'desc') return '↓';
  if (active === 'asc') return '↑';
  return '↕';
}

function sortTitle(active) {
  if (active === '') return 'Сортировать по убыванию';
  if (active === 'desc') return 'Сортировать по возрастанию';
  return 'Отменить фильтр и сортировку';
}

function nextSortDir(active) {
  if (active === '') return 'desc';
  if (active === 'desc') return 'asc';
  return '';
}

function actionButtonLabel(busy, editing) {
  if (busy) return 'Сохраняю…';
  if (editing) return 'Сохранить';
  return 'Создать';
}

function tableEmptyText(total, filtered, emptyText, notFoundText) {
  if (total === 0) return emptyText;
  if (filtered === 0) return notFoundText;
  return '';
}

function NewUserPlanField({
  newCompanyId,
  newRole,
  newPlan,
  setNewPlan,
  companies,
  plans,
  assignablePlans,
  planLimit,
}) {
  if (newCompanyId !== '') {
    const selected = companies.find((item) => String(item.id) === newCompanyId);
    return (
      <select value="none" disabled aria-label="Тариф компании">
        <option value="none">{selected?.plan_title || '—'}</option>
      </select>
    );
  }
  if (newRole === 'admin') {
    return (
      <select value="none" disabled aria-label="Тариф администратора">
        <option value="none">
          {plans.find((item) => item.admin_only)?.title || 'Администратор'}{' '}
          — без лимита (автоматически)
        </option>
      </select>
    );
  }
  return (
    <select value={newPlan} onChange={(event) => setNewPlan(event.target.value)}>
      {assignablePlans.map((item) => (
        <option key={item.code} value={item.code}>
          {item.title} — {planLimit(item)}
        </option>
      ))}
    </select>
  );
}

function ColumnHead({ label, filter, onFilter, sort, field, onSort }) {
  const active = sort.field === field ? sort.dir : '';
  const icon = sortIcon(active);
  const nextTitle = sortTitle(active);
  const nextDir = nextSortDir(active);
  return (
    <span className="admin-head-cell">
      {onFilter && (
        <input
          type="search"
          className="admin-filter-input"
          value={filter}
          onChange={(event) => onFilter(event.target.value)}
          placeholder={label}
          aria-label={label}
          size={Math.max(4, label.length)}
        />
      )}
      <button
        type="button"
        className={active ? 'admin-sort active' : 'admin-sort'}
        onClick={() => onSort(field, nextDir)}
        title={nextTitle}
        aria-label={`${label}: ${nextTitle}`}
      >
        {icon}
      </button>
    </span>
  );
}

function paginate(items, page, pageSize) {
  if (pageSize === 'all') {
    return { items, page: 1, pages: 1, total: items.length };
  }
  const pages = Math.max(1, Math.ceil(items.length / pageSize));
  const current = Math.min(Math.max(1, page), pages);
  const start = (current - 1) * pageSize;
  return {
    items: items.slice(start, start + pageSize),
    page: current,
    pages,
    total: items.length,
  };
}

function Pagination({ data, pageSize, onPageChange, onPageSizeChange }) {
  if (data.total === 0) return null;
  return (
    <div className="admin-pagination">
      <span className="admin-usage">
        Страница {data.page} из {data.pages}
      </span>
      <div className="admin-pagination-controls">
        <button
          type="button"
          className="admin-page-button"
          onClick={() => onPageChange(data.page - 1)}
          disabled={data.page <= 1}
        >
          ← Назад
        </button>
        <button
          type="button"
          className="admin-page-button"
          onClick={() => onPageChange(data.page + 1)}
          disabled={data.page >= data.pages}
        >
          Вперёд →
        </button>
        <label className="admin-page-size">
          <span>На странице</span>
          <select
            value={pageSize}
            onChange={(event) =>
              onPageSizeChange(
                event.target.value === 'all' ? 'all' : Number(event.target.value),
              )
            }
            aria-label="Количество строк на странице"
          >
            <option value={10}>10</option>
            <option value={20}>20</option>
            <option value="all">Все</option>
          </select>
        </label>
      </div>
    </div>
  );
}

export default function Admin({ user, onHome, onDashboard, onAccount }) {
  const [users, setUsers] = useState([]);
  const [roles, setRoles] = useState([]);
  const [plans, setPlans] = useState([]);
  const [repos, setRepos] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [done, setDone] = useState('');
  const [busy, setBusy] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [createPlanOpen, setCreatePlanOpen] = useState(false);
  const [editingPlanCode, setEditingPlanCode] = useState(null);
  const [newPlanTitle, setNewPlanTitle] = useState('');
  const [newPlanMaxRepos, setNewPlanMaxRepos] = useState('');
  const [newPlanPrice, setNewPlanPrice] = useState('');
  const [newPlanSegment, setNewPlanSegment] = useState('');

  const [newUsername, setNewUsername] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [newRole, setNewRole] = useState('user');
  const [newPlan, setNewPlan] = useState('free');
  const [companies, setCompanies] = useState([]);
  const [newCompanyId, setNewCompanyId] = useState('');
  const [newCompanyName, setNewCompanyName] = useState('');
  const [audit, setAudit] = useState([]);
  const [companyOpen, setCompanyOpen] = useState(false);
  const [editingCompany, setEditingCompany] = useState(null);
  const [companyName, setCompanyName] = useState('');
  const [companyPlan, setCompanyPlan] = useState('free');
  const [companyFilters, setCompanyFilters] = useState({
    name: '',
    plan: '',
    users: '',
  });
  const [companySort, setCompanySort] = useState({ field: '', dir: '' });
  const [auditFilters, setAuditFilters] = useState({
    created: '',
    actor: '',
    action: '',
    target: '',
    details: '',
  });
  const [auditSort, setAuditSort] = useState({ field: '', dir: '' });

  const [userFilters, setUserFilters] = useState({
    name: '',
    company: '',
    role: '',
    plan: '',
    created: '',
    sessions: '',
  });
  const [repoFilters, setRepoFilters] = useState({ repo: '', key: '', access: '' });
  const [userSort, setUserSort] = useState({ field: '', dir: '' });
  const [repoSort, setRepoSort] = useState({ field: '', dir: '' });
  const [grantTarget, setGrantTarget] = useState('');
  const [paging, setPaging] = useState({
    users: { page: 1, size: 10 },
    companies: { page: 1, size: 10 },
    repos: { page: 1, size: 10 },
    plans: { page: 1, size: 10 },
    audit: { page: 1, size: 10 },
  });

  const pageState = (key) => paging[key];
  const setPage = (key, page) =>
    setPaging((prev) => ({ ...prev, [key]: { ...prev[key], page } }));
  const setPageSize = (key, size) =>
    setPaging((prev) => ({ ...prev, [key]: { size, page: 1 } }));

  const setUserFilter = (field, value) =>
    setUserFilters((prev) => ({ ...prev, [field]: value }));
  const setRepoFilter = (field, value) =>
    setRepoFilters((prev) => ({ ...prev, [field]: value }));

  const handleUserSort = (field, nextDir) => {
    if (nextDir === '') {
      if (field in userFilters) setUserFilter(field, '');
      setUserSort({ field: '', dir: '' });
      return;
    }
    setUserSort({ field, dir: nextDir });
  };
  const handleRepoSort = (field, nextDir) => {
    if (nextDir === '') {
      if (field in repoFilters) setRepoFilter(field, '');
      setRepoSort({ field: '', dir: '' });
      return;
    }
    setRepoSort({ field, dir: nextDir });
  };

  const setCompanyFilter = (field, value) =>
    setCompanyFilters((prev) => ({ ...prev, [field]: value }));
  const setAuditFilter = (field, value) =>
    setAuditFilters((prev) => ({ ...prev, [field]: value }));

  const handleCompanySort = (field, nextDir) => {
    if (nextDir === '') {
      if (field in companyFilters) setCompanyFilter(field, '');
      setCompanySort({ field: '', dir: '' });
      return;
    }
    setCompanySort({ field, dir: nextDir });
  };
  const handleAuditSort = (field, nextDir) => {
    if (nextDir === '') {
      if (field in auditFilters) setAuditFilter(field, '');
      setAuditSort({ field: '', dir: '' });
      return;
    }
    setAuditSort({ field, dir: nextDir });
  };

  const loadUsers = useCallback(async () => {
    try {
      const data = await apiRequest('/api/admin/users');
      setUsers(data.users || []);
      setRoles(data.roles || []);
      setPlans(data.plans || []);
      setCompanies(data.companies || []);
      const auditData = await apiRequest('/api/admin/audit').catch(() => null);
      if (auditData) setAudit(auditData.entries || []);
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

  useEffect(() => {
    if (!createOpen) return undefined;
    const onKeyDown = (event) => {
      if (event.key === 'Escape' && !busy) setCreateOpen(false);
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [createOpen, busy]);

  function closeCreate() {
    if (busy) return;
    setCreateOpen(false);
    setError('');
  }

  function closeCreatePlan() {
    if (busy) return;
    setCreatePlanOpen(false);
    setEditingPlanCode(null);
    setError('');
  }

  function openCreatePlan() {
    setNewPlanTitle('');
    setNewPlanMaxRepos('');
    setNewPlanPrice('');
    setNewPlanSegment('');
    setEditingPlanCode(null);
    setError('');
    setCreatePlanOpen(true);
  }

  function openEditPlan(plan) {
    setNewPlanTitle(plan.title || '');
    setNewPlanMaxRepos(String(plan.max_repos ?? ''));
    setNewPlanPrice(String(plan.price_rub ?? ''));
    setNewPlanSegment(plan.target_segment || '');
    setEditingPlanCode(plan.code);
    setError('');
    setCreatePlanOpen(true);
  }

  const roleTitle = (code) =>
    roles.find((item) => item.code === code)?.title ||
    (code === 'admin' ? 'Администратор' : 'Пользователь');

  const matchesText = (value, filter) =>
    !filter || String(value || '').toLowerCase().includes(filter);
  const userTexts = Object.fromEntries(
    Object.entries(userFilters).map(([key, value]) => [key, value.trim().toLowerCase()]),
  );
  const filteredUsers = users.filter((item) => {
    const matchesName = matchesText(item.username, userTexts.name);
    const matchesCompany = matchesText(item.company?.name, userTexts.company);
    const matchesRole = matchesText(roleTitle(item.role), userTexts.role);
    const matchesPlan = matchesText(item.plan?.title, userTexts.plan);
    const matchesCreated = matchesText(formatDate(item.created_at), userTexts.created);
    const matchesSessions = matchesText(item.active_sessions, userTexts.sessions);
    return (
      matchesName &&
      matchesCompany &&
      matchesRole &&
      matchesPlan &&
      matchesCreated &&
      matchesSessions
    );
  });

  const repoNameText = repoFilters.repo.trim().toLowerCase();
  const repoKeyText = repoFilters.key.trim().toLowerCase();
  const repoAccessText = repoFilters.access.trim().toLowerCase();
  const filteredRepos = repos.filter((project) => {
    const access = project.access || [];
    const matchesRepo = [project.repo, project.branch]
      .filter(Boolean)
      .join(' ')
      .toLowerCase()
      .includes(repoNameText);
    const matchesKey = (project.project_key || '')
      .toLowerCase()
      .includes(repoKeyText);
    const accessHaystack = access
      .map((person) => person.username)
      .concat(access.length === 0 ? ['только администратор'] : ['есть доступ'])
      .join(' ')
      .toLowerCase();
    const matchesAccess = accessHaystack.includes(repoAccessText);
    return matchesRepo && matchesKey && matchesAccess;
  });

  const userSortGetters = {
    name: (item) => item.username || '',
    company: (item) => item.company?.name || '',
    role: (item) => roleTitle(item.role),
    plan: (item) => item.plan?.title || '',
    created: (item) => item.created_at || '',
    sessions: (item) => Number(item.active_sessions) || 0,
  };
  const repoSortGetters = {
    repo: (project) => project.repo || project.project_key || '',
    key: (project) => project.project_key || '',
    access: (project) => (project.access || []).length,
  };
  const sortItems = (items, sort, getters) => {
    if (!sort.field || !getters[sort.field]) return items;
    const sign = sort.dir === 'desc' ? -1 : 1;
    const getValue = getters[sort.field];
    return [...items].sort((a, b) => {
      const left = getValue(a);
      const right = getValue(b);
      if (typeof left === 'number' && typeof right === 'number') {
        return (left - right) * sign;
      }
      return String(left).localeCompare(String(right), 'ru', { numeric: true }) * sign;
    });
  };
  const sortedUsers = sortItems(filteredUsers, userSort, userSortGetters);
  const sortedRepos = sortItems(filteredRepos, repoSort, repoSortGetters);

  const companyTexts = Object.fromEntries(
    Object.entries(companyFilters).map(([key, value]) => [
      key,
      value.trim().toLowerCase(),
    ]),
  );
  const filteredCompanies = companies.filter((item) => {
    const haystack = {
      name: item.name || '',
      plan: item.plan_title || '',
      users: item.users_count ?? '',
    };
    return Object.entries(companyTexts).every(([key, value]) =>
      matchesText(haystack[key], value),
    );
  });
  const companySortGetters = {
    name: (item) => item.name || '',
    plan: (item) => item.plan_title || '',
    users: (item) => Number(item.users_count) || 0,
  };
  const sortedCompanies = sortItems(
    filteredCompanies,
    companySort,
    companySortGetters,
  );

  const auditActionTitle = (entry) =>
    AUDIT_ACTION_LABELS[entry.action] || entry.action || '';
  const auditTargetText = (entry) =>
    [entry.target_type, entry.target_id].filter(Boolean).join(' ') || '—';
  const auditTexts = Object.fromEntries(
    Object.entries(auditFilters).map(([key, value]) => [
      key,
      value.trim().toLowerCase(),
    ]),
  );
  const filteredAudit = audit.filter((entry) => {
    const haystack = {
      created: formatDateTime(entry.created_at),
      actor: entry.actor || '',
      action: auditActionTitle(entry),
      target: auditTargetText(entry),
      details: formatAuditDetails(entry.details),
    };
    return Object.entries(auditTexts).every(([key, value]) =>
      matchesText(haystack[key], value),
    );
  });
  const auditSortGetters = {
    created: (entry) => entry.created_at || '',
    actor: (entry) => entry.actor || '',
    action: (entry) => auditActionTitle(entry),
    target: (entry) => auditTargetText(entry),
    details: (entry) => formatAuditDetails(entry.details),
  };
  const sortedAudit = sortItems(filteredAudit, auditSort, auditSortGetters);
  const assignablePlans = plans.filter((plan) => !plan.admin_only);
  const planLimit = (plan) =>
    plan?.unlimited ? 'без лимита' : `до ${plan?.max_repos ?? '—'} реп.`;
  const usersPage = paginate(sortedUsers, pageState('users').page, pageState('users').size);
  const companiesPage = paginate(
    sortedCompanies,
    pageState('companies').page,
    pageState('companies').size,
  );
  const reposPage = paginate(sortedRepos, pageState('repos').page, pageState('repos').size);
  const plansPage = paginate(plans, pageState('plans').page, pageState('plans').size);
  const auditPage = paginate(sortedAudit, pageState('audit').page, pageState('audit').size);

  function openCreateCompany() {
    setEditingCompany(null);
    setCompanyName('');
    setCompanyPlan(assignablePlans[0]?.code || 'free');
    setError('');
    setCompanyOpen(true);
  }

  function openEditCompany(company) {
    setEditingCompany(company);
    setCompanyName(company.name || '');
    setCompanyPlan(company.plan_code || 'free');
    setError('');
    setCompanyOpen(true);
  }

  function closeCompany() {
    if (busy) return;
    setCompanyOpen(false);
    setEditingCompany(null);
    setError('');
  }

  async function handleCompanySubmit(event) {
    event.preventDefault();
    setError('');
    setDone('');
    const name = companyName.trim();
    if (!name) {
      setError('Укажите название компании');
      return;
    }
    setBusy(true);
    try {
      if (editingCompany) {
        const body = editingCompany.admin_only
          ? { name }
          : { name, plan: companyPlan };
        await apiRequest(`/api/admin/companies/${editingCompany.id}`, {
          method: 'PATCH',
          body: JSON.stringify(body),
        });
        setDone(`Компания ${name} изменена`);
      } else {
        await apiRequest('/api/admin/companies', {
          method: 'POST',
          body: JSON.stringify({ name, plan: companyPlan }),
        });
        setDone(`Компания ${name} создана`);
      }
      setCompanyOpen(false);
      setEditingCompany(null);
      await loadUsers();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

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
    const useExisting = !isAdmin && newCompanyId !== '';
    const companyName = newCompanyName.trim();
    if (!isAdmin && !useExisting && !companyName) {
      setError('Укажите название новой компании');
      return;
    }
    setBusy(true);
    try {
      await apiRequest('/api/admin/users', {
        method: 'POST',
        body: JSON.stringify({
          username: newUsername.trim(),
          password: newPassword,
          role: newRole,
          plan: isAdmin || useExisting ? null : newPlan,
          company_id: isAdmin || !useExisting ? null : Number(newCompanyId),
          company_name: isAdmin || useExisting ? null : companyName,
        }),
      });
      setDone(`Пользователь ${newUsername.trim()} создан`);
      setNewUsername('');
      setNewPassword('');
      setNewRole('user');
      setNewPlan('free');
      setNewCompanyId('');
      setNewCompanyName('');
      setCreateOpen(false);
      await loadUsers();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleCreatePlan(event) {
    event.preventDefault();
    setError('');
    setDone('');
    const title = newPlanTitle.trim();
    if (!title) {
      setError('Укажите название тарифа');
      return;
    }
    const maxRepos = Number(newPlanMaxRepos);
    if (!Number.isInteger(maxRepos) || maxRepos < 0) {
      setError('Лимит репозиториев должен быть целым числом от 0');
      return;
    }
    const price = Number(newPlanPrice || 0);
    if (!Number.isInteger(price) || price < 0) {
      setError('Цена должна быть целым числом от 0');
      return;
    }
    setBusy(true);
    try {
      if (editingPlanCode) {
        await apiRequest(`/api/admin/plans/${encodeURIComponent(editingPlanCode)}`, {
          method: 'PATCH',
          body: JSON.stringify({
            title,
            max_repos: maxRepos,
            price_rub: price,
            target_segment: newPlanSegment.trim(),
          }),
        });
        setDone(`Тариф ${title} изменён`);
      } else {
        await apiRequest('/api/admin/plans', {
          method: 'POST',
          body: JSON.stringify({
            title,
            max_repos: maxRepos,
            price_rub: price,
            target_segment: newPlanSegment.trim(),
          }),
        });
        setDone(`Тариф ${title} создан`);
      }
      setNewPlanTitle('');
      setNewPlanMaxRepos('');
      setNewPlanPrice('');
      setNewPlanSegment('');
      setEditingPlanCode(null);
      setCreatePlanOpen(false);
      await loadUsers();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleDeletePlan(plan) {
    setError('');
    setDone('');
    if (!window.confirm(`Удалить тариф ${plan.title}?`)) return;
    setBusy(true);
    try {
      await apiRequest(`/api/admin/plans/${encodeURIComponent(plan.code)}`, {
        method: 'DELETE',
      });
      setDone(`Тариф ${plan.title} удалён`);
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
      setGrantTarget('');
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

  const companiesEmptyText = tableEmptyText(
    companies.length,
    filteredCompanies.length,
    'Компаний пока нет.',
    'Компании не найдены.',
  );
  const reposEmptyText = tableEmptyText(
    repos.length,
    filteredRepos.length,
    'Репозиториев пока нет.',
    'Репозитории не найдены.',
  );
  const auditEmptyText = tableEmptyText(
    audit.length,
    filteredAudit.length,
    'Записей пока нет.',
    'Записи не найдены.',
  );

  return (
    <div className="page">
      <section className="account-card admin-card">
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
              onAccount ? { label: 'Аккаунт', onClick: onAccount } : null,
            ]}
          />
        </div>

        <h1>Панель администратора</h1>
        <p className="account-sub">
          Управление пользователями и тарифами. Вы вошли как <b>{user.username}</b>.
        </p>

        <div className="admin-toolbar">
          <button
            type="button"
            className="account-submit admin-add-button"
            onClick={() => setCreateOpen(true)}
          >
            Добавить нового пользователя
          </button>
        </div>

        <div
          className={createOpen ? 'overlay open' : 'overlay'}
          onClick={closeCreate}
          role="presentation"
        >
          <div
            className="admin-dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="admin-create-title"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="admin-dialog-head">
              <div>
                <p className="theme-title">Новый пользователь</p>
                <h2 id="admin-create-title">Добавить пользователя</h2>
              </div>
              <button
                type="button"
                className="icon-button"
                onClick={closeCreate}
                disabled={busy}
                aria-label="Закрыть окно"
              >
                ×
              </button>
            </div>
            <p className="admin-hint admin-dialog-hint">
              Логин — от 2 символов, пароль — от 6 символов. Администратору
              тариф «Администратор» с безлимитом назначается автоматически.
            </p>

        <form className="admin-create admin-dialog-form" onSubmit={handleCreate}>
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
            {newRole !== 'admin' && (
              <>
                <label className="account-field">
                  <span>Компания</span>
                  <select
                    value={newCompanyId}
                    onChange={(event) => setNewCompanyId(event.target.value)}
                  >
                    <option value="">— Новая компания —</option>
                    {companies
                      .filter((company) => !company.admin_only)
                      .map((company) => (
                        <option key={company.id} value={company.id}>
                          {company.name} ({company.plan_title})
                        </option>
                      ))}
                  </select>
                </label>
                {newCompanyId === '' && (
                  <label className="account-field">
                    <span>Название компании</span>
                    <input
                      type="text"
                      value={newCompanyName}
                      onChange={(event) => setNewCompanyName(event.target.value)}
                      autoComplete="off"
                      maxLength={100}
                      required
                    />
                  </label>
                )}
              </>
            )}
            <label className="account-field">
              <span>Тариф</span>
              <NewUserPlanField
                newCompanyId={newCompanyId}
                newRole={newRole}
                newPlan={newPlan}
                setNewPlan={setNewPlan}
                companies={companies}
                plans={plans}
                assignablePlans={assignablePlans}
                planLimit={planLimit}
              />
            </label>
          </div>
          {error && <p className="login-error">{error}</p>}
          <div className="admin-dialog-actions">
            <button
              type="button"
              className="ghost-button"
              onClick={closeCreate}
              disabled={busy}
            >
              Отмена
            </button>
            <button type="submit" className="account-submit" disabled={busy}>
              {busy ? 'Создаю…' : 'Создать'}
            </button>
          </div>
        </form>
          </div>
        </div>

        {loading ? (
          <div className="empty empty-loading">
            <span className="loader-ring" aria-hidden="true" />
            Загружаю пользователей…
          </div>
        ) : (
          <>
          <div className="admin-usage admin-filter-count">
            показано {filteredUsers.length} из {users.length}
          </div>
          <div className="admin-table-wrap">
          <table className="admin-table">
            <thead>
              <tr className="admin-row-head">
                <th>
                  <ColumnHead
                    label="Пользователь"
                    filter={userFilters.name}
                    onFilter={(value) => setUserFilter('name', value)}
                    sort={userSort}
                    field="name"
                    onSort={handleUserSort}
                  />
                </th>
                <th>
                  <ColumnHead
                    label="Компания"
                    filter={userFilters.company}
                    onFilter={(value) => setUserFilter('company', value)}
                    sort={userSort}
                    field="company"
                    onSort={handleUserSort}
                  />
                </th>
                <th>
                  <ColumnHead
                    label="Роль"
                    filter={userFilters.role}
                    onFilter={(value) => setUserFilter('role', value)}
                    sort={userSort}
                    field="role"
                    onSort={handleUserSort}
                  />
                </th>
                <th>
                  <ColumnHead
                    label="Тариф"
                    filter={userFilters.plan}
                    onFilter={(value) => setUserFilter('plan', value)}
                    sort={userSort}
                    field="plan"
                    onSort={handleUserSort}
                  />
                </th>
                <th>
                  <ColumnHead
                    label="Создан"
                    filter={userFilters.created}
                    onFilter={(value) => setUserFilter('created', value)}
                    sort={userSort}
                    field="created"
                    onSort={handleUserSort}
                  />
                </th>
                <th>
                  <ColumnHead
                    label="Сессии"
                    filter={userFilters.sessions}
                    onFilter={(value) => setUserFilter('sessions', value)}
                    sort={userSort}
                    field="sessions"
                    onSort={handleUserSort}
                  />
                </th>
                <th>Действия</th>
              </tr>
            </thead>
            <tbody>
            {usersPage.items.map((item) => {
              const self = item.id === user.id;
              const isAdmin = item.role === 'admin';
              return (
                <tr key={item.id}>
                  <td>
                  <span className="admin-name">
                    <span className="user-avatar">
                      {item.username.slice(0, 1).toUpperCase()}
                    </span>
                    {item.username}
                    {self && <span className="admin-self">это вы</span>}
                  </span>
                  </td>
                  <td className="admin-company">{item.company?.name || '—'}</td>
                  <td>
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
                  </td>
                  <td>
                  <span className="admin-plan-cell">
                    {isAdmin ? (
                      <span className="admin-no-plan">
                        {item.plan?.title || 'Администратор'} — без лимита
                      </span>
                    ) : (
                      <>
                        <select
                          value={item.plan?.code || 'free'}
                          onChange={(event) => handlePlanChange(item, event.target.value)}
                          disabled={busy}
                          aria-label={`Тариф пользователя ${item.username}`}
                        >
                          {assignablePlans.map((plan) => (
                            <option key={plan.code} value={plan.code}>
                              {plan.title} — {planLimit(plan)}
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
                  </td>
                  <td>{formatDate(item.created_at)}</td>
                  <td>{item.active_sessions}</td>
                  <td>
                  <span className="admin-actions">
                    <button
                      type="button"
                      className="admin-icon-button"
                      onClick={() => handleResetPassword(item)}
                      disabled={busy}
                      title="Сменить пароль"
                      aria-label={`Сменить пароль пользователя ${item.username}`}
                    >
                      🔑
                    </button>
                    <button
                      type="button"
                      className="admin-icon-button project-remove"
                      onClick={() => handleDelete(item)}
                      disabled={busy || self}
                      title="Удалить"
                      aria-label={`Удалить пользователя ${item.username}`}
                    >
                      🗑
                    </button>
                  </span>
                  </td>
                </tr>
              );
            })}
            </tbody>
          </table>
          </div>
          <Pagination
            data={usersPage}
            pageSize={pageState('users').size}
            onPageChange={(page) => setPage('users', page)}
            onPageSizeChange={(size) => setPageSize('users', size)}
          />
          {filteredUsers.length === 0 && (
            <p className="admin-hint">Пользователи не найдены.</p>
          )}
          </>
        )}

        <div className="admin-plans">
          <p className="theme-title">Компании</p>
          <p className="admin-hint">
            Тариф назначается компании и действует для всех её сотрудников.
          </p>
          <div className="admin-usage admin-filter-count">
            показано {filteredCompanies.length} из {companies.length}
          </div>
          {companiesEmptyText && <p className="admin-hint">{companiesEmptyText}</p>}
          {!companiesEmptyText && (
            <div className="admin-table-wrap">
              <table className="admin-table">
                <thead>
                  <tr className="admin-row-head">
                    <th>
                      <ColumnHead
                        label="Компания"
                        filter={companyFilters.name}
                        onFilter={(value) => setCompanyFilter('name', value)}
                        sort={companySort}
                        field="name"
                        onSort={handleCompanySort}
                      />
                    </th>
                    <th>
                      <ColumnHead
                        label="Тариф"
                        filter={companyFilters.plan}
                        onFilter={(value) => setCompanyFilter('plan', value)}
                        sort={companySort}
                        field="plan"
                        onSort={handleCompanySort}
                      />
                    </th>
                    <th>
                      <ColumnHead
                        label="Сотрудники"
                        filter={companyFilters.users}
                        onFilter={(value) => setCompanyFilter('users', value)}
                        sort={companySort}
                        field="users"
                        onSort={handleCompanySort}
                      />
                    </th>
                    <th>Действия</th>
                  </tr>
                </thead>
                <tbody>
                  {companiesPage.items.map((company) => (
                    <tr key={company.id}>
                      <td>
                        <b>{company.name}</b>
                      </td>
                      <td>
                        {company.plan_title}
                        {company.unlimited
                          ? ' — без лимита'
                          : ` — до ${company.max_repos} реп.`}
                      </td>
                      <td>{company.users_count}</td>
                      <td>
                        <span className="admin-actions">
                          <button
                            type="button"
                            className="admin-icon-button"
                            onClick={() => openEditCompany(company)}
                            disabled={busy}
                            title="Изменить компанию"
                            aria-label={`Изменить компанию ${company.name}`}
                          >
                            ✎
                          </button>
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <Pagination
            data={companiesPage}
            pageSize={pageState('companies').size}
            onPageChange={(page) => setPage('companies', page)}
            onPageSizeChange={(size) => setPageSize('companies', size)}
          />
          <div className="admin-toolbar admin-plan-toolbar">
            <button
              type="button"
              className="account-submit admin-add-button"
              onClick={openCreateCompany}
            >
              Добавить новую компанию
            </button>
          </div>
        </div>

        <div
          className={companyOpen ? 'overlay open' : 'overlay'}
          onClick={closeCompany}
          role="presentation"
        >
          <div
            className="admin-dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="admin-company-title"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="admin-dialog-head">
              <div>
                <p className="theme-title">
                  {editingCompany ? 'Редактирование компании' : 'Новая компания'}
                </p>
                <h2 id="admin-company-title">
                  {editingCompany ? 'Изменить компанию' : 'Добавить компанию'}
                </h2>
              </div>
              <button
                type="button"
                className="icon-button"
                onClick={closeCompany}
                disabled={busy}
                aria-label="Закрыть окно"
              >
                ×
              </button>
            </div>
            <form
              className="admin-create admin-dialog-form"
              onSubmit={handleCompanySubmit}
            >
              <div className="admin-create-row">
                <label className="account-field">
                  <span>Название компании</span>
                  <input
                    type="text"
                    value={companyName}
                    onChange={(event) => setCompanyName(event.target.value)}
                    autoComplete="off"
                    maxLength={100}
                    required
                  />
                </label>
                <label className="account-field">
                  <span>Тариф</span>
                  {editingCompany?.admin_only ? (
                    <select value="admin" disabled aria-label="Тариф администратора">
                      <option value="admin">
                        {editingCompany.plan_title} — без лимита
                      </option>
                    </select>
                  ) : (
                    <select
                      value={companyPlan}
                      onChange={(event) => setCompanyPlan(event.target.value)}
                    >
                      {assignablePlans.map((item) => (
                        <option key={item.code} value={item.code}>
                          {item.title} — {planLimit(item)}
                        </option>
                      ))}
                    </select>
                  )}
                </label>
              </div>
              {error && <p className="login-error">{error}</p>}
              <div className="admin-dialog-actions">
                <button
                  type="button"
                  className="ghost-button"
                  onClick={closeCompany}
                  disabled={busy}
                >
                  Отмена
                </button>
                <button type="submit" className="account-submit" disabled={busy}>
                  {actionButtonLabel(busy, editingCompany)}
                </button>
              </div>
            </form>
          </div>
        </div>

        <div className="admin-plans">
          <p className="theme-title">Доступы к репозиториям</p>
          <p className="admin-hint">
            Пользователь видит репозитории своей компании и те,
            к которым выдали доступ компании. Администратор видит все репозитории.
          </p>
          <div className="admin-usage admin-filter-count">
            показано {filteredRepos.length} из {repos.length}
          </div>
          {reposEmptyText && <p className="admin-hint">{reposEmptyText}</p>}
          {!reposEmptyText && (
            <div className="admin-table-wrap">
            <table className="repo-table">
              <thead>
                <tr className="repo-row-head">
                  <th>
                    <ColumnHead
                      label="Репозиторий"
                      filter={repoFilters.repo}
                      onFilter={(value) => setRepoFilter('repo', value)}
                      sort={repoSort}
                      field="repo"
                      onSort={handleRepoSort}
                    />
                  </th>
                  <th>
                    <ColumnHead
                      label="Ключ проекта"
                      filter={repoFilters.key}
                      onFilter={(value) => setRepoFilter('key', value)}
                      sort={repoSort}
                      field="key"
                      onSort={handleRepoSort}
                    />
                  </th>
                  <th>
                    <ColumnHead
                      label="Доступ"
                      filter={repoFilters.access}
                      onFilter={(value) => setRepoFilter('access', value)}
                      sort={repoSort}
                      field="access"
                      onSort={handleRepoSort}
                    />
                  </th>
                </tr>
              </thead>
              <tbody>
              {reposPage.items.map((project) => {
                const access = project.access || [];
                const candidates = users.filter(
                  (item) =>
                    item.role !== 'admin' &&
                    !access.some((person) => person.user_id === item.id),
                );
                return (
                  <tr key={project.project_key}>
                    <td>
                    <span className="repo-cell-main">
                      <b>{project.repo || project.project_key}</b>
                      {project.branch && (
                        <span className="admin-usage">ветка: {project.branch}</span>
                      )}
                    </span>
                    </td>
                    <td className="repo-cell-key">{project.project_key}</td>
                    <td>
                    <span className="repo-access-users">
                      {access.map((person) => {
                        const personCompany = users.find(
                          (item) => item.id === person.user_id,
                        )?.company?.name;
                        return (
                        <span className="repo-access-chip" key={person.user_id}>
                          {person.username}
                          {personCompany && (
                            <span className="admin-usage">{personCompany}</span>
                          )}
                          {person.owner && <span className="admin-self">владелец</span>}
                          {!person.owner && (
                            <button
                              type="button"
                              className="repo-access-remove"
                              onClick={() => handleRevokeAccess(project, person)}
                              disabled={busy}
                              aria-label={`Убрать доступ у ${person.username}`}
                              title="Убрать доступ"
                            >
                              −
                            </button>
                          )}
                        </span>
                        );
                      })}
                      {access.length === 0 && (
                        <span className="admin-usage">только администратор</span>
                      )}
                      <button
                        type="button"
                        className="repo-add-button"
                        onClick={() =>
                          setGrantTarget(
                            grantTarget === project.project_key
                              ? ''
                              : project.project_key,
                          )
                        }
                        disabled={busy || candidates.length === 0}
                        aria-label={`Добавить доступ к ${project.repo || project.project_key}`}
                        title={
                          candidates.length > 0
                            ? 'Добавить доступ'
                            : 'Нет пользователей для доступа'
                        }
                      >
                        +
                      </button>
                      {grantTarget === project.project_key && (
                        <select
                          className="repo-grant-select"
                          value=""
                          onChange={(event) =>
                            handleGrantAccess(project, Number(event.target.value))
                          }
                          disabled={busy}
                          aria-label={`Пользователь для доступа к ${project.repo || project.project_key}`}
                        >
                          <option value="">Выберите пользователя…</option>
                          {candidates.map((item) => (
                            <option key={item.id} value={item.id}>
                              {item.username}
                              {item.company?.name ? ` — ${item.company.name}` : ''}
                            </option>
                          ))}
                        </select>
                      )}
                    </span>
                    </td>
                  </tr>
                );
              })}
              </tbody>
            </table>
            </div>
          )}
          <Pagination
            data={reposPage}
            pageSize={pageState('repos').size}
            onPageChange={(page) => setPage('repos', page)}
            onPageSizeChange={(size) => setPageSize('repos', size)}
          />
        </div>

        <div className="admin-plans">
          <p className="theme-title">Сетка тарифов</p>
          <div className="admin-table-wrap">
          <table className="admin-plans-table">
            <thead>
              <tr className="admin-plan-head">
                <th>Тариф</th>
                <th>Кол-во репозиториев</th>
                <th>Цена руб./мес.</th>
                <th>Целевой сегмент</th>
                <th>Действия</th>
              </tr>
            </thead>
            <tbody>
            {plansPage.items.map((plan) => (
              <tr key={plan.code}>
                <td>
                  <b>{plan.title}</b>
                </td>
                <td>{plan.unlimited ? 'без лимита' : `до ${plan.max_repos}`}</td>
                <td>{formatPrice(plan.price_rub)}</td>
                <td>{plan.target_segment}</td>
                <td>
                {plan.admin_only ? (
                  <span className="admin-usage">только для администраторов</span>
                ) : (
                <span className="admin-actions">
                  <button
                    type="button"
                    className="admin-icon-button"
                    onClick={() => openEditPlan(plan)}
                    disabled={busy}
                    title="Изменить"
                    aria-label={`Изменить тариф ${plan.title}`}
                  >
                    ✎
                  </button>
                  <button
                    type="button"
                    className="admin-icon-button project-remove"
                    onClick={() => handleDeletePlan(plan)}
                    disabled={busy}
                    title="Удалить"
                    aria-label={`Удалить тариф ${plan.title}`}
                  >
                    🗑
                  </button>
                </span>
                )}
                </td>
              </tr>
            ))}
            </tbody>
          </table>
          </div>
          <Pagination
            data={plansPage}
            pageSize={pageState('plans').size}
            onPageChange={(page) => setPage('plans', page)}
            onPageSizeChange={(size) => setPageSize('plans', size)}
          />
          <div className="admin-toolbar admin-plan-toolbar">
            <button
              type="button"
              className="account-submit admin-add-button"
              onClick={openCreatePlan}
            >
              Добавить новый тариф
            </button>
          </div>
        </div>

        <div
          className={createPlanOpen ? 'overlay open' : 'overlay'}
          onClick={closeCreatePlan}
          role="presentation"
        >
          <div
            className="admin-dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="admin-plan-title"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="admin-dialog-head">
              <div>
                <p className="theme-title">
                  {editingPlanCode ? 'Редактирование тарифа' : 'Новый тариф'}
                </p>
                <h2 id="admin-plan-title">
                  {editingPlanCode ? 'Изменить тариф' : 'Добавить тариф'}
                </h2>
              </div>
              <button
                type="button"
                className="icon-button"
                onClick={closeCreatePlan}
                disabled={busy}
                aria-label="Закрыть окно"
              >
                ×
              </button>
            </div>
            <form
              className="admin-create admin-dialog-form"
              onSubmit={handleCreatePlan}
            >
              <div className="admin-create-row">
                <label className="account-field">
                  <span>Название</span>
                  <input
                    type="text"
                    value={newPlanTitle}
                    onChange={(event) => setNewPlanTitle(event.target.value)}
                    autoComplete="off"
                    maxLength={100}
                    required
                  />
                </label>
                <label className="account-field">
                  <span>Лимит репозиториев</span>
                  <input
                    type="number"
                    min="0"
                    step="1"
                    value={newPlanMaxRepos}
                    onChange={(event) => setNewPlanMaxRepos(event.target.value)}
                    required
                  />
                </label>
                <label className="account-field">
                  <span>Цена, руб./мес.</span>
                  <input
                    type="number"
                    min="0"
                    step="1"
                    value={newPlanPrice}
                    onChange={(event) => setNewPlanPrice(event.target.value)}
                    required
                  />
                </label>
                <label className="account-field">
                  <span>Целевой сегмент</span>
                  <input
                    type="text"
                    value={newPlanSegment}
                    onChange={(event) => setNewPlanSegment(event.target.value)}
                    autoComplete="off"
                    maxLength={200}
                  />
                </label>
              </div>
              {error && <p className="login-error">{error}</p>}
              <div className="admin-dialog-actions">
                <button
                  type="button"
                  className="ghost-button"
                  onClick={closeCreatePlan}
                  disabled={busy}
                >
                  Отмена
                </button>
                <button type="submit" className="account-submit" disabled={busy}>
                  {actionButtonLabel(busy, editingPlanCode)}
                </button>
              </div>
            </form>
          </div>
        </div>

        <div className="admin-plans">
          <p className="theme-title">Журнал действий</p>
          <p className="admin-hint">
            Последние действия администраторов: кто, что и когда сделал.
          </p>
          <div className="admin-usage admin-filter-count">
            показано {filteredAudit.length} из {audit.length}
          </div>
          {auditEmptyText && <p className="admin-hint">{auditEmptyText}</p>}
          {!auditEmptyText && (
            <div className="admin-table-wrap">
              <table className="admin-table">
                <thead>
                  <tr className="admin-row-head">
                    <th>
                      <ColumnHead
                        label="Дата"
                        filter={auditFilters.created}
                        onFilter={(value) => setAuditFilter('created', value)}
                        sort={auditSort}
                        field="created"
                        onSort={handleAuditSort}
                      />
                    </th>
                    <th>
                      <ColumnHead
                        label="Администратор"
                        filter={auditFilters.actor}
                        onFilter={(value) => setAuditFilter('actor', value)}
                        sort={auditSort}
                        field="actor"
                        onSort={handleAuditSort}
                      />
                    </th>
                    <th>
                      <ColumnHead
                        label="Действие"
                        filter={auditFilters.action}
                        onFilter={(value) => setAuditFilter('action', value)}
                        sort={auditSort}
                        field="action"
                        onSort={handleAuditSort}
                      />
                    </th>
                    <th>
                      <ColumnHead
                        label="Объект"
                        filter={auditFilters.target}
                        onFilter={(value) => setAuditFilter('target', value)}
                        sort={auditSort}
                        field="target"
                        onSort={handleAuditSort}
                      />
                    </th>
                    <th>
                      <ColumnHead
                        label="Подробности"
                        filter={auditFilters.details}
                        onFilter={(value) => setAuditFilter('details', value)}
                        sort={auditSort}
                        field="details"
                        onSort={handleAuditSort}
                      />
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {auditPage.items.map((entry) => (
                    <tr key={entry.id}>
                      <td>{formatDateTime(entry.created_at)}</td>
                      <td>{entry.actor || '—'}</td>
                      <td>{auditActionTitle(entry)}</td>
                      <td>{auditTargetText(entry)}</td>
                      <td className="admin-usage">
                        {formatAuditDetails(entry.details)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <Pagination
            data={auditPage}
            pageSize={pageState('audit').size}
            onPageChange={(page) => setPage('audit', page)}
            onPageSizeChange={(size) => setPageSize('audit', size)}
          />
        </div>

        <p className="admin-hint">
          Тариф ограничивает число репозиториев, которые компания может
          просканировать. Повторная проверка того же репозитория место не занимает.
          Чтобы проверить новый репозиторий при заполненном лимите, удалите старый
          проект. У администратора тарифа нет, лимит на него не действует.
        </p>

        {!createOpen && !createPlanOpen && !companyOpen && error && (
          <p className="login-error">{error}</p>
        )}
        {done && <p className="account-done">{done}</p>}

      </section>
      <Footer />
    </div>
  );
}
