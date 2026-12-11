import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { LEVELS, parseGigachatReport } from './gigachatReport';
import CheckDialog from './CheckDialog';
import Login from './Login';
import Account from './Account';
import './App.css';

// В Docker файлы отдаёт nginx (alias /srv/data), в dev-режиме — плагин из vite.config.js
const DATA_BASE = '/data';

// Секция отчёта, которую можно свернуть кнопкой-заголовком.
function CollapsibleSection({ title, subtitle, actions, children, defaultOpen = true }) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <section className={`section${open ? '' : ' section-collapsed'}`}>
      <div className="section-head">
        <div>
          <h2>
            <button
              type="button"
              className="section-toggle"
              aria-expanded={open}
              onClick={() => setOpen((value) => !value)}
            >
              <span className="section-chevron" aria-hidden="true">
                ▾
              </span>
              {title}
            </button>
          </h2>
          {subtitle && <p className="section-sub">{subtitle}</p>}
        </div>
        {actions && <div className="section-actions">{actions}</div>}
      </div>
      {open && <div className="section-body">{children}</div>}
    </section>
  );
}

const FILTERS = [
  { id: 'all', label: 'Все' },
  { id: 'critical', label: 'Критично' },
  { id: 'high', label: 'Высоко' },
  { id: 'medium', label: 'Средне' },
  { id: 'low', label: 'Низко' },
];

async function fetchPipelineFile(directory, name, { optional = false } = {}) {
  const base = directory ? `${DATA_BASE}/projects/${encodeURIComponent(directory)}` : DATA_BASE;
  const response = await fetch(`${base}/${name}`, { cache: 'no-store' });
  if (optional && response.status === 404) return null;
  if (!response.ok) {
    throw new Error(`${name}: HTTP ${response.status}`);
  }
  return response;
}

// Список ведёт API: сохранённые отчёты плюс все проекты, уже проверенные в SonarQube.
async function loadProjects() {
  try {
    const response = await fetch('/api/projects', { cache: 'no-store' });
    if (!response.ok) return [];
    const entries = await response.json();
    return Array.isArray(entries) ? entries : [];
  } catch {
    return [];
  }
}

// У старых проверок GigaChat-отчёт не сохранялся — API соберёт данные из SonarQube.
async function prepareProject(project) {
  if (!project || project.has_data) return;

  const response = await fetch(
    `/api/projects/${encodeURIComponent(project.project_key)}/data`,
    { method: 'POST' },
  );
  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    throw new Error(
      payload?.detail || `Не удалось загрузить данные SonarQube (HTTP ${response.status})`,
    );
  }
}

async function loadPipelineData(directory, { withReport = true } = {}) {
  const [reportResponse, sonarResponse] = await Promise.all([
    withReport
      ? fetchPipelineFile(directory, 'gigachat_explanations.txt', { optional: true })
      : null,
    fetchPipelineFile(directory, 'sonar_full_data.json', { optional: true }),
  ]);

  if (!sonarResponse) {
    throw new Error('sonar_full_data.json: HTTP 404');
  }

  return {
    report: reportResponse ? parseGigachatReport(await reportResponse.text()) : null,
    sonar: await sonarResponse.json(),
  };
}

function formatDuration(rawSeconds) {
  const total = Math.round(Number(rawSeconds));
  if (!Number.isFinite(total) || total <= 0) return null;
  if (total < 60) return `${total} с`;

  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return seconds ? `${minutes} мин ${seconds} с` : `${minutes} мин`;
}

function formatDateTime(timestamp) {
  if (!timestamp) return null;

  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) return null;

  return new Intl.DateTimeFormat('ru-RU', {
    day: 'numeric',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
  }).format(date);
}

function metricValue(metrics, key, fallback = '—') {
  const value = metrics[key];
  return value === null || value === undefined || value === '' ? fallback : value;
}

function metricNumber(metrics, key, fallback = '0') {
  const value = metricValue(metrics, key, fallback);
  const number = Number(value);
  return Number.isFinite(number) ? new Intl.NumberFormat('ru-RU').format(number) : value;
}

function formatDebt(rawMinutes) {
  const minutes = Number(rawMinutes);
  if (!Number.isFinite(minutes)) return '—';
  if (minutes < 60) return `${minutes} мин`;

  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return rest ? `${hours} ч ${rest} мин` : `${hours} ч`;
}

function formatDate(timestamp) {
  if (timestamp === null || timestamp === undefined) return null;

  const value = Number(timestamp);
  if (!Number.isFinite(value)) return null;

  return new Intl.DateTimeFormat('ru-RU', {
    day: 'numeric',
    month: 'long',
    year: 'numeric',
  }).format(new Date(value));
}

