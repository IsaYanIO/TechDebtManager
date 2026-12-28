import { useEffect, useState } from 'react';

function formatDateTimeFull(timestamp) {
  if (!timestamp) return '—';
  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) return '—';
  return new Intl.DateTimeFormat('ru-RU', {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  }).format(date);
}

function formatDuration(rawSeconds) {
  const total = Math.round(Number(rawSeconds));
  if (!Number.isFinite(total) || total <= 0) return '0 с';
  if (total < 60) return `${total} с`;
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return seconds ? `${minutes} мин ${seconds} с` : `${minutes} мин`;
}

function describeScanAction(details) {
  const parts = [];
  if (details.branch) parts.push(`ветка ${details.branch}`);
  if (details.run) parts.push(`проверка ${details.run}`);
  if (details.issues !== null && details.issues !== undefined) {
    parts.push(`проблем: ${details.issues}`);
  }
  if (details.duration_seconds !== null && details.duration_seconds !== undefined) {
    parts.push(`длительность: ${formatDuration(details.duration_seconds)}`);
  }
  if (details.sla_met === true) parts.push('SLA ≤15 мин: да');
  if (details.sla_met === false) parts.push('SLA ≤15 мин: нет');
  return parts.join(' · ');
}

function describeAction(entry) {
  const details = entry.details || {};
  if (entry.action === 'repo.scan') return describeScanAction(details);
  if (entry.action === 'repo.access_grant' || entry.action === 'repo.access_revoke') {
    return details.username ? `Пользователь: ${details.username}` : '';
  }
  return '';
}
export default function ActionHistoryDialog({ open, projectLabel, projectKey, onClose }) {
  const [actions, setActions] = useState([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!open || !projectKey) return undefined;
    let active = true;
    setLoading(true);
    setError('');
    setActions([]);

    fetch(`/api/projects/${encodeURIComponent(projectKey)}/actions`, { cache: 'no-store' })
      .then(async (response) => {
        const data = await response.json().catch(() => null);
        if (!response.ok) throw new Error(data?.detail || `HTTP ${response.status}`);
        return data;
      })
      .then((data) => {
        if (active) setActions(data?.actions || []);
      })
      .catch((err) => {
        if (active) setError(err.message || 'Не удалось загрузить историю');
      })
      .finally(() => {
        if (active) setLoading(false);
      });

    return () => {
      active = false;
    };
  }, [open, projectKey]);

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
        className="check-dialog action-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="action-history-title"
      >
        <header className="check-head">
          <div>
            <p className="check-eyebrow">История действий</p>
            <h2 id="action-history-title">{projectLabel || 'Репозиторий'}</h2>
          </div>
          <button
            type="button"
            className="icon-button"
            onClick={onClose}
            aria-label="Закрыть историю действий"
          >
            ×
          </button>
        </header>

        {loading && (
          <div className="empty empty-loading">
            <span className="loader-ring" aria-hidden="true" />
            Загружаю историю…
          </div>
        )}

        {!loading && error && <p className="check-error">{error}</p>}

        {!loading && !error && actions.length === 0 && (
          <p className="check-hint">Действий с этим репозиторием пока нет.</p>
        )}

        {!loading && !error && actions.length > 0 && (
          <ol className="action-list">
            {actions.map((entry) => {
              const description = describeAction(entry);
              return (
                <li className="action-item" key={entry.id}>
                  <div className="action-item-top">
                    <span className="action-item-title">{entry.action_title}</span>
                    <span className="action-item-actor">{entry.actor}</span>
                    <time className="action-item-time" dateTime={entry.created_at}>
                      {formatDateTimeFull(entry.created_at)}
                    </time>
                  </div>
                  {description && <p className="action-item-details">{description}</p>}
                </li>
              );
            })}
          </ol>
        )}
      </section>
    </div>
  );
}
