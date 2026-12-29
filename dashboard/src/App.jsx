import { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from 'react';
// Страница и выбранный проект запоминаются в браузере, чтобы перезапуск
// страницы не возвращал пользователя на главную.
const VIEW_STORAGE_KEY = 'tdm_view';
const PROJECT_STORAGE_KEY = 'tdm_project';
const KNOWN_VIEWS = ['landing', 'login', 'dashboard', 'account', 'admin'];

function readStoredView() {
  try {
    const saved = localStorage.getItem(VIEW_STORAGE_KEY);
    return KNOWN_VIEWS.includes(saved) ? saved : 'landing';
  } catch {
    return 'landing';
  }
}

function readStoredProject() {
  try {
    return localStorage.getItem(PROJECT_STORAGE_KEY) || null;
  } catch {
    return null;
  }
}

function storeValue(key, value) {
  try {
    if (value === null) localStorage.removeItem(key);
    else localStorage.setItem(key, value);
  } catch {
    // Хранилище недоступно: просто не запоминаем.
  }
}

import {
  LEVELS,
  localizeCweText,
  localizeFindingMessage,
  parseGigachatReport,
  semgrepSeverityLabel,
  severityLabel,
  typeLabel,
} from './gigachatReport';
import CheckDialog from './CheckDialog';
import ActionHistoryDialog from './ActionHistoryDialog';
import Login from './Login';
import Landing from './Landing';
import HelpDialog from './HelpDialog';
import Footer from './Footer';
import './App.css';
import './theme-dark.css';

// Админка и личный кабинет грузятся отдельными чанками: страница отчёта
// не тянет их код.
const Account = lazy(() => import('./Account'));
const Admin = lazy(() => import('./Admin'));
const PAGE_FALLBACK = (
  <div className="page">
    <div className="empty empty-loading">
      <span className="loader-ring" aria-hidden="true" />
      Загружаю…
    </div>
  </div>
);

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

// Файлы отчёта отдаёт API: он проверяет доступ пользователя к репозиторию.
async function fetchPipelineFile(projectKey, name, { optional = false, run = null } = {}) {
  if (!projectKey) throw new Error(`${name}: проект не выбран`);
  const query = run ? `?run=${encodeURIComponent(run)}` : '';
  const response = await fetch(
    `/api/projects/${encodeURIComponent(projectKey)}/files/${name}${query}`,
    { cache: 'no-store' },
  );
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

async function loadPipelineData(projectKey, { withReport = true, run = null } = {}) {
  const [reportResponse, sonarResponse, semgrepResponse, roadmapResponse, comparisonResponse] = await Promise.all([
    withReport
      ? fetchPipelineFile(projectKey, 'gigachat_explanations.txt', { optional: true, run })
      : null,
    fetchPipelineFile(projectKey, 'sonar_full_data.json', { optional: true, run }),
    fetchPipelineFile(projectKey, 'semgrep_full_data.json', { optional: true, run }),
    fetchPipelineFile(projectKey, 'roadmap.json', { optional: true, run }),
    fetchPipelineFile(projectKey, 'comparison.json', { optional: true, run }),
  ]);

  if (!sonarResponse) {
    throw new Error('sonar_full_data.json: HTTP 404');
  }

  let roadmap = null;
  if (roadmapResponse) {
    try {
      roadmap = await roadmapResponse.json();
    } catch {
      roadmap = null;
    }
  }

  let comparison = null;
  if (comparisonResponse) {
    try {
      comparison = await comparisonResponse.json();
    } catch {
      comparison = null;
    }
  }

  let semgrep = null;
  if (semgrepResponse) {
    try {
      semgrep = await semgrepResponse.json();
    } catch {
      semgrep = null;
    }
  }

  return {
    report: reportResponse ? parseGigachatReport(await reportResponse.text()) : null,
    sonar: await sonarResponse.json(),
    semgrep,
    roadmap,
    comparison,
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

const COMPARISON_LABELS = {
  issues: 'Проблем SonarQube',
  bugs: 'Баги',
  code_smells: 'Код-смеллы',
  vulnerabilities: 'Уязвимости',
  coverage: 'Покрытие тестами',
  sqale_index: 'Технический долг',
  duplicated_lines_density: 'Дублирование кода',
  open_issues: 'Открытые issues репозитория',
  commits_last_90_days: 'Коммиты за 90 дней',
  active_authors_last_90_days: 'Активные авторы',
  contributors: 'Участники',
};

function comparisonSuffix(key) {
  if (key === 'coverage' || key === 'duplicated_lines_density') return '%';
  if (key === 'sqale_index') return ' мин';
  return '';
}

function formatComparisonValue(value, key) {
  if (value === null || value === undefined) return '—';
  const number = Number(value);
  const text = Number.isFinite(number)
    ? new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 2 }).format(number)
    : String(value);
  return `${text}${comparisonSuffix(key)}`;
}

function formatPercent(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return '—';
  const sign = number > 0 ? '+' : '';
  return `${sign}${new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 1 }).format(number)}%`;
}

function formatComparisonDelta(item) {
  if (item.delta === null || item.delta === undefined) return '—';
  const delta = Number(item.delta);
  if (!Number.isFinite(delta)) return '—';
  const sign = delta > 0 ? '+' : '';
  const deltaText = `${sign}${new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 2 }).format(delta)}${comparisonSuffix(item.key)}`;
  if (item.delta_percent === null || item.delta_percent === undefined) return deltaText;
  return `${deltaText} (${formatPercent(item.delta_percent)})`;
}

function comparisonDeltaClass(item) {
  const delta = Number(item.delta);
  if (!Number.isFinite(delta) || delta === 0) return 'same';
  const improved = item.direction === 'up' ? delta > 0 : delta < 0;
  return improved ? 'better' : 'worse';
}

function formatDateTimeFull(timestamp) {
  if (!timestamp) return null;

  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) return null;

  return new Intl.DateTimeFormat('ru-RU', {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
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
            {finding.sonar.source === 'semgrep' ? 'Semgrep' : 'SonarQube'}:{' '}
            <b>{severityLabel(finding.sonar.severity)}</b> · правило {finding.sonar.rule}
            {finding.sonar.semgrep_severity
              ? ` · ${semgrepSeverityLabel(finding.sonar.semgrep_severity)}`
              : ''}
            {finding.sonar.effort ? ` · ${finding.sonar.effort}` : ''}
          </p>
        )}
      </div>
    </article>
  );
}

