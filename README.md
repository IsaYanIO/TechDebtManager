# TechDebtManager

Пайплайн технического долга в одном проекте: код из GitHub/GitLab → анализ SonarQube и
Semgrep (открытая замена PT Application Inspector) → объяснение и ранжирование проблем
через GigaChat → React-дашборд с запуском проверки прямо из интерфейса.

```
GitHub / GitLab
      │  кнопка «Проверить репозиторий» или python main.py clone
      ▼
workspace/<repo>
      │  sonar-scanner → SonarQube
      ├─► data/sonar_full_data.json
      │  semgrep (установлен в образе) → Semgrep
      ├─► data/semgrep_full_data.json
      │  объединение проблем SonarQube + Semgrep
      ▼
data/gigachat_explanations.txt
      │  nginx /data
      ▼
dashboard (React + Vite)
```

## Структура

```
TechDev/
├── docker-compose.yml            # db, sonarqube, pipeline, api, dashboard, два туннеля CloudPub
├── docker/pipeline.Dockerfile    # Python + git + JDK + sonar-scanner + Semgrep и его правила
├── main.py                       # все этапы пайплайна в одном файле
├── api.py                        # FastAPI для запуска проверки из дашборда
├── auth.py                       # вход в дашборд: пользователи, роли и сессии в PostgreSQL, пул соединений
├── priority_ml.py                # ML-модель приоритизации (логистическая регрессия)
├── dashboard/
│   ├── Dockerfile                # сборка React и раздача через nginx
│   ├── nginx.conf
│   └── src/                      # React-приложение, окно проверки и админ-панель
├── requirements.txt              # зависимости Python, в том числе psycopg-pool
├── tests/                        # автотесты API (unittest)
├── TOKENS.md                     # где получить SONAR_TOKEN, GigaChat, CloudPub, GIT_TOKEN
├── docs/                         # материалы для вывода продукта на рынок
│   ├── GTM.md                    # GTM-материалы: аудитория, тарифы, каналы, лендинг
│   ├── UNIT_ECONOMICS.md         # юнит-экономика: расходы, LTV, CAC, сценарии
│   ├── ACCEPTANCE_ACT.md         # акт апробации для подписания партнёром
│   └── ML_MODEL.md               # ML-модель приоритизации: признаки, метрики, ограничения
├── db/migrations/                # SQL-миграции PostgreSQL: таблицы, роли, тарифы, индексы
├── scripts/                      # ML-метки, локальная пересборка, создание БД PostgreSQL
├── .env.example
├── data/                         # результаты, монтируется в контейнеры
│   └── projects/                 # старые папки отчётов; файлы отчётов — в PostgreSQL
│                                 # проекты, проверки и файлы — в таблицах projects, runs, project_files
└── workspace/                    # скачанный код репозиториев
```

## Документы проекта

- [docs/GTM.md](docs/GTM.md) — GTM-материалы: аудитория, ценностное предложение, тарифы, каналы продвижения, план вывода на рынок, текст лендинга и презентации.
- [docs/UNIT_ECONOMICS.md](docs/UNIT_ECONOMICS.md) — юнит-экономика: расходы на клиента по тарифам, LTV, CAC, срок окупаемости и сценарии по числу клиентов.
- [docs/ACCEPTANCE_ACT.md](docs/ACCEPTANCE_ACT.md) — акт апробации: результаты пилота по критериям и поля для подписи команды-партнёра.
- [docs/ML_MODEL.md](docs/ML_MODEL.md) — ML-модель приоритизации: признаки, обучение, метрики и ограничения.

## Запуск в Docker

Нужен Docker с Compose v2 и около 4 ГБ свободной памяти. Порты по умолчанию:
8081 — дашборд, 9000 — SonarQube, 8000 — API (только localhost).

### 1. Файл настроек

```bash
cp .env.example .env      # Windows: copy .env.example .env
```

Заполните в `.env`:

- `AUTH_USERNAME` / `AUTH_PASSWORD` — логин и пароль для входа в дашборд
  (если пароль пуст, он генерируется и печатается в лог API);
- `GIGACHAT_CREDENTIALS` — Authorization key из GigaChat Studio (Base64 от
  `client_id:client_secret`); модель задаётся в `GIGACHAT_MODEL`;
- `GIT_TOKEN` — только для приватных репозиториев; токен также можно ввести
  в окне проверки. Токен уходит только на хосты из `GIT_ALLOWED_HOSTS`
  (по умолчанию `github.com,gitlab.com`) и только по `https`;
- `AUTH_DB_HOST`, `AUTH_DB_PORT`, `AUTH_DB_NAME`, `AUTH_DB_USER`,
  `AUTH_DB_PASSWORD` — подключение к PostgreSQL (локальный сервер на этом ПК;
  из контейнера он доступен как `host.docker.internal`). Роль `techdebt` и базу
  `techdebt` в локальном PostgreSQL 18 создаёт `scripts/create-techdebt-db.ps1`
  (PowerShell от администратора; пароль берётся из `AUTH_DB_PASSWORD`);