function plural(count, one, few, many) {
  const mod10 = count % 10;
  const mod100 = count % 100;
  if (mod10 === 1 && mod100 !== 11) return one;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return few;
  return many;
}

function findSonarIssue(issues, finding) {
  if (!finding.file) return null;
  return (
    issues.find(
      (issue) => issue.file === finding.file && issue.line === finding.line,
    ) || null
  );
}

function FindingCard({ finding }) {
  const level = LEVELS[finding.level];

  return (
    <article className={`card level-${finding.level}`}>
      <div className="rank">{finding.rank ?? '•'}</div>

      <div className="card-content">
        <div className="card-head">
          <span className={`pill type-${finding.type.toLowerCase().replace(/[^a-z]+/g, '-')}`}>
            {finding.typeLabel}
          </span>

          {finding.file && (
            <span className="location">
              {finding.file}
              {finding.line ? <b>:{finding.line}</b> : null}
            </span>
          )}

          <span className={`pill priority-${finding.level}`}>{level.label}</span>

          {finding.priorityLabel && (
            <span className="priority-note">GigaChat: {finding.priorityLabel}</span>
          )}
        </div>

        {finding.what && (
          <p className="finding-text">
            <span className="label">Что не так.</span> {finding.what}
          </p>
        )}

        {finding.why && (
          <p className="finding-text muted">
            <span className="label">Почему это важно.</span> {finding.why}
          </p>
        )}

        {finding.reason && (
          <p className="finding-text muted">
            <span className="label">Почему такой приоритет.</span> {finding.reason}
          </p>
        )}

        {finding.recommendation && (
          <div className="advice">
            <span className="advice-label">Рекомендация</span>
            <p>{finding.recommendation}</p>
          </div>
        )}

        {finding.sonar && (
          <p className="sonar">
            SonarQube: <b>{finding.sonar.severity}</b> · правило {finding.sonar.rule}
            {finding.sonar.effort ? ` · ${finding.sonar.effort}` : ''}
          </p>
        )}
      </div>
    </article>
  );
}