function filterRuns(runs, runSearchInput, runFilter) {
  const query = runSearchInput.trim().toLowerCase();
  return runs
    .map((item, index) => ({ item, index }))
    .filter(({ item, index }) => {
      if (query) {
        const haystack = [formatDateTime(item.scanned_at), item.run, item.issues]
          .filter((value) => value !== null && value !== undefined)
          .join(' ')
          .toLowerCase();
        if (!haystack.includes(query)) return false;
      }
      if (runFilter === 'issues') return Number(item.issues) > 0;
      if (runFilter === 'clean') return item.issues === 0;
      if (runFilter === 'compared') return index > 0;
      return true;
    });
}

function PageNotice({ error, data, historyEmpty, onCheck }) {
  if (error) {
    return (
      <div className="notice">
        Не удалось загрузить данные пайплайна: {error}
        <br />
        Запустите проверку репозитория — результат появится здесь автоматически.
        <br />
        <button type="button" className="check-button" onClick={() => onCheck(null)}>
          <span className="check-button-plus">+</span>
          Проверить репозиторий
        </button>
      </div>
    );
  }
  if (!data && !historyEmpty) {
    return (
      <div className="empty empty-loading">
        <span className="loader-ring" aria-hidden="true" />
        Загружаю данные пайплайна…
      </div>
    );
  }
  return null;
}

function HeroLead({ data, report }) {
  if (!data) {
    return (
      <p className="hero-lead">
        История проверок пуста — добавьте репозиторий, и GigaChat объяснит его технический
        долг человеческим языком. Результат появится здесь.
      </p>
    );
  }
  if (!report) {
    return (
      <p className="hero-lead">
        GigaChat-объяснения для этой проверки не сохранены — показаны метрики и
        проблемы из отчётов SonarQube и Semgrep.
      </p>
    );
  }
  if (report.counts.total > 0) {
    return (
      <p className="hero-lead">
        GigaChat объяснил {report.counts.total}{' '}
        {plural(report.counts.total, 'проблему', 'проблемы', 'проблем')} из отчётов
        SonarQube и Semgrep и расставил их по важности — от критичных к косметическим.
      </p>
    );
  }
  return (
    <p className="hero-lead">
      SonarQube и Semgrep не нашли проблем в этом проекте — проверка чистая.
    </p>
  );
}

function HeroHeader({
  goLanding,
  menuRef,
  menuOpen,
  setMenuOpen,
  user,
  setView,
  handleLogout,
  projects,
  activeDirectory,
  selectProject,
  data,
  sonar,
  branchName,
  metrics,
  scannedAt,
  scanDuration,
  lastCommit,
  qualityGate,
  openCheck,
  activeProject,
  setHelpOpen,
  setHistoryOpen,
  handleDeleteProject,
  deleting,
  projectActionError,
  onDownloadReport,
  downloadingReport,
  report,
  kpis,
}) {
  return (
      <header className="hero">
        <div className="hero-head">
          <div className="hero-top">
            <button
              type="button"
              className="brand brand-home"
              onClick={goLanding}
              title="На главную страницу"
            >
              <span className="brand-mark">TD</span>
              <div>
                <p className="brand-name">TechDebtManager</p>
                <p className="brand-sub">SonarQube + Semgrep → GigaChat → React</p>
              </div>
            </button>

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
                  {user.role === 'admin' && (
                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        setMenuOpen(false);
                        setView('admin');
                      }}
                    >
                      Пользователи
                    </button>
                  )}
                  <button
                    type="button"
                    role="menuitem"
                    onClick={() => {
                      setMenuOpen(false);
                      setView('account');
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

            <button
              type="button"
              className="help-button"
              onClick={() => setHelpOpen(true)}
              title="Как пользоваться сканером"
              aria-label="Как пользоваться сканером"
            >
              ?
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
                className="ghost-button"
                onClick={onDownloadReport}
                disabled={downloadingReport}
              >
                {downloadingReport ? 'Готовлю PDF…' : 'Скачать отчёт'}
              </button>
            )}

            {activeProject && (
              <button
                type="button"
                className="ghost-button"
                onClick={() => setHistoryOpen(true)}
              >
                История действий
              </button>
            )}

            {activeProject && activeProject.can_delete !== false && (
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

        <HeroLead data={data} report={report} />
        {data && (
          <div className="kpis">
            {kpis.map((item) => (
              <div className="kpi" key={item.label}>
                <p className="kpi-label">{item.label}</p>
                <p className="kpi-value">{item.value}</p>
                <p className="kpi-hint">{item.hint}</p>
              </div>
            ))}
          </div>
        )}
      </header>
  );
}