- `LOGIN_MAX_FAILURES`, `LOGIN_MAX_FAILURES_PER_IP`, `LOGIN_WINDOW_SECONDS` —
  лимит неудачных попыток входа; `AUTH_COOKIE_SECURE` — принудительный флаг
  Secure у cookie сессии; `API_DOCS=1` — включить `/docs` и `/openapi.json`
  у API (по умолчанию выключены); `ALLOW_PRIVATE_REPOS=1` — разрешить проверку
  репозиториев на внутренних адресах.

`SONAR_TOKEN` добавьте после первого запуска SonarQube — шаг 3.

Подробная инструкция по всем ключам — где зарегистрироваться, где нажать и как
проверить каждый токен — в [TOKENS.md](TOKENS.md).

### 2. Запуск сервисов

```bash
docker compose up -d --build db sonarqube api dashboard
```

Первая сборка занимает несколько минут, SonarQube стартует 2–3 минуты.

> **Если сборка зависает на шаге `FROM node:22-alpine`.** Флаг `--build` для
> дашборда каждый раз скачивает этот базовый образ с Docker Hub (десятки
> мегабайт). На медленном канале загрузка может идти десятки минут. После
> первой успешной сборки пересобирайте образы локально:
>
> ```bash
> bash scripts/rebuild-local.sh          # фронтенд + api поверх готовых образов
> docker compose --profile cloudpub up -d
> ```
>
> Скрипт собирает фронтенд локальным Node и копирует новые файлы поверх
> образов `techdebtmanager-pipeline` и `techdebtmanager-dashboard`, не обращаясь
> к Docker Hub. Полная сборка (`--build`) нужна только после правок
> `requirements.txt`, Dockerfile или версий базовых образов.

| Сервис | Адрес | Назначение |
| --- | --- | --- |
| dashboard | http://localhost:8081 | интерфейс и окно проверки репозитория |
| SonarQube | http://localhost:9000 | анализ кода, при первом входе admin / admin |
| api | http://127.0.0.1:8000 | запуск проверок, доступен только с этой машины |

Снаружи (после запуска с профилем `cloudpub`, см. раздел ниже) доступны два адреса:
дашборд и веб-интерфейс SonarQube. Пароля CloudPub на них нет — в SonarQube вход
свой (`admin` и ваш пароль). Локальный http://localhost:9000 работает всегда,
даже без CloudPub.

Состояние: `docker compose ps`. Если порт 9000 занят старым контейнером SonarQube,
остановите его: `docker stop <имя-контейнера>`.

### 3. Токен SonarQube

1. Откройте http://localhost:9000 и войдите: `admin` / `admin` (пароль попросят сменить).
2. My Account → Security → **Generate Tokens**: имя `techdebt`, тип **User Token**,
   нажмите Generate и скопируйте токен.
3. Добавьте его в `.env`:

   ```
   SONAR_TOKEN=ваш_токен
   ```

4. Пересоздайте API, чтобы он прочитал новое значение:

   ```bash
   docker compose up -d --force-recreate api
   ```

Без валидного токена сканирование завершится ошибкой 401.

### 4. Вход в дашборд

Дашборд закрыт авторизацией, пользователи, роли и сессии лежат в PostgreSQL (база `techdebt`).
Таблицы: `users`, `roles`, `plans`, `companies`, `company_repos`, `company_access`, `company_plan_history`, `sessions`,
`audit_log`, `projects`, `runs`, `project_files`, `schedule_settings`, `schedule_repos`. Схему создают SQL-файлы в `db/migrations/`; API применяет их при старте
и пишет выполненные версии в таблицу `schema_migrations`.
При первом старте API создаёт одну учётную запись из `.env`:

```
AUTH_USERNAME=Admin
AUTH_PASSWORD=ваш_пароль
```

Это и есть логин для входа.
Если `AUTH_PASSWORD` оставить пустым, API сгенерирует случайный пароль
и напишет его в лог (журнал контейнера `api`).

Пароль можно сменить прямо в дашборде: меню пользователя в правом верхнем углу →
«Аккаунт» → «Сменить пароль»
(нужно ввести текущий пароль). После смены все остальные сессии аккаунта закрываются,
текущая остаётся. Значения `AUTH_PASSWORD` в `.env` действуют только при создании
учётной записи и сменённый в дашборде пароль не перезаписывают.

Без входа дашборд показывает только форму логина: сессия живёт в HttpOnly-cookie
(7 дней), файлы `data/` и API проверки закрыты — nginx спрашивает сессию у API.

Если пароль забыт, базу можно пересоздать — запись снова создастся из `.env` (все сессии при этом
сбрасываются, проекты и отчёты в PostgreSQL остаются):

```bash
docker compose stop api
psql -h 127.0.0.1 -U techdebt -d techdebt -c "DELETE FROM users"
docker compose start api
```

Попытки входа ограничены: после 10 неудач для логина или 30 для IP за 5 минут
вход блокируется на время окна. После успешного входа прежняя сессия аккаунта
удаляется, создаётся новая.

### Админ-панель: пользователи, тарифы и доступ

Администратор (`role = admin`) открывает в меню пользователя пункт «Пользователи»:

- создаёт и удаляет пользователей, меняет роль (`admin` / `user`), сбрасывает пароль
  и назначает тариф (`GET/POST /api/admin/users`, `PATCH/DELETE /api/admin/users/<id>`);
- выдаёт и отзывает доступ пользователей к репозиториям
  (`GET /api/admin/repos`, `POST/DELETE /api/admin/repos/<project_key>/access`);
- создаёт и переименовывает компании, меняет тариф компании
  (`POST /api/admin/companies`, `PATCH /api/admin/companies/<id>`);
- смотрит историю смены тарифов (`GET /api/admin/users/<id>/plan-history`)
  и журнал действий в админ-панели (`GET /api/admin/audit`).

Тарифы заданы в `db/migrations/002_seed_roles_plans.sql`: Free — 1 репозиторий, 0 ₽;
Starter — 5 репозиториев, 9 900 ₽; Growth — 20 репозиториев, 29 900 ₽. У администратора
есть скрытый безлимитный тариф «admin» (`db/migrations/014_admin_plan.sql`): он не
показывается в публичном списке тарифов, назначается автоматически при создании
администратора и не может быть выдан обычному пользователю или компании. Обычный
пользователь видит только свои проекты и проекты, к которым ему выдан доступ.

Таблицы админ-панели (пользователи, компании, репозитории, тарифы, журнал действий)
устроены одинаково: фильтр — поле поиска в шапке столбца, сортировка — клик по
заголовку (↓ → ↑ → ×), страницы — по 10, 20 или все строки («Назад» / «Вперёд»).
Тариф «Администратор» не входит в список тарифов, которые можно назначить
пользователю или компании: администратору он назначается автоматически.

### 5. Проверка из интерфейса

1. Откройте http://localhost:8081 и войдите под созданным пользователем.
2. Нажмите **«Проверить репозиторий»** в правом верхнем углу.
3. Укажите ссылку вида `https://github.com/owner/repo` или
   `https://gitlab.com/group/repo` (в GitLab можно и вложенную группу:
   `https://gitlab.com/group/subgroup/repo`, а также ссылку на ветку `/-/tree/<ветка>`);
   при необходимости — ветку и токен для приватного репозитория.
4. Администратор видит флажок **«Сборка C# (dotnet build)»**: для .NET-проектов он
   разрешает сборку, без него C# и VB.NET проверяет только Semgrep.
5. Нажмите **«Скачать и проверить»**.

Окно покажет этапы: клонирование → проверка SonarQube → проверка Semgrep → ML-приоритизация → объяснение каждого пункта и рефакторинг от GigaChat.

Этапы SonarQube и Semgrep идут по очереди: Semgrep CE стартует только после SonarQube. и сохраняет отдельный JSON-отчёт
`semgrep_full_data.json`. Находки Semgrep добавляются в общий список проблем для GigaChat
(с пометкой источника) и показываются в дашборде отдельной секцией.

Кроме SonarQube, пайплайн берёт метрики активности репозитория из GitHub API или GitLab API
(звёзды, форки, открытые issues, коммиты и авторы за 90 дней, участники, среднее время до merge).
Они сохраняются в `sonar_full_data.json` (поле `repo_metrics`), показываются в дашборде в разделе
«Метрики репозитория» и помогают GigaChat оценить бизнес-критичность.

Сначала приоритеты считает ML-модель (логистическая регрессия): каждая проблема получает
оценку риска (1–10), бизнес-критичности (1–10) и приоритет `риск × критичность` (1–100).
В самом конце работает GigaChat: объясняет каждый пункт техдолга простым языком,
предлагает рефакторинг и строит roadmap модернизации по фазам. Объяснения сохраняются
в `gigachat_explanations.txt`, а приоритеты и план — в `roadmap.json`; они показываются
в дашборде в разделах «Приоритизация», «Roadmap модернизации» и в списке проблем.
Если GigaChat вернул не JSON, roadmap строится по правилам, а приоритеты остаются за ML.
Если модели ещё нет, приоритеты и план строятся по-старому — через GigaChat или правила.

### ML-приоритизация (логистическая регрессия)

- **Модель.** Мультиномиальная логистическая регрессия `scikit-learn` по четырём уровням
  приоритета (`critical/high/medium/low`). Для каждого уровня считается средний технический
  риск и бизнес-критичность; по вероятностям классов они усредняются, итог — `риск × критичность`
  (1–100), уровень — по той же шкале.
- **Признаки.** Severity и тип проблемы, источник (SonarQube/Semgrep), трудозатраты, файл
  (тесты, интерфейс, глубина пути, число проблем в файле), метрики проекта (покрытие,
  дублирование, долг, размер, баги, уязвимости) и активность репозитория за 90 дней.
- **Обучение.** `python main.py train-priority` (в Docker: `docker compose run --rm pipeline train-priority`).
  Модуль `priority_ml.py` собирает размеченные проверки из таблицы `project_files`
  (источник `gigachat`/`expert`) и файлов `data/ml/labeled/*.json`, делит выборку на обучение и
  проверку и сохраняет модель в `data/ml/priority_model.json` вместе с расхождением с разметкой.
  Свежую разметку GigaChat для последних проверок собирает `scripts/build_ml_labels.py`.
