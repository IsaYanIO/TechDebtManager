import { useEffect, useRef, useState } from 'react';
import { LEVELS, parseGigachatReport } from './gigachatReport';

const STEPS = [
  { id: 'clone', label: 'Клонирование репозитория' },
  { id: 'sonar', label: 'Проверка SonarQube' },
  { id: 'semgrep', label: 'Проверка Semgrep' },
  { id: 'ml', label: 'ML-модель оценивает риски и приоритеты' },
  { id: 'explain', label: 'GigaChat объясняет каждый пункт и предлагает рефакторинг' },
];

function detailMessage(detail, status) {
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) return detail.map((item) => item.msg).join('; ');
  return `HTTP ${status}`;
}

async function requestJson(url, options) {
  const response = await fetch(url, options);
  const data = await response.json().catch(() => null);

  if (!response.ok) {
    const message = detailMessage(data?.detail, response.status);
    const error = new Error(message);
    error.status = response.status;
    throw error;
  }

  return data;
}

// Результаты отдаёт API: он проверяет доступ к репозиторию.
async function loadLatestSummary(projectKey) {
  const stamp = Date.now();
  const base = `/api/projects/${encodeURIComponent(projectKey)}/files`;
  const [reportResponse, sonarResponse, semgrepResponse] = await Promise.all([
    fetch(`${base}/gigachat_explanations.txt?ts=${stamp}`, { cache: 'no-store' }),
    fetch(`${base}/sonar_full_data.json?ts=${stamp}`, { cache: 'no-store' }),
    fetch(`${base}/semgrep_full_data.json?ts=${stamp}`, { cache: 'no-store' }),
  ]);

  if (!reportResponse.ok || !sonarResponse.ok) {
    throw new Error('результаты проверки ещё не сохранены');
  }

  return {
    report: parseGigachatReport(await reportResponse.text()),
    sonar: await sonarResponse.json(),
    semgrep: semgrepResponse.ok ? await semgrepResponse.json().catch(() => null) : null,
  };
}

function formatDuration(rawSeconds) {
  const total = Math.round(Number(rawSeconds));
  if (!Number.isFinite(total) || total <= 0) return '—';
  if (total < 60) return `${total} с`;

  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return seconds ? `${minutes} мин ${seconds} с` : `${minutes} мин`;
}

function stepState(index, job, activeIndex, failed) {
  if (job?.status === 'done') return 'done';
  if (failed) {
    if (activeIndex === -1) return 'idle';
    if (index < activeIndex) return 'done';
    return index === activeIndex ? 'error' : 'idle';
  }
  if (index < activeIndex) return 'done';
  return index === activeIndex ? 'active' : 'idle';
}

function stepSymbol(state, index) {
  if (state === 'active') return null;
  if (state === 'done') return '✓';
  if (state === 'error') return '!';
  return index + 1;
}

function checkHint(projectKey) {
  if (projectKey) {
    return 'Код репозитория скачается заново, а новый результат добавится в историю этого проекта — предыдущие проверки сохранятся.';
  }
  return 'Код скачается в workspace/, SonarQube и Semgrep проверят качество и безопасность, GigaChat объяснит и расставит проблемы по важности.';
}

function cancelHint(projectKey) {
  return projectKey
    ? 'Предыдущий результат проекта остался без изменений.'
    : 'Результат не сохранён.';
}

function slaLabel(value) {
  if (value === true) return 'Да';
  if (value === false) return 'Нет';
  return '—';
}

function stepIndex(job) {
  if (!job) return -1;
  if (job.stage === 'cloning') return 0;
  if (['scanning', 'collecting'].includes(job.stage)) return 1;
  if (job.stage === 'semgrep') return 2;
  if (job.stage === 'planning') return 3;
  if (job.stage === 'analyzing') return 4;
  if (job.stage === 'done') return STEPS.length;
  return -1;
}