function RunTabsSection({
  projectRunsList,
  filteredRuns,
  runSearch,
  setRunSearch,
  runFilter,
  setRunFilter,
  latestRun,
  selectedRun,
  selectRun,
}) {
  if (projectRunsList.length <= 1) return null;
  return (
              <section className="section run-tabs-section" aria-label="Проверки проекта">
                <div className="section-head">
                  <div>
                    <h2>Проверки проекта</h2>
                    <p className="section-sub">
                      Выберите проверку, чтобы открыть её отчёт и сравнение с предыдущей
                    </p>
                  </div>
                </div>
                <div className="run-tabs-controls">
                  <input
                    type="search"
                    className="run-search"
                    value={runSearch}
                    onChange={(event) => setRunSearch(event.target.value)}
                    placeholder="Поиск по дате или id проверки"
                    aria-label="Поиск в истории проверок"
                  />
                  <select
                    className="run-filter"
                    value={runFilter}
                    onChange={(event) => setRunFilter(event.target.value)}
                    aria-label="Фильтр проверок"
                  >
                    <option value="all">Все проверки</option>
                    <option value="issues">С проблемами</option>
                    <option value="clean">Без проблем</option>
                    <option value="compared">Есть сравнение</option>
                  </select>
                  <span className="admin-usage admin-filter-count">
                    показано {filteredRuns.length} из {projectRunsList.length}
                  </span>
                </div>
                {filteredRuns.length === 0 ? (
                  <p className="empty">Проверки не найдены.</p>
                ) : (
                  <div className="run-tabs" role="tablist">
                    {filteredRuns.map(({ item, index }) => {
                      const isLatest = index === 0;
                      const active = (selectedRun ?? latestRun) === item.run;
                      return (
                        <button
                          key={item.run}
                          type="button"
                          role="tab"
                          aria-selected={active}
                          className={`run-tab${active ? ' active' : ''}`}
                          onClick={() => selectRun(isLatest ? null : item.run)}
                        >
                          <b>{formatDateTime(item.scanned_at) ?? item.run}</b>
                          <span>
                            {isLatest ? 'последняя' : 'прошлая'}
                            {item.issues != null ? ` · проблем: ${item.issues}` : ''}
                            {index > 0 ? ' · есть сравнение' : ' · первая'}
                          </span>
                        </button>
                      );
                    })}
                  </div>
                )}
              </section>
  );
}

function repoSubtitle(repoMetrics) {
  const provider = repoMetrics.provider === 'gitlab' ? 'GitLab' : 'GitHub';
  const fetchedAt = repoMetrics.fetched_at
    ? `, получены ${formatDateTime(repoMetrics.fetched_at) ?? repoMetrics.fetched_at}`
    : '';
  return `Источник — ${provider} API${fetchedAt}`;
}

function RepoMetricsSection({ repoMetrics }) {
  if (!repoMetrics || Object.keys(repoMetrics).length === 0) return null;
  return (
              <CollapsibleSection
                title="Метрики репозитория"
                subtitle={repoSubtitle(repoMetrics)}
              >
                <div className="repo-metrics">
                  {[
                    ['Звёзды', repoMetrics.stars],
                    ['Форки', repoMetrics.forks],
                    ['Открытые issues', repoMetrics.open_issues],
                    ['Коммиты за 90 дней', repoMetrics.commits_last_90_days],
                    ['Активные авторы', repoMetrics.active_authors_last_90_days],
                    ['Участники', repoMetrics.contributors],
                    [
                      'Среднее время до merge',
                      repoMetrics.avg_merge_hours === null || repoMetrics.avg_merge_hours === undefined
                        ? null
                        : `${repoMetrics.avg_merge_hours} ч`,
                    ],
                    ['Последняя активность', formatDateTimeFull(repoMetrics.pushed_at)],
                  ]
                    .filter(([, value]) => value !== null && value !== undefined && value !== '')
                    .map(([label, value]) => (
                      <div className="repo-metric" key={label}>
                        <span>{label}</span>
                        <b>
                          {typeof value === 'number'
                            ? new Intl.NumberFormat('ru-RU').format(value)
                            : value}
                        </b>
                      </div>
                    ))}
                </div>
              </CollapsibleSection>
  );
}

function prioritizationSubtitle(roadmapData) {
  const source = roadmapData.source?.includes('ml')
    ? 'ML-модель (логистическая регрессия)'
    : 'GigaChat';
  const ml = roadmapData.ml?.disagreement_percent;
  const disagreement = ml != null ? ` · расхождение с экспертом ${ml}%` : '';
  const rules = roadmapData.source === 'rules' ? ' · запасные правила' : '';
  return `${source}: технический риск × бизнес-критичность, итог 1–100${disagreement}${rules}`;
}

