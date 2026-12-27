import { useEffect, useState } from 'react';
import UserMenu from './UserMenu';
import Footer from './Footer';

const FEATURES = [
  {
    icon: '🛡️',
    title: 'Два анализатора — одна картина',
    text: 'SonarQube отвечает за качество кода, Semgrep ищет уязвимости. Результаты приходят в одном отчёте: не нужно сводить таблицы из двух систем вручную.',
  },
  {
    icon: '💬',
    title: 'Объяснения без перевода с технического',
    text: 'GigaChat объясняет каждую находку простыми словами: что не так, чем это грозит продукту и что исправить. Отчёт понимает и разработчик, и руководитель.',
  },
  {
    icon: '🎯',
    title: 'Приоритеты по риску и бизнесу',
    text: 'ML-модель оценивает технический риск каждой проблемы, а GigaChat учитывает важность для продукта. Сверху — то, что действительно стоит делать первым.',
  },
  {
    icon: '🗺️',
    title: 'Roadmap вместо бесконечного списка',
    text: 'Платформа собирает план модернизации: фазы, сроки, трудозатраты и ожидаемый эффект. Сразу видно, с чего начать и что это даст команде.',
  },
  {
    icon: '📈',
    title: 'Прогресс в цифрах «до и после»',
    text: 'Каждая проверка сохраняется в истории. Сравнение с прошлой проверкой показывает, что улучшилось по 11 метрикам, включая Change lead time.',
  },
  {
    icon: '🏢',
    title: 'Готовая работа для всей компании',
    text: 'Компании, тарифы, пользователи и доступы к репозиториям — в одном месте. Администратор управляет командой, а сотрудники видят только свои проекты.',
  },
];

const STEPS = [
  {
    title: 'Подключите репозиторий',
    text: 'Укажите ссылку на GitHub или GitLab и ветку. Отдельная установка на ваш сервер не нужна. Повторная проверка того же репозитория место по тарифу не занимает.',
  },
  {
    title: 'Запустите проверку',
    text: 'SonarQube и Semgrep одновременно анализируют код проекта и собирают находки в одном отчёте. Целевое время проверки — до 15 минут.',
  },
  {
    title: 'Получите объяснения',
    text: 'GigaChat переводит находки на понятный язык, расставляет приоритеты и подсказывает, как исправить каждую проблему.',
  },
  {
    title: 'Работайте по плану',
    text: 'В дашборде — ранжированные проблемы, roadmap модернизации по фазам и сравнение с прошлой проверкой, чтобы видеть прогресс.',
  },
];

const BEFORE_ITEMS = [
  'Сотни предупреждений в двух разных системах',
  'Отчёт понятен только сильному разработчику',
  'Непонятно, что исправлять первым',
  'Прогресс нельзя показать руководству',
  'Нет плана: только длинный список задач',
];

const AFTER_ITEMS = [
  'Единый отчёт SonarQube и Semgrep',
  'Каждая проблема объяснена простыми словами',
  'Приоритеты по техническому риску и важности для продукта',
  'Сравнение «до и после» по 11 метрикам',
  'Roadmap по фазам, срокам и трудозатратам',
];

const AUDIENCE = [
  {
    icon: '👔',
    title: 'Руководителям и владельцам продукта',
    text: 'Понятная картина технического риска: сколько долга, что он тормозит и какой эффект даст модернизация. Без погружения в код.',
  },
  {
    icon: '🧭',
    title: 'Тимлидам и архитекторам',
    text: 'Готовый план работ с приоритетами. Можно распределять задачи по команде и спорить не о списках, а о сроках и результате.',
  },
  {
    icon: '👩‍💻',
    title: 'Командам разработки',
    text: 'Находки не дублируются между инструментами, а каждая сопровождается объяснением и направлением рефакторинга.',
  },
  {
    icon: '🔐',
    title: 'Компаниям с требованиями к доступу',
    text: 'Отчёты хранятся в защищённой базе и выдаются только своей компании и тем, кому выдан доступ к репозиторию.',
  },
];

const FAQ = [
  {
    question: 'Нужно ли что-то устанавливать?',
    answer: 'Нет. Достаточно войти в дашборд и указать ссылку на репозиторий. Анализ, объяснения и отчёт формируются на стороне платформы.',
  },
  {
    question: 'Какие репозитории поддерживаются?',
    answer: 'GitHub и GitLab, включая публичные и приватные репозитории (для приватных нужен токен доступа). Можно выбрать ветку.',
  },
  {
    question: 'Сколько занимает проверка?',
    answer: 'Целевое время одной проверки — до 15 минут. Результат сохраняется в истории проекта вместе с отчётом и roadmap.',
  },
  {
    question: 'Можно ли проверить репозиторий повторно?',
    answer: 'Да. Повторная проверка того же репозитория место по тарифу не занимает. После неё появится сравнение с прошлой проверкой: что улучшилось, а что добавилось.',
  },
  {
    question: 'Кто видит мои отчёты?',
    answer: 'Только ваша компания и те, кому администратор выдал доступ к этому репозиторию. Обычный пользователь не видит чужие проекты.',
  },
  {
    question: 'Что входит в бесплатный тариф?',
    answer: 'Тариф Free бесплатный и позволяет проверить 1 репозиторий. Платные тарифы снимают лимит для больших команд — подробности ниже.',
  },
];

const PLAN_FEATURES = [
  'SonarQube и Semgrep в одном отчёте',
  'Объяснения и приоритеты от GigaChat',
  'Roadmap модернизации',
  'История проверок и сравнение метрик',
];