- **Прогноз.** Не требует scikit-learn: коэффициенты читаются из JSON. В пояснении к каждому
  пункту указаны уверенность модели, оценка риска и критичности, главные факторы. Список
  факторов — в `priority_ml.py` (`FEATURE_LABELS`). Модель обучена на 106 размеченных проблемах
  из `IsaYanIO/FakeStoreReal`, `IsaYanIO/HolidayKeeper2` и `IsaYanIO/TechDebtManager`;
  расхождение с разметкой на проверочной выборке (14,8 %) пишется в `metrics.disagreement_percent` модели.
  Подробное описание признаков, обучения и ограничений — в [docs/ML_MODEL.md](docs/ML_MODEL.md).
По завершении появятся итоги: сколько проблем найдено, сколько критичных, баги,
код-смеллы, покрытие, **сколько времени заняла вся проверка** и топ-3 проблемы
с рекомендациями. Кнопка **«Открыть дашборд»** закрывает окно; данные на странице
обновляются автоматически.

Проверка выполняется в отдельном сервисе `api`: код скачивается в `workspace/`,
SonarQube анализирует проект под ключом `<PROJECT_KEY>-<owner>-<repo>`, отчёты
SonarQube и Semgrep сохраняются в PostgreSQL (таблица `project_files`) для
последней проверки и для каждого запуска; рабочие файлы этапов лежат в `data/`.

### Контроль SLA, повторы, вебхуки и расписание

- **SLA ≤15 минут.** Время каждой проверки сравнивается с лимитом `CHECK_SLA_SECONDS`
  (по умолчанию 900 с). В итогах проверки есть карточка «SLA ≤15 мин» (Да/Нет), а в
  таблице `projects` сохраняется поле `sla_met`. Если лимит превышен, в лог API
  пишется предупреждение.
- **Повторы при сбое сети.** Запросы к GitHub/GitLab API, архиву репозитория и SonarQube
  повторяются до 3 раз с паузой 1,5 с и 3 с. Повторяются ошибки сети, `429` и `5xx`.
- **Параллельные запросы к API.** Метрики репозитория (сведения, коммиты, участники,
  PR/MR) запрашиваются одновременно в нескольких потоках.
- **Вебхуки.** `POST /api/webhooks/github` и `POST /api/webhooks/gitlab` принимают событие
  `push` и запускают проверку ветки. В настройках вебхука укажите URL
  `https://<адрес дашборда>/api/webhooks/github` (или `gitlab`). Если задан
  `WEBHOOK_SECRET`, проверяется подпись GitHub (`X-Hub-Signature-256`) или токен
  GitLab (`X-Gitlab-Token`); без `WEBHOOK_SECRET` вебхук отвечает `503`. Если проверка уже идёт, API отвечает `busy`.
- **Расписание.** Хранится в таблицах `schedule_settings` и `schedule_repos` (API: `GET/PUT /api/schedule`, только администратор):
  `{"enabled": true, "interval_minutes": 60, "repos": [{"repo_url": "...", "branch": null}]}`.
  API раз в 30 с проверяет расписание и запускает проверку, когда проект свободен. Токены репозиториев в ответе скрыты.

### 6. Пайплайн из командной строки

```bash
docker compose run --rm --build pipeline all --repo https://github.com/owner/repo
```

Контейнер `pipeline` одноразовый: скачивает код в `workspace/`, запускает
`sonar-scanner` внутри себя (SonarQube доступен как `http://sonarqube:9000`),
затем `semgrep` (инструмент и правила уже в образе), сохраняет отчёты в `data/`
и отправляет объединённые проблемы в GigaChat.

Отдельные этапы:

```bash
docker compose run --rm pipeline clone --repo https://github.com/owner/repo
docker compose run --rm pipeline sonar
docker compose run --rm pipeline semgrep
docker compose run --rm pipeline explain
```

### Остановка и повторный запуск

Профиль `--profile cloudpub` указывайте всегда, если стек поднимали с публичными
туннелями: без профиля Compose не видит `cloudpub` и `cloudpub_sonar` и оставляет
их работать снаружи.

**Остановить.** Данные и адреса CloudPub сохраняются.

```bash
docker compose --profile cloudpub stop       # контейнеры остановлены, но не удалены
docker compose --profile cloudpub ps         # все сервисы должны быть в статусе Exited
```

`stop` — самый безопасный вариант: после него `up -d` поднимает всё за секунды.

**Убрать контейнеры и сеть.** Данные SonarQube, PostgreSQL и адреса туннелей остаются.

```bash
docker compose --profile cloudpub down
```

**Запустить снова.**

```bash
docker compose --profile cloudpub up -d              # обычный запуск, без пересборки
bash scripts/rebuild-local.sh                        # после правок кода: быстро, без Docker Hub
docker compose --profile cloudpub up -d --build      # полная сборка: после правок Dockerfile/зависимостей
```

SonarQube после старта поднимается 2–3 минуты; `api` и дашборд ждут его и начнут
отвечать позже. Порядок проверки:

```bash
docker compose --profile cloudpub ps                  # db — healthy, остальные — Up
docker compose logs -f sonarqube                      # ждём "SonarQube is operational"
docker compose logs --tail 30 cloudpub cloudpub_sonar # здесь публичные адреса
docker compose logs -f api                            # логи проверок
```

Публичные адреса после `stop`/`down`/`up` не меняются. Они теряются только при
удалении томов (`down -v`, `docker volume prune`), смене `CLOUDPUB_TOKEN` или
удалении публикации в кабинете CloudPub — в этом случае адрес придётся заново
взять из логов туннеля.

> Не выполняйте `docker volume prune` и `docker system prune --volumes`: они стирают
> базу SonarQube, PostgreSQL и конфиги туннелей, то есть и данные, и адреса.
>
> У `db`, `sonarqube` и `dashboard` нет restart-политики, поэтому после перезагрузки ПК
> или Docker Desktop проверяйте `docker compose --profile cloudpub ps` и поднимайте
> стек командой `up -d` заново.

Только туннели, без остановки самого стека (локальные адреса продолжают работать,
снаружи — нет):

```bash
docker compose --profile cloudpub stop cloudpub cloudpub_sonar
docker compose --profile cloudpub up -d cloudpub cloudpub_sonar
```

На Linux перед первым запуском может понадобиться:
`sudo sysctl -w vm.max_map_count=262144`.

## Публикация через CloudPub