function PrioritizationSection({ roadmapData }) {
  if (!roadmapData?.prioritization?.length) return null;
  return (
              <CollapsibleSection
                title="Приоритизация"
                subtitle={prioritizationSubtitle(roadmapData)}
              >
                <div className="priority-list">
                  {roadmapData.prioritization.map((item) => (
                    <article
                      className="priority-row"
                      key={`${item.rank}-${item.file}-${item.line}`}
                    >
                      <div className="rank">{item.rank}</div>
                      <div className="card-content">
                        <div className="card-head">
                          <span className={`pill priority-${item.level}`}>
                            {LEVELS[item.level]?.label ?? item.level}
                          </span>
                          <span className="location">
                            {item.file}
                            {item.line ? <b>:{item.line}</b> : null}
                          </span>
                          {item.severity && <span className="pill">{severityLabel(item.severity)}</span>}
                          {item.source === 'semgrep' && <span className="pill">Semgrep</span>}
                        </div>
                        <p className="finding-text">{item.title}</p>
                        <div className="score-row">
                          <span>Риск: <b>{item.technical_risk}</b>/10</span>
                          <span>Бизнес-критичность: <b>{item.business_criticality}</b>/10</span>
                          <span>Приоритет: <b>{item.score}</b>/100</span>
                        </div>
                        {item.reason && (
                          <p className="label">
                            <span>Почему такой приоритет.</span> {item.reason}
                          </p>
                        )}
                      </div>
                    </article>
                  ))}
                </div>
              </CollapsibleSection>
  );
}

function RoadmapSection({ roadmapData }) {
  if (!roadmapData?.roadmap?.phases?.length) return null;
  return (
              <CollapsibleSection
                title="Roadmap модернизации"
                subtitle="План работ от GigaChat: порядок, сроки и ожидаемый эффект"
              >
                {roadmapData.roadmap.summary && (
                  <p className="roadmap-summary">{roadmapData.roadmap.summary}</p>
                )}
                <div className="roadmap">
                  {roadmapData.roadmap.phases.map((phase) => (
                    <article className="roadmap-phase" key={`${phase.name}-${phase.period || ''}`}>
                      <div className="roadmap-phase-head">
                        <h3>{phase.name}</h3>
                        {phase.period && <span className="pill">{phase.period}</span>}
                      </div>
                      {phase.goal && <p className="roadmap-goal">{phase.goal}</p>}
                      <ul className="roadmap-items">
                        {(phase.items || []).map((item) => (
                          <li key={`${item.file}-${item.line || ''}-${item.action}`}>
                            <div className="roadmap-item-head">
                              <span className={`pill priority-${item.priority}`}>
                                {LEVELS[item.priority]?.label ?? item.priority}
                              </span>
                              <b>{item.action}</b>
                            </div>
                            {(item.file || item.effort) && (
                              <p className="roadmap-meta">
                                {item.file}
                                {item.line ? `:${item.line}` : ''}
                                {item.effort && item.effort !== 'неизвестно'
                                  ? ` · трудозатраты: ${item.effort}`
                                  : ''}
                              </p>
                            )}
                            {item.effect && <p className="roadmap-effect">{item.effect}</p>}
                          </li>
                        ))}
                      </ul>
                    </article>
                  ))}
                </div>
              </CollapsibleSection>
  );
}

function ComparisonSection({ comparisonData, leadComparison, leadHasBoth }) {
  if (!comparisonData) return null;
  return (
    <>
            {!comparisonData.available && (
              <CollapsibleSection title="Сравнение с предыдущей проверкой">
                <p className="empty">
                  {comparisonData.reason ||
                    'Это первая проверка проекта — сравнивать не с чем.'}
                </p>
              </CollapsibleSection>
            )}

            {comparisonData.available && (
              <CollapsibleSection
                title="Сравнение с предыдущей проверкой"
                subtitle={`Предыдущая проверка ${formatDateTime(comparisonData.previous?.scanned_at) ?? '—'} → выбранная проверка ${formatDateTime(comparisonData.current?.scanned_at) ?? '—'}`}
              >
                {leadComparison && (
                  <div className={`lead-compare${leadComparison.target_met ? ' lead-met' : ''}`}>
                    <div className="lead-head">
                      <h3>Change lead time</h3>
                      <span className={`compare-badge ${leadComparison.target_met ? 'better' : 'same'}`}>
                        {leadComparison.target_met ? 'Цель −15% достигнута' : 'Цель −15%'}
                      </span>
                    </div>
                    {(leadComparison.before != null || leadComparison.after != null) && (
                      <div className="lead-values">
                        <span>
                          <b>
                            {leadComparison.before != null
                              ? formatComparisonValue(leadComparison.before, 'lead')
                              : '—'}
                          </b>{' '}
                          ч до
                        </span>
                        <span className="lead-arrow" aria-hidden="true">
                          →
                        </span>
                        <span>
                          <b>
                            {leadComparison.after != null
                              ? formatComparisonValue(leadComparison.after, 'lead')
                              : '—'}
                          </b>{' '}
                          ч после
                        </span>
                        {leadHasBoth && (
                          <span
                            className={`lead-delta ${
                              Number(leadComparison.delta) < 0 ? 'better' : 'worse'
                            }`}
                          >
                            {formatPercent(leadComparison.delta_percent)}
                          </span>
                        )}
                      </div>
                    )}
                    <p className="lead-hint">
                      {leadHasBoth
                        ? 'Среднее время от создания PR/MR до слияния. Цель пилота: снижение на 15% и более после внедрения рекомендаций.'
                        : 'Нет данных о слиянии PR/MR в GitHub/GitLab API хотя бы в одной из проверок — Change lead time не рассчитан.'}
                    </p>
                  </div>
                )}

                {comparisonData.metrics?.length > 0 && (
                  <div className="compare-table" role="table" aria-label="Сравнение метрик до и после">
                    <div className="compare-row compare-row-head" role="row">
                      <span>Метрика</span>
                      <span>До</span>
                      <span>После</span>
                      <span>Изменение</span>
                    </div>
                    {comparisonData.metrics.map((item) => (
                      <div className="compare-row" role="row" key={item.key}>
                        <span>{COMPARISON_LABELS[item.key] || item.key}</span>
                        <b>{formatComparisonValue(item.before, item.key)}</b>
                        <b>{formatComparisonValue(item.after, item.key)}</b>
                        <span className={`compare-delta ${comparisonDeltaClass(item)}`}>
                          {formatComparisonDelta(item)}
                        </span>
                      </div>
                    ))}
                  </div>
                )}
              </CollapsibleSection>
          )}
    </>
  );
}