// Ветка из ссылки на ветку: .../tree/<ветка> (в GitLab — .../-/tree/<ветка>).
function branchFromUrl(value) {
  try {
    const raw = value.trim();
    if (!raw) return '';
    const url = raw.includes('://') ? new URL(raw) : new URL(`https://${raw}`);
    const parts = url.pathname.split('/').filter(Boolean);
    const index = parts.indexOf('tree');
    if (index === -1) return '';
    const tail = parts.slice(index + 1);
    const dash = tail.indexOf('-');
    return (dash === -1 ? tail : tail.slice(0, dash)).join('/');
  } catch {
    return '';
  }
}

function typeClass(type) {
  return `type-${type.toLowerCase().replace(/[^a-z]+/g, '-')}`;
}

// Короткое имя репозитория для мини-окна: owner/repo.
function repoLabel(url) {
  if (!url) return '';
  const clean = String(url).trim().replace(/\.git$/i, '').replace(/\/+$/, '');
  const parts = clean.split('/').filter(Boolean);
  return parts.slice(-2).join('/') || clean;
}

function CheckProgress({
  job,
  elapsed,
  running,
  failed,
  polling,
  cancelPending,
  cancelled,
  projectKey,
  error,
  onCancel,
  onReset,
  onClose,
}) {
  return (
    <div className="check-progress" aria-busy={running}>
      <p className="check-repo">{job.repo_url}</p>

      <ol className="steps">
        {STEPS.map((step, index) => {
          const state = stepState(index, job, stepIndex(job), failed);
          const symbol = stepSymbol(state, index);
          return (
            <li className={`step ${state}`} key={step.id}>
              {symbol === null ? (
                <span className="step-spinner" aria-hidden="true" />
              ) : (
                <span className="step-dot">{symbol}</span>
              )}
              {step.label}
            </li>
          );
        })}
      </ol>

      <p className="check-message">
        {job.message}
        {running ? ` · ${elapsed} с` : ''}
      </p>

      {failed && (
        <>
          <p className="check-error">{job.message}</p>
          <button type="button" className="primary" onClick={onReset}>
            Попробовать снова
          </button>
        </>
      )}

      {job.status === 'done' && (
        <p className="check-message check-message-busy">
          <span className="step-spinner" aria-hidden="true" />
          Готовлю итоги…
        </p>
      )}

      {polling && (
        <button
          type="button"
          className="secondary check-cancel"
          onClick={onCancel}
          disabled={cancelPending}
        >
          {cancelPending ? 'Отменяю…' : 'Отменить проверку'}
        </button>
      )}

      {cancelled && (
        <>
          <p className="check-hint">{cancelHint(projectKey)}</p>
          <div className="result-actions">
            <button type="button" className="primary" onClick={onReset}>
              Попробовать снова
            </button>
            <button type="button" className="secondary" onClick={onClose}>
              Закрыть
            </button>
          </div>
        </>
      )}
      {error && <p className="check-error">{error}</p>}
    </div>
  );
}