// Только факты о продукте: без данных пользователей и их репозиториев.
const PRODUCT_METRICS = [
  { label: 'Анализатора', value: '2', hint: 'SonarQube + Semgrep' },
  { label: 'Цель проверки', value: '15 мин', hint: 'по SLA' },
  { label: 'Проверок в истории', value: '50', hint: 'на каждый проект' },
  { label: 'Метрик сравнения', value: '11', hint: 'плюс Change lead time' },
  { label: 'Шага до плана', value: '4', hint: 'от ссылки до roadmap' },
];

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
  const [plans, setPlans] = useState([]);

  useEffect(() => {
    let active = true;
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

        <span className="landing-badge">Управление техническим долгом для команд и бизнеса</span>
        <h1>Превратите технический долг в понятный план роста</h1>
        <p className="hero-lead">
          TechDebtManager объединяет SonarQube и Semgrep, а GigaChat объясняет находки
          простыми словами: что не так, почему это важно и что исправить первым. Вместо
          сотен предупреждений команда получает приоритеты, roadmap модернизации и
          измеримый прогресс «до и после».
        </p>

        <div className="landing-actions">
          <button
            type="button"
            className="check-button"
            onClick={user ? onOpenDashboard : onLogin}
          >
            {user ? 'Открыть дашборд' : 'Начать бесплатно'}
          </button>
          <a className="landing-ghost" href="#features">
            Возможности
          </a>
          <a className="landing-ghost" href="#how">
            Как это работает
          </a>
          {plans.length > 0 && (
            <a className="landing-ghost" href="#pricing">
              Тарифы
            </a>
          )}
        </div>

        <p className="landing-trust">
          Бесплатный тариф для старта · Отчёт на русском языке · Доступы по компании
        </p>

        <div className="kpis landing-kpis">
          {PRODUCT_METRICS.map((item) => (
            <div className="kpi" key={item.label}>
              <p className="kpi-label">{item.label}</p>
              <p className="kpi-value">{item.value}</p>
              <p className="kpi-hint">{item.hint}</p>
            </div>
          ))}
        </div>
      </header>

      <section className="section" id="problem">
        <div className="section-head">
          <div>
            <h2>Технический долг незаметно съедает скорость команды</h2>
            <p className="section-sub">
              Пока задачи копятся в бэклоге, новые функции выходят всё медленнее.
              Знакомо?
            </p>
          </div>
        </div>
        <div className="landing-compare">
          <article className="compare-card">
            <h3>Обычный анализ кода</h3>
            <ul>
              {BEFORE_ITEMS.map((item) => (
                <li key={item}>
                  <span className="compare-mark before" aria-hidden="true">
                    −
                  </span>
                  {item}
                </li>
              ))}
            </ul>
          </article>
          <article className="compare-card compare-card-good">
            <h3>С TechDebtManager</h3>
            <ul>
              {AFTER_ITEMS.map((item) => (
                <li key={item}>
                  <span className="compare-mark after" aria-hidden="true">
                    ✓
                  </span>
                  {item}
                </li>
              ))}
            </ul>
          </article>
        </div>
      </section>

      <section className="section" id="features">
        <div className="section-head">
          <div>
            <h2>Всё для управления долгом — в одном окне</h2>
            <p className="section-sub">
              Анализ, объяснения, приоритеты и план работ без ручной сборки отчётов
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

      <section className="section" id="audience">
        <div className="section-head">
          <div>
            <h2>Кому подходит TechDebtManager</h2>
            <p className="section-sub">
              Одна платформа для руководителей, тимлидов и команды разработки
            </p>
          </div>
        </div>
        <div className="landing-audience">
          {AUDIENCE.map((item) => (
            <article className="landing-audience-card" key={item.title}>
              <span className="landing-feature-icon" aria-hidden="true">
                {item.icon}
              </span>
              <h3>{item.title}</h3>
              <p>{item.text}</p>
            </article>
          ))}
        </div>
      </section>

      <section className="section" id="how">
        <div className="section-head">
          <div>
            <h2>От ссылки на репозиторий до плана — четыре шага</h2>
            <p className="section-sub">
              Первый результат можно получить уже через 15 минут
            </p>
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
              <h2>Прозрачные тарифы для команд любого размера</h2>
              <p className="section-sub">
                Начните бесплатно, а когда команда вырастет — подключите больше
                репозиториев. Тариф действует для всей компании.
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

      <section className="section" id="faq">
        <div className="section-head">
          <div>
            <h2>Частые вопросы</h2>
            <p className="section-sub">Коротко о том, как начать и что вы получите</p>
          </div>
        </div>
        <div className="landing-faq">
          {FAQ.map((item) => (
            <details className="faq-item" key={item.question}>
              <summary>{item.question}</summary>
              <p>{item.answer}</p>
            </details>
          ))}
        </div>
      </section>

      <section className="landing-cta">
        <div>
          <h2>Узнайте, сколько стоит технический долг вашего проекта</h2>
          <p>
            Войдите, укажите репозиторий — через 15 минут получите понятный отчёт,
            приоритеты и план модернизации.
          </p>
        </div>
        <button
          type="button"
          className="check-button"
          onClick={user ? onOpenDashboard : onLogin}
        >
          {user ? 'Открыть дашборд' : 'Начать бесплатно'}
        </button>
      </section>

      <Footer />
    </div>
  );
}