function semgrepSubtitle(semgrep, semgrepSummary, semgrepFindings) {
  const total = semgrepSummary.total ?? semgrepFindings.length;
  const version = semgrep.version ? ` · Semgrep ${semgrep.version}` : '';
  return `Статический анализ безопасности кода · находок: ${total}${version}`;
}

function SemgrepSection({ semgrep, semgrepFindings, semgrepSummary }) {
  if (!semgrep) return null;
  return (
              <CollapsibleSection
                title="Semgrep"
                subtitle={semgrepSubtitle(semgrep, semgrepSummary, semgrepFindings)}
              >
                <div className="repo-metrics">
                  {[
                    ['Находок', semgrepSummary.total ?? semgrepFindings.length],
                    ['Ошибки', semgrepSummary.by_semgrep_severity?.ERROR ?? 0],
                    ['Предупреждения', semgrepSummary.by_semgrep_severity?.WARNING ?? 0],
                    ['Информация', semgrepSummary.by_semgrep_severity?.INFO ?? 0],
                    ['Файлов проверено', semgrepSummary.files_scanned ?? 0],
                    ['Ошибок сканирования', semgrepSummary.errors ?? 0],
                  ].map(([label, value]) => (
                    <div className="repo-metric" key={label}>
                      <span>{label}</span>
                      <b>{new Intl.NumberFormat('ru-RU').format(Number(value) || 0)}</b>
                    </div>
                  ))}
                </div>
                {semgrepFindings.length > 0 ? (
                  <div className="findings">
                    {semgrepFindings.map((item, index) => (
                      <article
                        className="card no-rank"
                        key={item.id || `${item.rule}-${item.file}-${item.line}-${index}`}
                      >
                        <div className="card-content">
                          <div className="card-head">
                            <span className="pill">
                              {semgrepSeverityLabel(item.semgrep_severity || item.severity)}
                            </span>
                            <span className="location">
                              {item.file}
                              {item.line ? <b>:{item.line}</b> : null}
                            </span>
                            <span className="pill">{typeLabel(item.type)}</span>
                          </div>
                          <p className="finding-text">{localizeFindingMessage(item)}</p>
                          <p className="sonar">
                            Semgrep: правило <b>{item.rule}</b>
                            {item.cwe?.length
                              ? ` · ${item.cwe.map(localizeCweText).join(', ')}`
                              : ''}
                          </p>
                        </div>
                      </article>
                    ))}
                  </div>
                ) : (
                  <p className="empty">Semgrep не нашёл проблем безопасности в этом проекте.</p>
                )}
              </CollapsibleSection>
  );
}

