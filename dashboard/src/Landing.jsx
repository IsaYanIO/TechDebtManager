import { useEffect, useState } from 'react';
import UserMenu from './UserMenu';
import Footer from './Footer';

const FEATURES = [
  {
    icon: '💬',
    title: 'Понятно каждому',
    text: 'GigaChat переводит проблемы анализаторов на обычный язык: что не так, почему это важно и что исправить первым. Отчёт читает вся команда, а не только разработчики.',
  },
  {
    icon: '🎯',
    title: 'Только важное сверху',
    text: 'ML-модель и GigaChat расставляют находки по техническому риску и бизнес-критичности. В первую очередь в работу идут проблемы, которые сильнее всего влияют на продукт.',
  },
  {
    icon: '🛡️',
    title: 'Два анализатора сразу',
    text: 'SonarQube отвечает за качество кода, Semgrep — за безопасность. Результаты приходят в одном отчёте, а не в двух разных системах.',
  },
  {
    icon: '🗺️',
    title: 'План, а не список',
    text: 'GigaChat собирает roadmap модернизации: фазы, сроки, трудозатраты и ожидаемый эффект. Понятно, с чего начать и что это даст.',
  },
  {
    icon: '📈',
    title: 'Прогресс виден',
    text: 'Каждая проверка сохраняется в истории. Сравнение с предыдущей проверкой показывает, что улучшилось, включая Change lead time.',
  },
  {
    icon: '🏢',
    title: 'Для команд и компаний',
    text: 'Компании, тарифы и доступы к репозиториям — в одном месте. Администратор управляет пользователями, тарифами и выданными доступами.',
  },
];

const STEPS = [
  {
    title: 'Подключите репозиторий',
    text: 'Укажите ссылку на репозиторий и ветку. Повторная проверка того же репозитория место по тарифу не занимает.',
  },
  {
    title: 'Запустите проверку',
    text: 'SonarQube и Semgrep анализируют код проекта и собирают все находки.',
  },
  {
    title: 'GigaChat объясняет',
    text: 'Нейросеть объясняет находки простыми словами и расставляет приоритеты по важности.',
  },
  {
    title: 'Получите план',
    text: 'В дашборде — ранжированные проблемы, roadmap модернизации и сравнение с прошлой проверкой.',
  },
];

const PLAN_FEATURES = [
  'SonarQube и Semgrep в одном отчёте',
  'Объяснения и приоритеты от GigaChat',
  'Roadmap модернизации',
  'История проверок и сравнение метрик',
];

function formatStat(value) {
  if (value === null || value === undefined) return '—';
  const number = Number(value);
  if (!Number.isFinite(number)) return '—';
  return new Intl.NumberFormat('ru-RU').format(number);
}

function formatPrice(value) {
  const number = Number(value);
  if (!Number.isFinite(number) || number <= 0) return 'Бесплатно';
  return `${new Intl.NumberFormat('ru-RU').format(number)} ₽`;
}

function plural(count, one, few, many) {
  const mod10 = count % 10;
  const mod100 = count % 100;
  if (mod10 === 1 && mod100 !== 11) return one;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return few;
  return many;
}