function CheckResult({ summary, job, metrics, topFindings, error, onClose, onReset }) {
  return (
    <div className="check-result">
      <p className="check-eyebrow">Итоги проверки</p>
      <h3>{summary.sonar.project_key}</h3>
      {job?.result?.profile && (
        <p className="check-hint">Тип проекта: {job.result.profile}</p>
      )}
      {summary.sonar.sonar_error && (
        <p className="check-hint">
          SonarQube пропустил часть кода: {summary.sonar.sonar_error}. Находки ниже собрал Semgrep.
        </p>
      )}

      <div className="result-grid">
        <div className="result-card">
          <p>Проблем объяснено</p>
          <p>{summary.report.counts.total}</p>
        </div>
        <div className="result-card">
          <p>Критичных</p>
          <p>{summary.report.counts.critical}</p>
        </div>
        <div className="result-card">
          <p>Баги</p>
          <p>{metrics.bugs ?? '0'}</p>
        </div>
        <div className="result-card">
          <p>Код-смеллы</p>
          <p>{metrics.code_smells ?? '0'}</p>
        </div>
        <div className="result-card">
          <p>Покрытие</p>
          <p>{metrics.coverage ?? '0'}%</p>
        </div>
        <div className="result-card">
          <p>Находок Semgrep</p>
          <p>{summary.semgrep?.summary?.total ?? job?.result?.semgrep_issues ?? '—'}</p>
        </div>
        <div className="result-card">
          <p>Время проверки</p>
          <p>{formatDuration(job?.result?.duration_seconds)}</p>
        </div>
        <div className="result-card">
          <p>SLA ≤15 мин</p>
          <p>{slaLabel(job?.result?.sla_met)}</p>
        </div>
      </div>

      {topFindings.length > 0 ? (
        <ul className="result-findings">
          {topFindings.map((finding) => (
            <li className="result-finding" key={finding.id}>
              <div className="result-finding-top">
                <span className={`pill priority-${finding.level}`}>
                  {LEVELS[finding.level].label}
                </span>
                <span className={`pill ${typeClass(finding.type)}`}>
                  {finding.typeLabel}
                </span>
                <span className="location">
                  {finding.file}
                  {finding.line ? `:${finding.line}` : ''}
                </span>
              </div>
              {finding.what && <p>{finding.what}</p>}
              {finding.recommendation && (
                <p>
                  <b>Рекомендация.</b> {finding.recommendation}
                </p>
              )}
            </li>
          ))}
        </ul>
      ) : (
        <p className="check-hint">
          SonarQube и Semgrep не нашли проблем — технический долг не обнаружен.
        </p>
      )}

      {error && <p className="check-error">{error}</p>}

      <div className="result-actions">
        <button type="button" className="primary" onClick={onClose}>
          Открыть дашборд
        </button>
        <button type="button" className="secondary" onClick={onReset}>
          Проверить другой репозиторий
        </button>
      </div>
    </div>
  );
}