function ReportSections({ report, sonarIssues, filter, setFilter, visibleFindings }) {
  return (
    <>
                {report && !report.hasStructure && report.counts.total > 0 && (
              <p className="notice">
                Не удалось разобрать структуру ответа GigaChat — ниже приведён полный текст.
              </p>
            )}

            {report && report.counts.total === 0 && (
              <p className="empty">
                SonarQube и Semgrep не нашли проблем в этом проекте — технический долг не обнаружен.
                Можно проверить другой репозиторий.
              </p>
            )}

            {!report && sonarIssues.length > 0 && (
              <CollapsibleSection
                title="Проблемы SonarQube и Semgrep"
                subtitle="Отчёт GigaChat за эту проверку не сохранился — показаны исходные находки SonarQube и Semgrep"
              >
                <div className="findings">
                  {sonarIssues.map((issue) => (
                    <article className="card no-rank" key={issue.key}>
                      <div className="card-content">
                        <div className="card-head">
                          <span className="pill">{severityLabel(issue.severity)}</span>
                          <span className="location">
                            {issue.file}
                            {issue.line ? <b>:{issue.line}</b> : null}
                          </span>
                          <span className="pill">{typeLabel(issue.type)}</span>
                        </div>

                        <p className="finding-text">{localizeFindingMessage(issue)}</p>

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
                SonarQube и Semgrep не нашли проблем в этом проекте — технический долг не обнаружен.
              </p>
            )}

            {report?.hasStructure && (
              <CollapsibleSection
                title="Ранжированные проблемы"
                subtitle="Объяснения и приоритеты — от GigaChat, severity и правила — из SonarQube и Semgrep"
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
  );
}

function nextViewFor(view, authChecked, user) {
  if (!authChecked) return null;
  if (!user && !['landing', 'login'].includes(view)) return 'landing';
  if (user && view === 'login') return 'dashboard';
  if (user && view === 'admin' && user.role !== 'admin') return 'dashboard';
  return null;
}

function pickProject(entries) {
  const storedDirectory = readStoredProject();
  return entries.find((item) => item.directory === storedDirectory) ?? entries[0] ?? null;
}

async function loadProjectBundle(project) {
  if (!project) return null;
  await prepareProject(project);
  return loadPipelineData(project.project_key ?? null, {
    withReport: Boolean(project.has_report),
  });
}

async function deleteProjectRequest(project) {
  const label = [project.repo || project.project_key, project.branch]
    .filter(Boolean)
    .join(' · ');
  const confirmed = window.confirm(
    `Удалить «${label}»?\n\n` +
      'Проект будет удалён из истории проверок, из SonarQube и вместе со скачанным кодом (workspace/).',
  );
  if (!confirmed) return false;
  const response = await fetch(`/api/projects/${encodeURIComponent(project.project_key)}`, {
    method: 'DELETE',
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    throw new Error(payload?.detail || `HTTP ${response.status}`);
  }
  return true;
}

function projectLabel(project) {
  if (!project) return '';
  return [project.repo || project.project_key, project.branch]
    .filter(Boolean)
    .join(' · ');
}

function AppGate({ authChecked, user, view, setUser, setView, goLanding, goDashboard, handleLogout, children }) {
  if (!authChecked) {
    return (
      <div className="page">
        <div className="empty empty-loading">
          <span className="loader-ring" aria-hidden="true" />
          Проверяю вход…
        </div>
      </div>
    );
  }
  if (!user) {
    if (view === 'login') {
      return (
        <Login
          onSuccess={(account) => {
            setUser(account);
            setView('dashboard');
          }}
          onBack={goLanding}
        />
      );
    }
    return <Landing user={null} onLogin={() => setView('login')} />;
  }
  if (view === 'landing') {
    return (
      <Landing
        user={user}
        onOpenDashboard={goDashboard}
        onLogout={handleLogout}
        onAccount={() => setView('account')}
        onAdmin={user.role === 'admin' ? () => setView('admin') : null}
      />
    );
  }
  if (view === 'admin' && user.role === 'admin') {
    return (
      <Suspense fallback={PAGE_FALLBACK}>
        <Admin
          user={user}
          onHome={goLanding}
          onDashboard={goDashboard}
          onAccount={() => setView('account')}
        />
      </Suspense>
    );
  }
  if (view === 'account') {
    return (
      <Suspense fallback={PAGE_FALLBACK}>
        <Account
          user={user}
          onLogout={handleLogout}
          onHome={goLanding}
          onDashboard={goDashboard}
          onAdmin={user.role === 'admin' ? () => setView('admin') : null}
        />
      </Suspense>
    );
  }
  return children;
}

function reportSlices(data) {
  const report = data?.report ?? null;
  const sonar = data?.sonar ?? null;
  const roadmapData = data?.roadmap ?? null;
  const repoMetrics = sonar?.repo_metrics ?? null;
  return { report, sonar, roadmapData, repoMetrics };
}

function semgrepSlices(data) {
  const semgrep = data?.semgrep ?? null;
  const semgrepFindings = semgrep?.findings ?? [];
  const semgrepSummary = semgrep?.summary ?? {};
  return { semgrep, semgrepFindings, semgrepSummary };
}

function comparisonSlices(data) {
  const comparisonData = data?.comparison ?? null;
  const leadComparison = comparisonData?.available
    ? comparisonData.change_lead_time ?? null
    : null;
  const leadHasBoth =
    leadComparison != null &&
    leadComparison.before != null &&
    leadComparison.after != null &&
    leadComparison.delta_percent != null;
  return { comparisonData, leadComparison, leadHasBoth };
}

function runSlices(projects, activeDirectory, selectedRun) {
  const activeProject = projects.find((item) => item.directory === activeDirectory) ?? null;
  const projectRunsList = activeProject?.runs ?? [];
  const latestRun = projectRunsList[0]?.run ?? activeProject?.run ?? null;
  const activeRunId = selectedRun ?? latestRun;
  const activeRun = projectRunsList.find((item) => item.run === activeRunId) ?? null;
  return {
    activeProject,
    projectRunsList,
    latestRun,
    activeRunId,
    activeRun,
    scanDuration: formatDuration(activeRun?.duration_seconds ?? activeProject?.duration_seconds),
    scannedAt: formatDateTime(activeRun?.scanned_at ?? activeProject?.scanned_at),
    branchName: activeProject?.branch ?? null,
  };
}

function filterFindings(findings, filter) {
  if (filter === 'all') return findings;
  return findings.filter((finding) => finding.level === filter);
}

function buildKpis(report, metrics) {
  return [
    { label: 'Объяснено проблем', value: report ? report.counts.total : '—', hint: 'GigaChat' },
    { label: 'Баги', value: metricNumber(metrics, 'bugs'), hint: 'SonarQube' },
    { label: 'Код-смеллы', value: metricNumber(metrics, 'code_smells'), hint: 'SonarQube' },
    { label: 'Уязвимости', value: metricNumber(metrics, 'vulnerabilities'), hint: 'SonarQube' },
    { label: 'Покрытие тестами', value: `${metricValue(metrics, 'coverage', '0')}%`, hint: 'Line coverage' },
    { label: 'Технический долг', value: formatDebt(metricValue(metrics, 'sqale_index')), hint: 'Оценка SonarQube' },
  ];
}

function App() {
  const [user, setUser] = useState(null);
  const [authChecked, setAuthChecked] = useState(false);
  const [data, setData] = useState(null);
  const [error, setError] = useState('');
  const [filter, setFilter] = useState('all');
  const [checkOpen, setCheckOpen] = useState(false);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [helpOpen, setHelpOpen] = useState(false);
  const [checkSession, setCheckSession] = useState(0);
  const [rescanProject, setRescanProject] = useState(null);
  const [reloadKey, setReloadKey] = useState(0);
  const [projects, setProjects] = useState([]);
  const [activeDirectory, setActiveDirectory] = useState(null);
  // Выбранная проверка проекта: null — последняя, иначе id из runs/<id>/.
  const [selectedRun, setSelectedRun] = useState(null);
  const [runSearch, setRunSearch] = useState('');
  const [runFilter, setRunFilter] = useState('all');
  const [historyEmpty, setHistoryEmpty] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [downloadingReport, setDownloadingReport] = useState(false);
  const [projectActionError, setProjectActionError] = useState('');
  const [view, setView] = useState(readStoredView);
  const [menuOpen, setMenuOpen] = useState(false);
  const goLanding = useCallback(() => {
    setView('landing');
    setMenuOpen(false);
  }, []);

  useEffect(() => {
    storeValue(VIEW_STORAGE_KEY, view);
  }, [view]);

  // Если сохранённая страница недоступна текущему пользователю — на дашборд.
  useEffect(() => {
    const next = nextViewFor(view, authChecked, user);
    if (next) setView(next);
  }, [authChecked, user, view]);
  const goDashboard = useCallback(() => {
    setView('dashboard');
    setMenuOpen(false);
  }, []);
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

  // После проверки обновляем счётчик использованных репозиториев в профиле.
  const refreshAfterCheck = useCallback(() => {
    refreshData();
    fetch('/api/auth/me', { cache: 'no-store' })
      .then((response) => (response.ok ? response.json() : null))
      .then((account) => {
        if (account) setUser(account);
      })
      .catch(() => {});
  }, [refreshData]);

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
      const project = pickProject(entries);
      setProjects(entries);
      setHistoryEmpty(entries.length === 0);
      setActiveDirectory(project?.directory ?? null);
      storeValue(PROJECT_STORAGE_KEY, project?.directory ?? null);
      setSelectedRun(null);
      try {
        const loaded = await loadProjectBundle(project);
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
    setCheckSession((value) => value + 1);
    setCheckOpen(true);
  }, []);

  const closeCheck = useCallback(() => {
    setCheckOpen(false);
    setRescanProject(null);
  }, []);

  // Возврат из мини-панели сканирования: окно открывается с тем же процессом.
  const reopenCheck = useCallback(() => {
    setCheckOpen(true);
  }, []);

  const handleLogout = useCallback(async () => {
    await fetch('/api/auth/logout', { method: 'POST' }).catch(() => {});
    setUser(null);
    setData(null);
    setProjects([]);
    setActiveDirectory(null);
    setHistoryEmpty(false);
    setMenuOpen(false);
    setView('landing');
  }, []);

  const selectProject = useCallback(
    async (directory) => {
      const project = projects.find((item) => item.directory === directory) ?? null;
      setActiveDirectory(directory);
      storeValue(PROJECT_STORAGE_KEY, directory);
      setHistoryOpen(false);
      setSelectedRun(null);
      setData(null);
      setError('');
      setProjectActionError('');

      try {
        await prepareProject(project);
        setData(
          await loadPipelineData(project?.project_key ?? null, {
            withReport: project ? project.has_report : true,
          }),
        );
      } catch (err) {
        setError(err.message);
      }
    },
    [projects],
  );

  // Переход по вкладке к одной из прошлых проверок проекта. Файлы проверки
  // лежат в data/projects/<проект>/runs/<id>/; сравнение — в её comparison.json.
  const selectRun = useCallback(
    async (runId) => {
      const project = projects.find((item) => item.directory === activeDirectory) ?? null;
      const nextRun = runId || null;
      setSelectedRun(nextRun);
      setData(null);
      setError('');
      try {
        setData(
          await loadPipelineData(project?.project_key ?? null, {
            withReport: true,
            run: nextRun,
          }),
        );
      } catch (err) {
        setError(err.message);
      }
    },
    [activeDirectory, projects],
  );

  // Полное удаление: папка проекта в data/projects, все проверки, скачанный код
  // (workspace/) и сам проект в SonarQube.
  const handleDeleteProject = useCallback(async () => {
    const project = projects.find((item) => item.directory === activeDirectory) ?? null;
    if (!project || deleting) return;
    setDeleting(true);
    setProjectActionError('');
    try {
      if (await deleteProjectRequest(project)) {
        setData(null);
        setActiveDirectory(null);
        storeValue(PROJECT_STORAGE_KEY, null);
        refreshData();
      }
    } catch (err) {
      setProjectActionError(`Не удалось удалить проект: ${err.message}`);
    } finally {
      setDeleting(false);
    }
  }, [activeDirectory, deleting, projects, refreshData]);

  const { report, sonar, roadmapData, repoMetrics } = reportSlices(data);
  const { semgrep, semgrepFindings, semgrepSummary } = semgrepSlices(data);
  const { comparisonData, leadComparison, leadHasBoth } = comparisonSlices(data);
  const {
    activeProject,
    projectRunsList,
    latestRun,
    activeRunId,
    scanDuration,
    scannedAt,
    branchName,
  } = runSlices(projects, activeDirectory, selectedRun);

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

  const visibleFindings = filterFindings(findings, filter);
  const filteredRuns = filterRuns(projectRunsList, runSearch, runFilter);

  const qualityGate = metricValue(metrics, 'alert_status');
  const lastCommit = formatDate(metricValue(metrics, 'last_commit_date', null));
  const kpis = buildKpis(report, metrics);

  const activeProjectLabel = projectLabel(activeProject);

  // PDF собирается в браузере: модуль грузится только по нажатию кнопки.
  const handleDownloadReport = useCallback(async () => {
    if (!data || downloadingReport) return;
    setDownloadingReport(true);
    setProjectActionError('');
    try {
      const { downloadReportPdf } = await import('./reportPdf');
      await downloadReportPdf({
        project: activeProject,
        projectKey: activeProject?.project_key ?? sonar?.project_key ?? null,
        runId: activeRunId,
        report,
        sonar,
        semgrep,
        roadmapData,
        comparisonData,
        repoMetrics,
        kpis,
        qualityGate,
        lastCommit,
        scannedAt,
        scanDuration,
        branchName,
        findings,
        sonarIssues,
        metrics,
      });
    } catch (err) {
      setProjectActionError(`Не удалось скачать отчёт: ${err.message}`);
    } finally {
      setDownloadingReport(false);
    }
  }, [
    activeProject,
    activeRunId,
    branchName,
    comparisonData,
    data,
    downloadingReport,
    findings,
    kpis,
    lastCommit,
    metrics,
    qualityGate,
    report,
    repoMetrics,
    roadmapData,
    scanDuration,
    scannedAt,
    semgrep,
    sonar,
    sonarIssues,
  ]);

  return (
    <AppGate
      authChecked={authChecked}
      user={user}
      view={view}
      setUser={setUser}
      setView={setView}
      goLanding={goLanding}
      goDashboard={goDashboard}
      handleLogout={handleLogout}
    >
      <div className="page">
      <PageNotice error={error} data={data} historyEmpty={historyEmpty} onCheck={openCheck} />
      {(!error && (data || historyEmpty)) && (
        <>
          <HeroHeader
            goLanding={goLanding}
            menuRef={menuRef}
            menuOpen={menuOpen}
            setMenuOpen={setMenuOpen}
            user={user}
            setView={setView}
            handleLogout={handleLogout}
            projects={projects}
            activeDirectory={activeDirectory}
            selectProject={selectProject}
            data={data}
            sonar={sonar}
            branchName={branchName}
            metrics={metrics}
            scannedAt={scannedAt}
            scanDuration={scanDuration}
            lastCommit={lastCommit}
            qualityGate={qualityGate}
            openCheck={openCheck}
            activeProject={activeProject}
            setHelpOpen={setHelpOpen}
            setHistoryOpen={setHistoryOpen}
            handleDeleteProject={handleDeleteProject}
            deleting={deleting}
            projectActionError={projectActionError}
            onDownloadReport={handleDownloadReport}
            downloadingReport={downloadingReport}
            report={report}
            kpis={kpis}
          />

          {data && (
            <>
              <RunTabsSection
                projectRunsList={projectRunsList}
                filteredRuns={filteredRuns}
                runSearch={runSearch}
                setRunSearch={setRunSearch}
                runFilter={runFilter}
                setRunFilter={setRunFilter}
                latestRun={latestRun}
                selectedRun={selectedRun}
                selectRun={selectRun}
              />
              <RepoMetricsSection repoMetrics={repoMetrics} />
              <PrioritizationSection roadmapData={roadmapData} />
              <RoadmapSection roadmapData={roadmapData} />
              <ComparisonSection
                comparisonData={comparisonData}
                leadComparison={leadComparison}
                leadHasBoth={leadHasBoth}
              />
              <SemgrepSection
                semgrep={semgrep}
                semgrepFindings={semgrepFindings}
                semgrepSummary={semgrepSummary}
              />
              <ReportSections
                report={report}
                sonarIssues={sonarIssues}
                filter={filter}
                setFilter={setFilter}
                visibleFindings={visibleFindings}
              />
            </>
          )}
        </>
      )}

      <HelpDialog open={helpOpen} onClose={() => setHelpOpen(false)} />

      <CheckDialog
        open={checkOpen}
        onClose={closeCheck}
        onReopen={reopenCheck}
        onFinished={refreshAfterCheck}
        session={checkSession}
        initialRepo={rescanProject?.repo_url || ''}
        projectKey={rescanProject?.project_key || null}
        isAdmin={user?.role === 'admin'}
      />

      <ActionHistoryDialog
        open={historyOpen}
        projectKey={activeProject?.project_key || null}
        projectLabel={activeProjectLabel}
        onClose={() => setHistoryOpen(false)}
      />

      <Footer />
      </div>
    </AppGate>
  );
}

export default App;