CloudPub даёт публичные HTTPS-адреса без проброса портов и настройки роутера: два независимых
туннеля — для дашборда (`dashboard:80`) и для веб-интерфейса SonarQube (`sonarqube:9000`).
ПК с Docker Desktop должен быть включён. Токен берётся в личном кабинете
[cloudpub.ru](https://cloudpub.ru).

1. Добавьте токен в `.env`:

   ```
   CLOUDPUB_TOKEN=ваш_токен
   ```

2. Запустите стек с профилем `cloudpub`:

   ```bash
   docker compose --profile cloudpub up -d            # образы уже собраны
   docker compose --profile cloudpub up -d --build    # только первая сборка
   ```

3. Посмотрите публичный адрес в логах:

   ```bash
   docker compose logs -f cloudpub
   ```

   В логе будет строка вида `Сервис опубликован: dashboard:80 -> <имя>.cloudpub.ru`.

4. Откройте этот HTTPS-адрес. Дашборд проксирует `/api` на сервис `api`, поэтому
   проверка репозиториев работает и снаружи.

### Второй туннель: SonarQube

Сервис `cloudpub_sonar` публикует веб-интерфейс SonarQube. Он запускается тем же
профилем `cloudpub` и поднимается вместе со стеком. Пароль CloudPub на этом адресе
отключён (`--auth none`), чтобы страница входа не запрашивалась при каждом открытии;
входить нужно в сам SonarQube — `admin` и ваш пароль.

```bash
docker compose --profile cloudpub up -d --build db sonarqube api dashboard cloudpub cloudpub_sonar
docker compose logs -f cloudpub_sonar     # здесь появится адрес SonarQube
```

В логе будет строка вида
`Сервис опубликован: [techdebt-sonar] http://sonarqube:9000 -> https://<имя>.cloudpub.ru:443` —
это адрес веб-интерфейса SonarQube. Открывается сразу страница входа SonarQube
(`admin` и ваш пароль). Внутри: **Projects** → проект с ключом
`<PROJECT_KEY>-<owner>-<repo>` → Issues, Measures, Quality Gate.

Туннель SonarQube использует отдельный том `cloudpub_sonar_config`, поэтому адрес дашборда
не меняется. Адреса обоих туннелей переживают перезапуск контейнеров.

> Важно: без пароля CloudPub адрес SonarQube доступен всем, кто его знает, — видны
> проекты и исходный код, а форма входа принимает попытки подбора. Сканирование всегда
> идёт по внутреннему адресу `http://sonarqube:9000` и от публикации не зависит.
>
> Если нужен пароль на сам адрес, включите авторизацию для публикации `techdebt-sonar`
> в личном кабинете CloudPub (тип `basic` или `form`). Из CLI её сменить нельзя:
> флаг `--auth` при повторном запуске уже существующей публикации серверные настройки
> авторизации не перезаписывает (так было и с `--username` / `--password`: они уходят
> в адрес бэкенда, а не в пароль публикации). Чтобы туннель не висел снаружи без
> присмотра, останавливайте его: `docker compose --profile cloudpub stop cloudpub_sonar`.

> Публичный адрес дашборда открывает форму входа: без логина и пароля данные и API
> закрыты. Но сама страница видна всем, а пароль можно подбирать; лимит попыток входа
> ограничен (см. раздел «Вход в дашборд»). На HTTPS-адресе CloudPub cookie сессии
> получает флаг Secure автоматически по заголовку `X-Forwarded-Proto`;
> `AUTH_COOKIE_SECURE=1` в `.env` включает флаг принудительно.

Остановить только туннели:

```bash
docker compose --profile cloudpub stop cloudpub cloudpub_sonar
```

## Запуск без Docker

```bash
pip install -r requirements.txt

# SonarQube в Docker, остальное — на хосте
docker compose up -d sonarqube

python main.py all --repo https://github.com/owner/repo --start-sonarqube
```

Этапы по отдельности: `python main.py clone|sonar|semgrep|explain`, подробности — `python main.py --help`.
Локальный `sonar-scanner` используется, если установлен; иначе скрипт запускает
контейнер `sonarsource/sonar-scanner-cli`. Semgrep устанавливается из
`requirements.txt`; если локального `semgrep` нет, скрипт запускает его через
локальный образ `techdebtmanager-pipeline:latest`.

Дашборд для разработки:

```bash
cd dashboard
npm install
npm run dev
```

http://localhost:5173. Данные в dev-режиме отдаёт плагин из `vite.config.js`,
запросы `/api` проксируются на `http://127.0.0.1:8000` (запустите `docker compose up -d api`).

## Какие проекты анализируются

Пайплайн сам определяет тип приложения и языки по файлам репозитория и делит работу между двумя инструментами. SonarQube даёт метрики качества, долг и покрытие для поддерживаемых языков, Semgrep проверяет безопасность и типовые ошибки во всех остальных.

| Тип приложения | Что проверяет SonarQube | Что проверяет Semgrep |
| --- | --- | --- |
| Сайты и веб-интерфейсы (HTML, CSS, JS/TS, Vue, Svelte, React, Angular) | HTML, CSS, JS/TS, Vue, Svelte | JS/TS, Vue, HTML, React/Angular-правила, HTTP-ссылки |
| Мобильные Android (Java, Kotlin) | Java, Kotlin, XML, Gradle-конфиги | Java, Kotlin, AndroidManifest.xml, WebView, TLS |
| Мобильные Flutter / Dart | конфигурации и IaC | Dart, Info.plist, AndroidManifest.xml, TLS и WebView |
| Мобильные и десктопные Apple (Swift, Objective-C) | конфигурации и IaC | Swift, Objective-C, Info.plist, Keychain, ATS |
| Мобильные React Native / Expo / Capacitor / Cordova | JS/TS, HTML | JS/TS, AndroidManifest.xml, Info.plist, настройки WebView |
| Десктоп .NET (WPF, WinForms, Avalonia, MAUI/Xamarin) | C#, VB.NET через `dotnet build` + Scanner for MSBuild — только при проверке администратором; иначе конфигурации и IaC | C#, VB.NET, конфиги, обход проверки сертификатов |
| Десктоп Electron / Tauri | HTML, CSS, JS/TS | JS/TS, настройки Electron (`nodeIntegration`, `contextIsolation`, `webSecurity`), JSON/YAML |
| Десктоп и системные C/C++ | конфигурации и IaC | C/C++: буферы, `system()`, опасные строковые функции |
| Десктоп Python (Qt/Tkinter) и серверные Python, PHP, Go, Ruby, Scala | Python, PHP, Go, Ruby, Scala, Groovy | Python, PHP, Go, Ruby, Scala, IaC |
| Rust | конфигурации и IaC | Rust, Cargo-конфиги, Terraform/Docker |
| Инфраструктура (Docker, Terraform, Kubernetes) | IaC-плагин SonarQube | Dockerfile, Terraform, Kubernetes YAML, секреты |

Если SonarQube Community Edition не может разобрать стек (Swift, Objective-C, Dart, C/C++, Rust) или сборка не удалась, проверка не падает: SonarQube сохраняет пустой отчёт с причиной в поле `sonar_error`, а Semgrep продолжает анализ. Сборка .NET (`dotnet build`) выполняет команды из файлов проекта, поэтому она идёт только при проверке пользователем с ролью администратора. Администратор может выключить сборку для отдельной проверки флажком «Сборка C# (dotnet build)» в окне выбора репозитория. У остальных пользователей, а также в плановых и вебхук-проверках сборка не запускается: C# и VB.NET проверяет только Semgrep.

Ограничения:

- Java/Kotlin/Android собираются без Android SDK, поэтому правила, которым нужен байткод, пропускаются — анализ идёт по исходникам;
- у открытой SonarQube нет анализаторов C/C++, Swift/Objective-C, Dart и Rust; эти языки закрывает Semgrep;
- строки и метрики (ncloc, покрытие, техдолг) SonarQube считает только по своим языкам.

Определённый стек виден в окне проверки и в итогах, например:
`мобильное (Android); SonarQube проверит: XML, Kotlin; Semgrep проверит: XML, Kotlin` или
`мобильное/кроссплатформенное (Flutter); SonarQube проверит: нет языков; Semgrep проверит: Dart; SonarQube Community Edition не разбирает: Dart (эти языки проверяет Semgrep)`.

## Semgrep: проверка безопасности кода

Semgrep Community Edition встроен вместо PT Application Inspector и работает по той же
схеме, что и SonarQube:

1. Образ `docker/pipeline.Dockerfile` при сборке ставит `semgrep==1.189.0` из
   `requirements.txt`, кладёт правила `p/default` в `/opt/semgrep-rules/default.yml`
   и правила для мобильных, десктопных и веб-приложений из
   `docker/semgrep/app-types.yml` в `/opt/semgrep-rules/app-types.yml`.
   При проверке инструмент и правила не скачиваются из сети. Правила `app-types.yml`
   проверяют `AndroidManifest.xml`, `Info.plist`, Dart/Flutter, Swift/Objective-C,
   Electron, .NET, C/C++ и веб-шаблоны.
2. После сбора данных SonarQube пайплайн запускает `semgrep scan --json` по коду
   в `workspace/` и сохраняет нормализованный JSON-отчёт `data/semgrep_full_data.json`.
   В отчёте есть `summary` (число находок по уровням, число ошибок и файлов),
   `findings` (правило, файл, строка, сообщение, severity, CWE, OWASP, ссылки)
   и список проверенных файлов.
3. Находки Semgrep добавляются в `data/sonar_full_data.json` в поле `issues` с
   `source: "semgrep"` и в `semgrep` (краткая сводка). GigaChat получает проблемы
   обоих инструментов и ранжирует их вместе.
   Тексты находок Semgrep, сообщения проблем SonarQube, названия CWE и OWASP
   переводятся на русский язык. Перевод делает GigaChat и сохраняет в кэш
   `data/translations_ru.json`; известные правила и CWE имеют запасной русский
   перевод и работают без сети. Исходный английский текст остаётся в поле
   `message_original`.
4. Отчёты сохраняются в PostgreSQL (таблица `project_files`), а дашборд показывает секцию «Semgrep» с находками и сводкой.

Настройки (необязательно): `SEMGREP_RULES_DIR` — папка локальных правил, по умолчанию
`/opt/semgrep-rules`; `SEMGREP_CONFIG` — конкретный файл или папка правил для CLI.
Отдельный запуск: `docker compose run --rm pipeline semgrep` или
`docker compose run --rm pipeline explain`.

## Дашборд

Что показывает:

- переключатель проектов в шапке — все ранее проверенные репозитории: сохранённые
  проверки из PostgreSQL плюс все проекты, которые уже есть в SonarQube (`GET /api/projects`),
  при открытии показывается последний;
- кнопка «Удалить из истории» рядом с переключателем: удаляет проект, проверки и файлы
  отчётов из PostgreSQL (`DELETE /api/projects/<project_key>`), проект из SonarQube
  и скачанную папку `workspace/<репозиторий>`; новая проверка того же репозитория
  возвращает его в историю;
- кнопка «Перепроверить» для выбранного проекта: ссылка на репозиторий подставляется
  в диалог проверки, а результат записывается в тот же проект — новый запуск
  в `runs`, предыдущие проверки остаются в истории;
- если у старой проверки ответ GigaChat не сохранился, дашборд догружает метрики и issues
  из SonarQube (`POST /api/projects/<project_key>/data`) и сохраняет их в PostgreSQL;
- каждая новая проверка хранится отдельно в `project_files` (последняя и по `run_id`),
  поэтому история по проекту не затирается;
- повторная проверка сохраняет снимок метрик (`metrics_snapshot.json` в `project_files`)
  и сравнение с предыдущей проверкой (`comparison.json`): изменение метрик SonarQube и
  репозитория, а также **Change lead time** — среднее время от создания PR/MR до слияния
  по GitHub/GitLab API. В дашборде появляется секция «Сравнение «до/после»» с целью
  пилота: снижение Change lead time на 15% и более;
- дату проверки и время, которое она заняла (для проектов, проверенных через API);
- сводку проекта из SonarQube (баги, код-смеллы, уязвимости, покрытие, техдолг, Quality Gate);
- отдельную секцию «Semgrep»: сводка находок и список уязвимостей с файлом, строкой, правилом и CWE;
- проблемы, объяснённые GigaChat: «что не так», «почему это важно», причина приоритета и рекомендация;
- ранжирование от критичных к менее важным с фильтром по уровню;
- сверку каждой проблемы с исходной issue SonarQube (severity, правило, трудозатраты);
- полный текст ответа GigaChat в свёрнутом блоке;
- окно запуска проверки нового репозитория с прогрессом и итогами;
- главная страница до входа: возможности платформы, сравнение «до/после», для кого, тарифы и часто задаваемые вопросы; логотип в шапке дашборда ведёт на главную;
- страница и выбранный проект запоминаются в браузере (localStorage) и восстанавливаются после перезагрузки; если страница недоступна роли, открывается дашборд.

Данные читаются при открытии страницы через API
(`/api/projects/<проект>/files/<файл>`); их источник — PostgreSQL (`project_files`).
Если проверок ещё нет, дашборд предложит запустить проверку.

### Сравнение «до/после» и Change lead time

При каждой проверке API сохраняет короткий снимок метрик в `metrics_snapshot.json`
(таблица `project_files`): проблемы, баги, код-смеллы,
уязвимости, покрытие, технический долг, дублирование, активность репозитория и
`change_lead_time_hours`. Change lead time считается как среднее время от создания
PR/MR до слияния по GitHub/GitLab API; если в репозитории нет merged PR/MR, значение
равно `null` и сравнение по нему не строится.

После второй и следующих проверок того же проекта создаётся `comparison.json`
(в `project_files` для последней проверки и для её `run_id`):

- `change_lead_time`: значения «до» и «после», изменение в процентах, цель `-15%`
  и признак `target_met` (изменение ≤ −15%);
- `metrics`: список метрик с полями `before`, `after`, `delta`, `delta_percent`
  и направлением улучшения `direction` (`up` — рост лучше, `down` — снижение лучше).

Для старых проверок без `metrics_snapshot.json` сервер берёт метрики из их
`sonar_full_data.json`. Если прошлая проверка не найдена, в `comparison.json` пишется
`available: false`, и секция в дашборде не показывается.

## Оптимизация и производительность

- **Пул соединений PostgreSQL.** API держит пул `psycopg-pool` (от 1 до 16 соединений,
  ожидание 10 с) и берёт соединение на время запроса — новое подключение к серверу
  не создаётся на каждый запрос.
- **Пакетные запросы.** Список доступов ко всем репозиториям для админ-панели читается
  одним запросом, а освобождение мест за удалённые проекты — одной операцией вместо цикла.
- **Индексы.** Миграция `db/migrations/015_db_perf.sql` добавляет индекс
  `audit_log_created_at_id` для журнала действий по дате, индексы для внешних ключей
  (`audit_log.actor_id`, `company_plan_history.changed_by`,
  `company_plan_history.plan_id`, `company_access.granted_by`) и обновляет статистику
  планировщика (`ANALYZE`).
- **Статика дашборда.** nginx сжимает текстовые ответы (gzip), кэширует файлы
  `/assets/` с хешем в имени на год, а `index.html` отдаёт без кэша, чтобы после
  обновления браузер взял новые файлы.
- **Ленивые чанки.** Страницы «Аккаунт» и «Пользователи» загружаются отдельными
  файлами только при открытии, поэтому первый экран дашборда весит меньше.

Миграцию `015_db_perf.sql` API применяет при старте, как и остальные. После обновления
`requirements.txt` (добавлен `psycopg-pool`) образ `api` нужно пересобрать:
`docker compose build api && docker compose up -d api`.

## Тесты

Автотесты API лежат в `tests/test_companies.py` (проверяют связи «тариф — компания —
пользователь» в PostgreSQL). Запуск в контейнере `api` при поднятом стеке и базе
`techdebt`:

```bash
docker compose run --rm --no-deps -T --entrypoint python \
  -v "<путь к проекту>/tests:/app/tests:ro" api -m unittest discover -s tests -v
```

На Windows укажите полный путь к папке `tests`, например
`-v "D:/mydev/dkr/TechDev/tests:/app/tests:ro"`.

## Что было объединено

| Было | Стало |
| --- | --- |
| `TechDebtManager-GitCopy/GitCopy.py` | `main.py`, команда `clone` |
| `sonar_parser/sonar_parser.py` | `main.py`, команда `sonar` |
| `sonar_parser/report_analyze.py` | `main.py`, команда `explain` |
| `sonar-test/docker-compose.yml` | корневой `docker-compose.yml` |
| `TechDebtManager-ReactDasboard` | `dashboard` |
| `sonar_parser/*.json`, `*.txt` | `data/*.json`, `*.txt` |

Ключи доступа лежат в `.env` (файл в `.gitignore`), в коде их нет.

## Если что-то не работает

- **Кнопка проверки пишет «API недоступен»** — поднимите сервис: `docker compose up -d api`.
- **«Проверка уже выполняется»** — одновременно идёт одна проверка, дождитесь завершения.
- **401/403 при сканировании** — проверьте `SONAR_TOKEN` и что токен от того же экземпляра SonarQube.
- **SonarQube долго стартует** — проверка ждёт до 600 секунд; смотрите `docker compose logs -f sonarqube`.
- **В журнале «Semgrep не выполнен»** — образ `api`/`pipeline` собран без Semgrep.
  Выполните полную пересборку: `docker compose build pipeline api`, затем
  `docker compose up -d --force-recreate api dashboard` (правила лежат в образе).
- **Дашборд пишет об ошибке данных** — выполните проверку из интерфейса или прогон пайплайна.
- **Порт занят** — порт дашборда задаётся переменной `DASHBOARD_PORT` (по умолчанию 8081),
  API — `API_PORT` (по умолчанию 8000):
  `DASHBOARD_PORT=8082 docker compose up -d dashboard`.
- **GigaChat вернул ошибку** — проверьте `GIGACHAT_CREDENTIALS` и доступ к API.
- **«The read operation timed out» на шаге GigaChat** — большой отчёт генерируется дольше
  30 секунд (таймаут по умолчанию в SDK). В пайплайне теперь таймаут 300 с и три попытки;
  при необходимости увеличьте `GIGACHAT_TIMEOUT` в `.env` и перезапустите `api`.
- **Сборка падает на строке `curl ... binaries.sonarsource.com` с `exit code: 22`** —
  сайт раздачи сканера отдаёт 403 (в том числе по гео-признаку). В `docker/pipeline.Dockerfile`
  сканер уже копируется из образа `sonarsource/sonar-scanner-cli` на Docker Hub, поэтому
  достаточно обновить базу: `docker compose build --pull api`.