export default function CheckDialog({
  open,
  onClose,
  onReopen,
  onFinished,
  initialRepo = '',
  projectKey = null,
  session = 0,
  isAdmin = false,
}) {
  const [repoUrl, setRepoUrl] = useState('');
  const [branch, setBranch] = useState('');
  const [branchTouched, setBranchTouched] = useState(false);
  const [token, setToken] = useState('');
  // Сборка C# (dotnet build): флажок видят только администраторы.
  const [allowDotnetBuild, setAllowDotnetBuild] = useState(true);
  const [job, setJob] = useState(null);
  const [summary, setSummary] = useState(null);
  const [error, setError] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  // Окно свёрнуто в мини-панель сканирования, а проверка идёт на фоне.
  const [minimized, setMinimized] = useState(false);
  // Номер сессии открытия, при котором окно вернули из мини-панели:
  // в этом случае форму и задачу не сбрасываем.
  const restoringSessionRef = useRef(null);

  const running = job?.status === 'queued' || job?.status === 'running';
  const cancelPending = cancelling || job?.status === 'cancelling';
  const polling = running || job?.status === 'cancelling';
  const cancelled = job?.status === 'cancelled';
  const jobId = job?.job_id;

  // Открытие диалога начинается с чистой формы: для обычной проверки —
  // пустой, для повторной — с подставленной ссылкой на репозиторий из истории.
  // Возврат из мини-панели сохраняет текущую задачу и её прогресс.
  useEffect(() => {
    if (!open) return;

    if (restoringSessionRef.current === session) {
      restoringSessionRef.current = null;
      return;
    }
    restoringSessionRef.current = null;
    setMinimized(false);

    setRepoUrl(initialRepo || '');
    setBranch('');
    setBranchTouched(false);
    setToken('');
    setAllowDotnetBuild(true);
    setJob(null);
    setSummary(null);
    setError('');
    setCancelling(false);
    setElapsed(0);
  }, [open, initialRepo, session]);

  // Закрытие во время проверки сворачивает окно в мини-панель.
  function handleDismiss() {
    if (polling) {
      restoringSessionRef.current = session;
      setMinimized(true);
      onClose();
      return;
    }
    setMinimized(false);
    onClose();
  }

  function handleReopen() {
    restoringSessionRef.current = session;
    setMinimized(false);
    onReopen?.();
  }

  // Если проверка завершилась или упала, пока окно свёрнуто, показываем итог.
  useEffect(() => {
    if (!minimized || !job || polling) return;
    restoringSessionRef.current = session;
    setMinimized(false);
    onReopen?.();
  }, [minimized, job, polling, session, onReopen]);

  const dismissRef = useRef(handleDismiss);
  dismissRef.current = handleDismiss;

  useEffect(() => {
    if (!open) return undefined;

    const onKeyDown = (event) => {
      if (event.key === 'Escape') dismissRef.current();
    };
    const previousOverflow = document.body.style.overflow;

    document.body.style.overflow = 'hidden';
    window.addEventListener('keydown', onKeyDown);

    return () => {
      document.body.style.overflow = previousOverflow;
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [open]);

  useEffect(() => {
    if (!running) return undefined;
    const timer = setInterval(() => setElapsed((value) => value + 1), 1000);
    return () => clearInterval(timer);
  }, [running, jobId]);

  useEffect(() => {
    if (!jobId || !polling) return undefined;

    const timer = setInterval(() => {
      requestJson(`/api/check/${jobId}`)
        .then(setJob)
        .catch((err) => {
          if (err.status === 404) {
            setJob((current) => ({
              ...(current || {}),
              status: 'error',
              stage: 'error',
              message: 'Задача потеряна: API был перезапущен. Запустите проверку снова.',
              error: err.message,
            }));
            return;
          }
          setError(err.message);
        });
    }, 2000);

    return () => clearInterval(timer);
  }, [jobId, polling]);

  const resultProjectKey = job?.result?.project_key ?? null;

  useEffect(() => {
    if (job?.status !== 'done' || !resultProjectKey) return undefined;

    let active = true;
    loadLatestSummary(resultProjectKey)
      .then(({ report, sonar }) => {
        if (!active) return;
        setSummary({ report, sonar });
        onFinished?.();
      })
      .catch((err) => {
        if (active) setError(`Не удалось прочитать результаты: ${err.message}`);
      });

    return () => {
      active = false;
    };
  }, [job?.status, resultProjectKey, onFinished]);

  // Пока ветку не меняли вручную, в поле показывается ветка из ссылки.
  const branchValue = branchTouched ? branch : branchFromUrl(repoUrl);

  async function handleSubmit(event) {
    event.preventDefault();
    const url = repoUrl.trim();
    if (!url) {
      setError('Укажите ссылку на репозиторий');
      return;
    }

    setSubmitting(true);
    setError('');
    setSummary(null);
    setJob(null);
    setElapsed(0);

    try {
      const created = await requestJson('/api/check', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          repo_url: url,
          branch: branchValue.trim() || null,
          git_token: token.trim() || null,
          project_key: projectKey,
          ...(isAdmin ? { allow_dotnet_build: allowDotnetBuild } : {}),
        }),
      });
      setJob(created);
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

  function reset() {
    setJob(null);
    setSummary(null);
    setError('');
    setCancelling(false);
    setElapsed(0);
  }

  async function handleCancel() {
    if (!jobId || cancelPending) return;
    setCancelling(true);
    setError('');
    try {
      const updated = await requestJson(`/api/check/${jobId}/cancel`, {
        method: 'POST',
      });
      setJob(updated);
    } catch (err) {
      setError(err.message);
    } finally {
      setCancelling(false);
    }
  }

  const failed = job?.status === 'error';

  const metrics = summary
    ? Object.fromEntries((summary.sonar.metrics || []).map((metric) => [metric.key, metric.value]))
    : {};
  const topFindings = summary ? summary.report.findings.slice(0, 3) : [];

  return (
    <>
      {minimized && !open && polling && (
        <button
          type="button"
          className="mini-scan"
          onClick={handleReopen}
          aria-label="Открыть окно проверки"
        >
          <span className="mini-scan-visual" aria-hidden="true">
            <span className="mini-scan-ring" />
          </span>
          <span className="mini-scan-text">
            <span className="mini-scan-title">Идёт проверка</span>
            <span className="mini-scan-repo">{repoLabel(job.repo_url) || 'репозиторий'}</span>
            <span className="mini-scan-message">{job.message}</span>
          </span>
          <span className="mini-scan-time">{elapsed} с</span>
        </button>
      )}
    <div
      className={`overlay ${open ? 'open' : ''}`}
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) handleDismiss();
      }}
    >
      <section className="check-dialog" role="dialog" aria-modal="true" aria-labelledby="check-title">
        <header className="check-head">
          <div>
            <p className="check-eyebrow">
              {projectKey ? 'Повторная проверка' : 'Новая проверка'}
            </p>
            <h2 id="check-title">Репозиторий под контролем</h2>
          </div>
          <button className="icon-button" type="button" onClick={handleDismiss} aria-label="Закрыть">
            ×
          </button>
        </header>

        {!job && !summary && (
          <form className="check-form" onSubmit={handleSubmit} autoComplete="off">
            <label>
              Ссылка на репозиторий GitHub или GitLab
              <input
                type="text"
                inputMode="url"
                name="repo-url"
                autoComplete="off"
                placeholder="https://github.com/owner/repo или https://gitlab.com/group/repo"
                value={repoUrl}
                onChange={(event) => setRepoUrl(event.target.value)}
                autoFocus
                required
              />
            </label>

            <div className="check-row">
              <label>
                Ветка (необязательно)
                <input
                  type="text"
                  name="repo-branch"
                  autoComplete="off"
                  data-lpignore="true"
                  data-1p-ignore="true"
                  placeholder="main"
                  value={branchValue}
                  onChange={(event) => {
                    setBranch(event.target.value);
                    setBranchTouched(true);
                  }}
                />
                {!branchTouched && branchValue && (
                  <span className="check-branch-note">Взято из ссылки — можно изменить</span>
                )}
              </label>
              <label>
                Токен GitHub/GitLab (необязательно)
                <input
                  type="password"
                  name="repo-access-token"
                  autoComplete="new-password"
                  data-lpignore="true"
                  data-1p-ignore="true"
                  placeholder="для приватных репозиториев"
                  value={token}
                  onChange={(event) => setToken(event.target.value)}
                />
              </label>
            </div>

            {isAdmin && (
              <label className="check-option">
                <input
                  type="checkbox"
                  name="allow-dotnet-build"
                  checked={allowDotnetBuild}
                  onChange={(event) => setAllowDotnetBuild(event.target.checked)}
                />
                <span className="check-option-text">
                  Сборка C# (dotnet build)
                  <span className="check-branch-note">
                    Для .NET-проектов. Без сборки C# и VB.NET проверяет только Semgrep.
                  </span>
                </span>
              </label>
            )}

            <button type="submit" className="primary" disabled={submitting}>
              {submitting ? 'Запускаю…' : 'Скачать и проверить'}
            </button>

            <p className="check-hint">{checkHint(projectKey)}</p>

            {error && <p className="check-error">{error}</p>}
          </form>
        )}

        {job && !summary && (
          <CheckProgress
            job={job}
            elapsed={elapsed}
            running={running}
            failed={failed}
            polling={polling}
            cancelPending={cancelPending}
            cancelled={cancelled}
            projectKey={projectKey}
            error={error}
            onCancel={handleCancel}
            onReset={reset}
            onClose={onClose}
          />
        )}

        {summary && (
          <CheckResult
            summary={summary}
            job={job}
            metrics={metrics}
            topFindings={topFindings}
            error={error}
            onClose={onClose}
            onReset={reset}
          />
        )}
      </section>
    </div>
    </>
  );
}