export default function Landing({
  user,
  onLogin,
  onOpenDashboard,
  onLogout,
  onAccount,
  onAdmin,
}) {
  const [stats, setStats] = useState(null);
  const [plans, setPlans] = useState([]);

  useEffect(() => {
    let active = true;
    fetch('/api/public/stats', { cache: 'no-store' })
      .then((response) => (response.ok ? response.json() : null))
      .then((data) => {
        if (active && data) setStats(data);
      })
      .catch(() => {});
    fetch('/api/public/plans', { cache: 'no-store' })
      .then((response) => (response.ok ? response.json() : null))
      .then((data) => {
        if (active && data && Array.isArray(data.plans)) setPlans(data.plans);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, []);

  const metrics = [
    { label: 'Пользователей', value: stats?.users, hint: 'уже в системе' },
    { label: 'Компаний', value: stats?.companies, hint: 'на платформе' },
    { label: 'Репозиториев', value: stats?.projects, hint: 'в истории проверок' },
    { label: 'Проверок', value: stats?.checks, hint: 'выполнено' },
    { label: 'Найдено проблем', value: stats?.issues, hint: 'SonarQube + Semgrep' },
  ];

  const popularIndex = plans.length > 1 ? Math.floor(plans.length / 2) : -1;

  return (
    <div className="page landing">
      <header className="hero landing-hero">
        <div className="hero-top">
          <div className="brand">
            <span className="brand-mark">TD</span>
            <div>
              <p className="brand-name">TechDebtManager</p>
              <p className="brand-sub">SonarQube + Semgrep → GigaChat → React</p>
            </div>
          </div>

          {user ? (
            <UserMenu
              user={user}
              items={[
                { label: 'Открыть дашборд', onClick: onOpenDashboard },
                onAccount ? { label: 'Аккаунт', onClick: onAccount } : null,
                onAdmin ? { label: 'Пользователи', onClick: onAdmin } : null,
                { label: 'Выйти', onClick: onLogout, className: 'user-menu-logout' },
              ]}
            />
          ) : (
            <button type="button" className="check-button landing-login" onClick={onLogin}>
              Войти
            </button>
          )}
        </div>

        <h1>Технический долг — человеческим языком</h1>
        <p className="hero-lead">
          TechDebtManager объединяет SonarQube и Semgrep, а GigaChat объясняет находки
          простыми словами: что не так, почему это важно и что исправить первым. Вместо
          длинного списка предупреждений команда получает понятный план модернизации.
        </p>

        <div className="landing-actions">
          <button
            type="button"
            className="check-button"
            onClick={user ? onOpenDashboard : onLogin}
          >
            {user ? 'Открыть дашборд' : 'Войти'}
          </button>
          <a className="landing-ghost" href="#features">
            Возможности
          </a>
          {plans.length > 0 && (
            <a className="landing-ghost" href="#pricing">
              Тарифы
            </a>
          )}
        </div>

        <div className="kpis landing-kpis">
          {metrics.map((item) => (
            <div className="kpi" key={item.label}>
              <p className="kpi-label">{item.label}</p>
              <p className="kpi-value">{formatStat(item.value)}</p>
              <p className="kpi-hint">{item.hint}</p>
            </div>
          ))}
        </div>
      </header>

      <section className="section" id="features">
        <div className="section-head">
          <div>
            <h2>Почему выбирают TechDebtManager</h2>
            <p className="section-sub">
              Технический долг становится понятным, измеримым и управляемым
            </p>
          </div>
        </div>
        <div className="landing-features">
          {FEATURES.map((item) => (
            <article className="landing-feature" key={item.title}>
              <span className="landing-feature-icon" aria-hidden="true">
                {item.icon}
              </span>
              <h3>{item.title}</h3>
              <p>{item.text}</p>
            </article>
          ))}
        </div>
      </section>

      <section className="section">
        <div className="section-head">
          <div>
            <h2>Как это работает</h2>
            <p className="section-sub">От репозитория до готового плана — четыре шага</p>
          </div>
        </div>
        <div className="landing-steps">
          {STEPS.map((step, index) => (
            <article className="landing-step" key={step.title}>
              <span className="landing-step-num" aria-hidden="true">
                {index + 1}
              </span>
              <h3>{step.title}</h3>
              <p>{step.text}</p>
            </article>
          ))}
        </div>
      </section>

      {plans.length > 0 && (
        <section className="section" id="pricing">
          <div className="section-head">
            <div>
              <h2>Тарифы</h2>
              <p className="section-sub">
                Простые и прозрачные цены. Тариф действует для всей компании.
              </p>
            </div>
          </div>
          <div className="landing-pricing">
            {plans.map((plan, index) => {
              const featured = index === popularIndex;
              const free = Number(plan.price_rub) <= 0;
              return (
                <article
                  className={`pricing-card${featured ? ' featured' : ''}`}
                  key={plan.code}
                >
                  {featured && <span className="pricing-badge">Популярный</span>}
                  <div>
                    <p className="pricing-title">{plan.title}</p>
                    <p className="pricing-segment">{plan.target_segment || '—'}</p>
                  </div>
                  <div className="pricing-price">
                    <span className="pricing-amount">{formatPrice(plan.price_rub)}</span>
                    {!free && <span className="pricing-period">/ мес.</span>}
                  </div>
                  <ul className="pricing-features">
                    <li>
                      <span className="pricing-check" aria-hidden="true">
                        ✓
                      </span>
                      До {plan.max_repos}{' '}
                      {plural(
                        plan.max_repos,
                        'репозитория',
                        'репозиториев',
                        'репозиториев',
                      )}
                    </li>
                    {PLAN_FEATURES.map((feature) => (
                      <li key={feature}>
                        <span className="pricing-check" aria-hidden="true">
                          ✓
                        </span>
                        {feature}
                      </li>
                    ))}
                  </ul>
                  <button
                    type="button"
                    className="pricing-button"
                    onClick={user ? onOpenDashboard : onLogin}
                  >
                    {free ? 'Начать бесплатно' : 'Выбрать тариф'}
                  </button>
                </article>
              );
            })}
          </div>
          <p className="landing-note">
            Сменить тариф компании может администратор. Повторная проверка того же
            репозитория место по тарифу не занимает.
          </p>
        </section>
      )}

      <section className="landing-cta">
        <div>
          <h2>Готовы увидеть свой технический долг?</h2>
          <p>Войдите и проверьте репозиторий — GigaChat объяснит результат.</p>
        </div>
        <button
          type="button"
          className="check-button"
          onClick={user ? onOpenDashboard : onLogin}
        >
          {user ? 'Открыть дашборд' : 'Войти'}
        </button>
      </section>

      <Footer />
    </div>
  );
}