function App() {
  const [user, setUser] = useState(null);
  const [authChecked, setAuthChecked] = useState(false);
  const [data, setData] = useState(null);
  const [error, setError] = useState('');
  const [filter, setFilter] = useState('all');
  const [checkOpen, setCheckOpen] = useState(false);
  const [rescanProject, setRescanProject] = useState(null);
  const [reloadKey, setReloadKey] = useState(0);
  const [projects, setProjects] = useState([]);
  const [activeDirectory, setActiveDirectory] = useState(null);
  const [historyEmpty, setHistoryEmpty] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [projectActionError, setProjectActionError] = useState('');
  const [accountOpen, setAccountOpen] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const menuRef = useRef(null);

  // Меню аккаунта в правом верхнем углу: закрывается по клику вне и по Escape.
  useEffect(() => {
    if (!menuOpen) return undefined;

    function handlePointer(event) {
      if (menuRef.current && !menuRef.current.contains(event.target)) {
        setMenuOpen(false);
      }
    }

    function handleKey(event) {
      if (event.key === 'Escape') setMenuOpen(false);
    }

    document.addEventListener('mousedown', handlePointer);
    document.addEventListener('keydown', handleKey);
    return () => {
      document.removeEventListener('mousedown', handlePointer);
      document.removeEventListener('keydown', handleKey);
    };
  }, [menuOpen]);

  const refreshData = useCallback(() => setReloadKey((value) => value + 1), []);

  // Проверяем сессию: без входа дашборд не показывает данные.
  useEffect(() => {
    let active = true;

    fetch('/api/auth/me', { cache: 'no-store' })
      .then((response) => (response.ok ? response.json() : null))
      .then((account) => {
        if (!active) return;
        setUser(account);
        setAuthChecked(true);
      })
      .catch(() => {
        if (active) setAuthChecked(true);
      });

    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    if (!user) return undefined;

    let active = true;

    (async () => {
      const entries = await loadProjects();
      if (!active) return;

      setProjects(entries);
      setHistoryEmpty(entries.length === 0);
      const project = entries[0] ?? null;
      setActiveDirectory(project?.directory ?? null);

      // История пуста: не показываем оставшиеся в data/ файлы прошлых проверок.
      if (!project) {
        setData(null);
        setError('');
        return;
      }

      try {
        await prepareProject(project);
        const loaded = await loadPipelineData(project?.directory ?? null, {
          withReport: project ? project.has_report : true,
        });
        if (!active) return;
        setData(loaded);
        setError('');
      } catch (err) {
        if (active) setError(err.message);
      }
    })();

    return () => {
      active = false;
    };
  }, [reloadKey, user]);

  // Повторная проверка проекта из истории: ссылка и project_key подставляются в диалог,
  // чтобы новый результат лёг в ту же папку проекта.
  const openCheck = useCallback((project = null) => {
    setRescanProject(project);
    setCheckOpen(true);
  }, []);

  const closeCheck = useCallback(() => {
    setCheckOpen(false);
    setRescanProject(null);
  }, []);

  const handleLogout = useCallback(async () => {
    await fetch('/api/auth/logout', { method: 'POST' }).catch(() => {});
    setUser(null);
    setData(null);
    setProjects([]);
    setActiveDirectory(null);
    setHistoryEmpty(false);
    setAccountOpen(false);
  }, []);

  const selectProject = useCallback(
    async (directory) => {
      const project = projects.find((item) => item.directory === directory) ?? null;
      setActiveDirectory(directory);
      setData(null);
      setError('');
      setProjectActionError('');

      try {
        await prepareProject(project);
        setData(
          await loadPipelineData(directory, { withReport: project ? project.has_report : true }),
        );
      } catch (err) {
        setError(err.message);
      }
    },
    [projects],
  );

  // Полное удаление: папка проекта в data/projects, все проверки, скачанный код
  // (workspace/) и сам проект в SonarQube.
  const handleDeleteProject = useCallback(async () => {
    const project = projects.find((item) => item.directory === activeDirectory) ?? null;
    if (!project || deleting) return;

    const label = [project.repo || project.project_key, project.branch]
      .filter(Boolean)
      .join(' · ');
    const confirmed = window.confirm(
      `Удалить «${label}»?\n\n` +
        'Проект будет удалён из истории проверок, из SonarQube и вместе со скачанным кодом (workspace/).',
    );
    if (!confirmed) return;

    setDeleting(true);
    setProjectActionError('');

    try {
      const response = await fetch(
        `/api/projects/${encodeURIComponent(project.project_key)}`,
        { method: 'DELETE' },
      );
      if (!response.ok) {
        const payload = await response.json().catch(() => null);
        throw new Error(payload?.detail || `HTTP ${response.status}`);
      }

      setData(null);
      setActiveDirectory(null);
      refreshData();
    } catch (err) {
      setProjectActionError(`Не удалось удалить проект: ${err.message}`);
    } finally {
      setDeleting(false);
    }
  }, [activeDirectory, deleting, projects, refreshData]);

  const report = data?.report ?? null;
  const sonar = data?.sonar ?? null;

  const metrics = useMemo(
    () =>
      Object.fromEntries(
        (sonar?.metrics || []).map((metric) => [metric.key, metric.value]),
      ),
    [sonar],
  );

  const sonarIssues = useMemo(
    () =>
      (sonar?.issues || []).map((issue) => ({
        ...issue,
        file: String(issue.component || '').split(':').pop(),
      })),
    [sonar],
  );

  const findings = useMemo(
    () =>
      (report?.findings || []).map((finding) => ({
        ...finding,
        sonar: findSonarIssue(sonarIssues, finding),
      })),
    [report, sonarIssues],
  );

  if (!authChecked) {
    return (
      <div className="page">
        <div className="empty">Проверяю вход…</div>
      </div>
    );
  }

  if (!user) {
    return <Login onSuccess={setUser} />;
  }

  if (accountOpen) {
    return (
      <Account
        user={user}
        onBack={() => setAccountOpen(false)}
        onLogout={handleLogout}
      />
    );
  }

  // Ошибка загрузки или ожидание данных: вместо отчёта — короткое сообщение.
  // Окно проверки рисуется в том же месте страницы, что и при отчёте: иначе
  // после загрузки данных оно пересоздаётся и сбрасывает ход проверки.
  const pageNotice = error ? (
    <div className="notice">
      Не удалось загрузить данные пайплайна: {error}
      <br />
      Запустите проверку репозитория — результат появится здесь автоматически.
      <br />
      <button type="button" className="check-button" onClick={() => openCheck(null)}>
        <span className="check-button-plus">+</span>
        Проверить репозиторий
      </button>
    </div>
  ) : !data && !historyEmpty ? (
    <div className="empty">Загружаю данные пайплайна…</div>
  ) : null;

  const visibleFindings =
    filter === 'all' ? findings : findings.filter((finding) => finding.level === filter);

  const activeProject =
    projects.find((item) => item.directory === activeDirectory) ?? null;
  const scanDuration = formatDuration(activeProject?.duration_seconds);
  const scannedAt = formatDateTime(activeProject?.scanned_at);
  const branchName = activeProject?.branch ?? null;

  const qualityGate = metricValue(metrics, 'alert_status');
  const lastCommit = formatDate(metricValue(metrics, 'last_commit_date', null));

  const kpis = [
    { label: 'Объяснено проблем', value: report ? report.counts.total : '—', hint: 'GigaChat' },
    { label: 'Баги', value: metricNumber(metrics, 'bugs'), hint: 'SonarQube' },
    { label: 'Код-смеллы', value: metricNumber(metrics, 'code_smells'), hint: 'SonarQube' },
    { label: 'Уязвимости', value: metricNumber(metrics, 'vulnerabilities'), hint: 'SonarQube' },
    { label: 'Покрытие тестами', value: `${metricValue(metrics, 'coverage', '0')}%`, hint: 'Line coverage' },
    { label: 'Технический долг', value: formatDebt(metricValue(metrics, 'sqale_index')), hint: 'Оценка SonarQube' },
  ];

  return (
    <div className="page">
      {pageNotice || (
        <>
      <header className="hero">
        <div className="hero-head">
          <div className="hero-top">
            <div className="brand">
              <span className="brand-mark">TD</span>
              <div>
                <p className="brand-name">TechDebtManager</p>
                <p className="brand-sub">SonarQube → GigaChat → React</p>
              </div>
            </div>

            <div className="user-menu" ref={menuRef}>
              <button
                type="button"
                className="user-menu-toggle"
                onClick={() => setMenuOpen((open) => !open)}
                aria-haspopup="menu"
                aria-expanded={menuOpen}
              >
                <span className="user-avatar">
                  {user.username.slice(0, 1).toUpperCase()}
                </span>
                {user.username}
                <span className={`user-caret${menuOpen ? ' open' : ''}`} aria-hidden="true">
                  ▾
                </span>
              </button>

              {menuOpen && (
                <div className="user-menu-pop" role="menu">
                  <button
                    type="button"
                    role="menuitem"
                    onClick={() => {
                      setMenuOpen(false);
                      setAccountOpen(true);
                    }}
                  >
                    Аккаунт
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    className="user-menu-logout"
                    onClick={handleLogout}
                  >
                    Выйти
                  </button>
                </div>
              )}
            </div>
          </div>

          <div className="hero-actions">
            {(projects.length > 0 || data) && (
              <div className="hero-meta">
                {projects.length > 0 && (
                  <label className="project-switcher">
                    проект:
                    <select
                      value={activeDirectory ?? ''}
                      onChange={(event) => selectProject(event.target.value)}
                    >
                      {projects.map((item) => (
                        <option key={item.directory} value={item.directory}>
                          {[item.repo, item.branch && `ветка ${item.branch}`, formatDateTime(item.scanned_at) ?? 'без даты']
                            .filter(Boolean)
                            .join(' · ')}
                        </option>
                      ))}
                    </select>
                  </label>
                )}

                {data && (
                  <>
                    {projects.length === 0 && (
                      <span>
                        project: <b>{sonar?.project_key ?? '—'}</b>
                      </span>
                    )}
                    {branchName && (
                      <span>
                        ветка: <b>{branchName}</b>
                      </span>
                    )}
                    <span>
                      ncloc: <b>{metricNumber(metrics, 'ncloc')}</b>
                    </span>
                    {scannedAt && (
                      <span>
                        проверено: <b>{scannedAt}</b>
                      </span>
                    )}
                    {scanDuration && (
                      <span>
                        сканирование: <b>{scanDuration}</b>
                      </span>
                    )}
                    {lastCommit && (
                      <span>
                        последний коммит: <b>{lastCommit}</b>
                      </span>
                    )}
                    {qualityGate !== '—' && (
                      <span className={`gate gate-${String(qualityGate).toLowerCase()}`}>
                        Quality Gate: {qualityGate}
                      </span>
                    )}
                  </>
                )}
              </div>
            )}

            <button
              type="button"
              className="check-button"
              onClick={() => openCheck(null)}
            >
              <span className="check-button-plus">+</span>
              Проверить репозиторий
            </button>

            {activeProject && (
              <button
                type="button"
                className="ghost-button"
                onClick={() => openCheck(activeProject)}
              >
                Перепроверить
              </button>
            )}

            {activeProject && (
              <button
                type="button"
                className="ghost-button project-remove"
                onClick={handleDeleteProject}
                disabled={deleting}
              >
                {deleting ? 'Удаляю…' : 'Удалить проект'}
              </button>
            )}

          </div>
        </div>

        {projectActionError && <p className="project-error">{projectActionError}</p>}

        <h1>Технический долг человеческим языком</h1>

        {data ? (
          <>
            <p className="hero-lead">
              {!report ? (
                <>
                  GigaChat-объяснения для этой проверки не сохранены — показаны метрики и
                  проблемы из отчёта SonarQube.
                </>
              ) : report.counts.total > 0 ? (
                <>
                  GigaChat объяснил {report.counts.total}{' '}
                  {plural(report.counts.total, 'проблему', 'проблемы', 'проблем')} из отчёта
                  SonarQube и расставил их по важности — от критичных к косметическим.
                </>
              ) : (
                <>SonarQube не нашёл проблем в этом проекте — проверка чистая.</>
              )}
            </p>

            <div className="kpis">
              {kpis.map((item) => (
                <div className="kpi" key={item.label}>
                  <p className="kpi-label">{item.label}</p>
                  <p className="kpi-value">{item.value}</p>
                  <p className="kpi-hint">{item.hint}</p>
                </div>
              ))}
            </div>
          </>
        ) : (
          <p className="hero-lead">
            История проверок пуста — добавьте репозиторий, и GigaChat объяснит его технический
            долг человеческим языком. Результат появится здесь.
          </p>
        )}
      </header>

      {data && (
        <>
          {report && !report.hasStructure && report.counts.total > 0 && (
        <p className="notice">
          Не удалось разобрать структуру ответа GigaChat — ниже приведён полный текст.
        </p>
      )}

      {report && report.counts.total === 0 && (
        <p className="empty">
          SonarQube не нашёл проблем в этом проекте — технический долг не обнаружен.
          Можно проверить другой репозиторий.
        </p>
      )}

      {!report && sonarIssues.length > 0 && (
        <CollapsibleSection
          title="Проблемы SonarQube"
          subtitle="Отчёт GigaChat за эту проверку не сохранился — показаны исходные находки SonarQube"
        >
          <div className="findings">
            {sonarIssues.map((issue) => (
              <article className="card no-rank" key={issue.key}>
                <div className="card-content">
                  <div className="card-head">
                    <span className="pill">{issue.severity}</span>
                    <span className="location">
                      {issue.file}
                      {issue.line ? <b>:{issue.line}</b> : null}
                    </span>
                    <span className="pill">{issue.type}</span>
                  </div>

                  <p className="finding-text">{issue.message}</p>

                  <p className="sonar">
                    SonarQube: правило <b>{issue.rule}</b>
                  </p>
                </div>
              </article>
            ))}
          </div>
        </CollapsibleSection>
      )}

      {!report && sonarIssues.length === 0 && (
        <p className="empty">
          SonarQube не нашёл проблем в этом проекте — технический долг не обнаружен.
        </p>
      )}

      {report?.hasStructure && (
        <CollapsibleSection
          title="Ранжированные проблемы"
          subtitle="Объяснения и приоритеты — от GigaChat, severity и правила — из SonarQube"
          actions={
            <div className="filters">
              {FILTERS.map((item) => {
                const count =
                  item.id === 'all' ? report.counts.total : report.counts[item.id];
                return (
                  <button
                    key={item.id}
                    type="button"
                    className={filter === item.id ? 'active' : ''}
                    onClick={() => setFilter(item.id)}
                  >
                    {item.label}
                    <span>{count}</span>
                  </button>
                );
              })}
            </div>
          }
        >
          <div className="findings">
            {visibleFindings.length ? (
              visibleFindings.map((finding) => (
                <FindingCard key={finding.id} finding={finding} />
              ))
            ) : (
              <p className="empty">Проблем с таким уровнем важности нет.</p>
            )}
          </div>
        </CollapsibleSection>
      )}

      {report && report.generalRecommendations.length > 0 && (
        <CollapsibleSection title="Общие рекомендации">
          <div className="recs">
            {report.generalRecommendations.map((item) => (
              <article className="rec" key={item.id}>
                <h3>{item.title}</h3>
                <p>{item.text}</p>
              </article>
            ))}
          </div>
        </CollapsibleSection>
      )}

          {report && (
            <details className="raw">
              <summary>Полный ответ GigaChat ({report.raw.length} символов)</summary>
              <pre>{report.raw}</pre>
            </details>
          )}
        </>
      )}
        </>
      )}

      <CheckDialog
        open={checkOpen}
        onClose={closeCheck}
        onFinished={refreshData}
        initialRepo={rescanProject?.repo_url || ''}
        projectKey={rescanProject?.project_key || null}
      />
    </div>
  );
}

export default App;
