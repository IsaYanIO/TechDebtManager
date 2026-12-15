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
├── auth.py                       # вход в дашборд: пользователи и сессии в SQLite
├── dashboard/
│   ├── Dockerfile                # сборка React и раздача через nginx
│   ├── nginx.conf
│   └── src/                      # React-приложение и окно проверки
├── requirements.txt
├── TOKENS.md                     # где получить SONAR_TOKEN, GigaChat, CloudPub, GIT_TOKEN
├── .env.example
├── data/                         # результаты, монтируется в контейнеры
│   └── projects/                 # по папке на проект: runs/<время>/ на каждую проверку
│                                 # + index.json со списком проверок
└── workspace/                    # скачанный код репозиториев
```

## Запуск в Docker

Нужен Docker с Compose v2 и около 4 ГБ свободной памяти. Порты по умолчанию:
8081 — дашборд, 9000 — SonarQube, 8000 — API (только localhost).

### 1. Файл настроек

```bash
cp .env.example .env      # Windows: copy .env.example .env
```

Заполните в `.env`:

- `AUTH_USERNAME` / `AUTH_PASSWORD` — логин и пароль для входа в дашборд
  (пароль генерируется и сохраняется в `data/auth_initial_password.txt`);
- `GIGACHAT_CREDENTIALS` — Authorization key из GigaChat Studio (Base64 от
  `client_id:client_secret`); модель задаётся в `GIGACHAT_MODEL`;
- `GIT_TOKEN` — только для приватных репозиториев; токен также можно ввести
  в окне проверки.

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

Дашборд закрыт авторизацией, пользователь и сессии лежат в SQLite-базе `data/auth.db`.
При первом старте API создаёт одну учётную запись из `.env`:

```
AUTH_USERNAME=Admin
AUTH_PASSWORD=ваш_пароль
```

Это и есть логин для входа.
Если `AUTH_PASSWORD` оставить пустым, API сгенерирует случайный пароль
и запишет его в `data/auth_initial_password.txt`.

Пароль можно сменить прямо в дашборде: меню пользователя в правом верхнем углу →
«Аккаунт» → «Сменить пароль»
(нужно ввести текущий пароль). После смены все остальные сессии аккаунта закрываются,
текущая остаётся. Значения `AUTH_PASSWORD` в `.env` действуют только при создании
учётной записи и сменённый в дашборде пароль не перезаписывают.

Без входа дашборд показывает только форму логина: сессия живёт в HttpOnly-cookie
(7 дней), файлы `data/` и API проверки закрыты — nginx спрашивает сессию у API.

Если пароль забыт, базу можно пересоздать — запись снова создастся из `.env` (все сессии при этом
сбрасываются, результаты проверок в `data/projects/` остаются):

```bash
docker compose stop api
rm data/auth.db            # Windows: del datauth.db
docker compose start api
```

### 5. Проверка из интерфейса

1. Откройте http://localhost:8081 и войдите под созданным пользователем.
2. Нажмите **«Проверить репозиторий»** в правом верхнем углу.
3. Укажите ссылку вида `https://github.com/owner/repo` или
   `https://gitlab.com/group/repo` (в GitLab можно и вложенную группу:
   `https://gitlab.com/group/subgroup/repo`, а также ссылку на ветку `/-/tree/<ветка>`);
   при необходимости — ветку и токен для приватного репозитория.
4. Нажмите **«Скачать и проверить»**.

Окно покажет этапы: клонирование → проверка SonarQube и Semgrep → объяснение GigaChat → приоритизация и roadmap.

После SonarQube пайплайн запускает Semgrep CE и сохраняет отдельный JSON-отчёт
`semgrep_full_data.json`. Находки Semgrep добавляются в общий список проблем для GigaChat
(с пометкой источника) и показываются в дашборде отдельной секцией.

Кроме SonarQube, пайплайн берёт метрики активности репозитория из GitHub API или GitLab API
(звёзды, форки, открытые issues, коммиты и авторы за 90 дней, участники, среднее время до merge).
Они сохраняются в `sonar_full_data.json` (поле `repo_metrics`), показываются в дашборде в разделе
«Метрики репозитория» и помогают GigaChat оценить бизнес-критичность.

После объяснений GigaChat отдельно запрашивает приоритизацию и roadmap модернизации:
каждая проблема получает оценку риска (1–10), бизнес-критичности (1–10) и приоритет
`риск × критичность` (1–100), а план работ разбивается на фазы. Результат сохраняется
в `roadmap.json` рядом с отчётом проверки и показывается в дашборде в разделах
«Приоритизация» и «Roadmap модернизации». Если GigaChat вернул не JSON, приоритеты
и план строятся по тем же правилам без AI.
По завершении появятся итоги: сколько проблем найдено, сколько критичных, баги,
код-смеллы, покрытие, **сколько времени заняла вся проверка** и топ-3 проблемы
с рекомендациями. Кнопка **«Открыть дашборд»** закрывает окно; данные на странице
обновляются автоматически.

Проверка выполняется в отдельном сервисе `api`: код скачивается в `workspace/`,
SonarQube анализирует проект под ключом `<PROJECT_KEY>-<owner>-<repo>`, отчёты
SonarQube и Semgrep сохраняются в `data/` и в папку проверки
`data/projects/<проект>/runs/<время>/`.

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

> Публичный адрес дашборда доступен всем, у него нет авторизации: любой, кто знает ссылку,
> может запускать проверки и расходовать кредиты GigaChat. Для постоянного хостинга
> закройте дашборд Basic Auth в nginx или ограничьте доступ средствами CloudPub.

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

Пайплайн сам определяет стек по файлам репозитория и подбирает способ анализа:

| Тип проекта | Как анализируется |
| --- | --- |
| Сайты (JS/TS, HTML, CSS, Vue, Svelte) | `sonar-scanner` (Node.js установлен в образе) |
| Десктоп/сервер .NET (C#, VB.NET) | `dotnet build` + Scanner for MSBuild (в образе .NET SDK 8 и `dotnet-sonarscanner` 10.4.1) |
| Android и JVM (Java, Kotlin) | `sonar-scanner` по исходникам, без classpath |
| Python, PHP, Go, Ruby, Scala, Groovy | `sonar-scanner` |
| XML, SQL, JSON-конфиги | `sonar-scanner` |

Ограничения открытой SonarQube Community Edition (именно она в compose):

- C/C++, Swift/Objective-C, Dart/Flutter и Rust не анализируются — нужны коммерческие
  издания; в сообщении проверки это пишется отдельной строкой;
- Java/Kotlin/Android собираются без Android SDK, поэтому правила, которым нужен байткод
  (`sonar.java.binaries`), пропускаются — анализ идёт по исходникам;
- если сборка .NET падает (нет пакетов, другой SDK), C#/VB остаются без анализа,
  проверка продолжается по остальным файлам и пишет предупреждение в журнал.

Определённый стек виден в окне проверки на шаге «Проверка SonarQube», например:
`десктоп/сервер (.NET) + сайт (веб); SonarQube проверит: HTML, C#, JavaScript, CSS`.

## Semgrep: проверка безопасности кода

Semgrep Community Edition встроен вместо PT Application Inspector и работает по той же
схеме, что и SonarQube:

1. Образ `docker/pipeline.Dockerfile` при сборке ставит `semgrep==1.189.0` из
   `requirements.txt` и кладёт правила `p/default` в `/opt/semgrep-rules/default.yml`.
   При проверке инструмент и правила не скачиваются из сети.
2. После сбора данных SonarQube пайплайн запускает `semgrep scan --json` по коду
   в `workspace/` и сохраняет нормализованный JSON-отчёт `data/semgrep_full_data.json`.
   В отчёте есть `summary` (число находок по уровням, число ошибок и файлов),
   `findings` (правило, файл, строка, сообщение, severity, CWE, OWASP, ссылки)
   и список проверенных файлов.
3. Находки Semgrep добавляются в `data/sonar_full_data.json` в поле `issues` с
   `source: "semgrep"` и в `semgrep` (краткая сводка). GigaChat получает проблемы
   обоих инструментов и ранжирует их вместе.
4. Отчёты сохраняются в `data/projects/<проект>/` и в каждую папку
   `runs/<время>/`, а дашборд показывает секцию «Semgrep» с находками и сводкой.

Настройки (необязательно): `SEMGREP_RULES_DIR` — папка локальных правил, по умолчанию
`/opt/semgrep-rules`; `SEMGREP_CONFIG` — конкретный файл или папка правил для CLI.
Отдельный запуск: `docker compose run --rm pipeline semgrep` или
`docker compose run --rm pipeline explain`.

## Дашборд

Что показывает:

- переключатель проектов в шапке — все ранее проверенные репозитории: сохранённые отчёты из
  `data/projects/` плюс все проекты, которые уже есть в SonarQube (`GET /api/projects`),
  при открытии показывается последний;
- кнопка «Удалить из истории» рядом с переключателем: удаляет папку проекта из
  `data/projects/` со всеми проверками и убирает проект из списка
  и скачанную папку `workspace/<репозиторий>` (`DELETE /api/projects/<project_key>`);
  сам проект в SonarQube остаётся, а новая
  проверка того же репозитория возвращает его в историю;
- кнопка «Перепроверить» для выбранного проекта: ссылка на репозиторий подставляется
  в диалог проверки, а результат записывается в тот же проект — новая папка
  `data/projects/<проект>/runs/<время>/`, предыдущие проверки остаются в истории;
- если у старой проверки ответ GigaChat не сохранился, дашборд догружает метрики и issues
  из SonarQube (`POST /api/projects/<project_key>/data`) и показывает их без объяснений;
- каждая новая проверка кладётся в свою папку `data/projects/<проект>/runs/<время>/`,
  поэтому история по проекту не затирается; рядом с `runs/` лежат файлы последней проверки;
- повторная проверка сохраняет снимок метрик (`metrics_snapshot.json` в папке проверки)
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
- окно запуска проверки нового репозитория с прогрессом и итогами.

Данные читаются при открытии страницы из `/data/gigachat_explanations.txt`,
`/data/sonar_full_data.json` и `/data/semgrep_full_data.json`. Если файлов ещё нет,
дашборд предложит запустить проверку.

### Сравнение «до/после» и Change lead time

При каждой проверке API сохраняет короткий снимок метрик в
`data/projects/<проект>/runs/<время>/metrics_snapshot.json`: проблемы, баги, код-смеллы,
уязвимости, покрытие, технический долг, дублирование, активность репозитория и
`change_lead_time_hours`. Change lead time считается как среднее время от создания
PR/MR до слияния по GitHub/GitLab API; если в репозитории нет merged PR/MR, значение
равно `null` и сравнение по нему не строится.

После второй и следующих проверок того же проекта создаётся `comparison.json`
(рядом с файлами последней проверки и в её папке `runs/<время>/`):

- `change_lead_time`: значения «до» и «после», изменение в процентах, цель `-15%`
  и признак `target_met` (изменение ≤ −15%);
- `metrics`: список метрик с полями `before`, `after`, `delta`, `delta_percent`
  и направлением улучшения `direction` (`up` — рост лучше, `down` — снижение лучше).

Для старых проверок без `metrics_snapshot.json` сервер берёт метрики из их
`sonar_full_data.json`. Если прошлая проверка не найдена, в `comparison.json` пишется
`available: false`, и секция в дашборде не показывается.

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
