-- Схема базы TechDebtManager (PostgreSQL). Файл выполняется один раз:
-- версия пишется в таблицу schema_migrations. Повторный запуск ничего не меняет.

CREATE TABLE IF NOT EXISTS roles (
    id SERIAL PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plans (
    id SERIAL PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    max_repos INTEGER NOT NULL CHECK (max_repos >= 0),
    price_rub INTEGER NOT NULL DEFAULT 0 CHECK (price_rub >= 0),
    target_segment TEXT NOT NULL DEFAULT ''
);

-- Подписка принадлежит организации; тариф, лимит и занятые места — у подписки.
-- owner_id и users.subscription_id образуют циклическую ссылку, поэтому
-- внешний ключ users.subscription_id добавляется после создания обеих таблиц.
CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role_id INTEGER NOT NULL REFERENCES roles(id) ON DELETE RESTRICT,
    subscription_id INTEGER,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS users_subscription_id ON users(subscription_id);

CREATE TABLE IF NOT EXISTS subscriptions (
    id SERIAL PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    plan_id INTEGER NOT NULL REFERENCES plans(id) ON DELETE RESTRICT,
    owner_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS subscriptions_plan_id ON subscriptions(plan_id);
CREATE INDEX IF NOT EXISTS subscriptions_owner_id ON subscriptions(owner_id);

ALTER TABLE users
    ADD CONSTRAINT users_subscription_id_fkey
    FOREIGN KEY (subscription_id)
    REFERENCES subscriptions(id)
    ON DELETE SET NULL;

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS sessions_user_id ON sessions(user_id);
CREATE INDEX IF NOT EXISTS sessions_expires_at ON sessions(expires_at);

-- Проекты и их проверки (история вместо файлов index.json).
CREATE TABLE IF NOT EXISTS projects (
    id SERIAL PRIMARY KEY,
    project_key TEXT NOT NULL UNIQUE,
    directory TEXT NOT NULL,
    repo TEXT,
    repo_url TEXT,
    branch TEXT,
    last_run TEXT,
    scanned_at TIMESTAMPTZ,
    duration_seconds INTEGER,
    sla_met BOOLEAN,
    issues INTEGER,
    hidden BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS projects_scanned_at ON projects(scanned_at DESC);

CREATE TABLE IF NOT EXISTS runs (
    id BIGSERIAL PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    run_id TEXT NOT NULL,
    scanned_at TIMESTAMPTZ,
    duration_seconds INTEGER,
    issues INTEGER,
    snapshot JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (project_id, run_id)
);

CREATE INDEX IF NOT EXISTS runs_project_scanned_at
    ON runs(project_id, scanned_at DESC);

-- Занятые места по тарифу: место принадлежит подписке и проекту.
-- При удалении подписки или проекта место освобождается автоматически.
CREATE TABLE IF NOT EXISTS subscription_repos (
    subscription_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
    project_key TEXT NOT NULL REFERENCES projects(project_key) ON DELETE CASCADE,
    repo_key TEXT NOT NULL CHECK (repo_key = lower(repo_key)),
    scanned_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (subscription_id, project_key)
);

CREATE INDEX IF NOT EXISTS subscription_repos_project_key
    ON subscription_repos(project_key);
CREATE INDEX IF NOT EXISTS subscription_repos_repo_key
    ON subscription_repos(repo_key);

-- Выданный подписке доступ к проекту другой подписки.
CREATE TABLE IF NOT EXISTS subscription_access (
    project_key TEXT NOT NULL REFERENCES projects(project_key) ON DELETE CASCADE,
    repo_key TEXT NOT NULL DEFAULT '' CHECK (repo_key = lower(repo_key)),
    subscription_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
    granted_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    granted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (project_key, subscription_id)
);

CREATE INDEX IF NOT EXISTS subscription_access_subscription_id
    ON subscription_access(subscription_id);
CREATE INDEX IF NOT EXISTS subscription_access_repo_key
    ON subscription_access(repo_key);

-- История смены тарифов подписки.
CREATE TABLE IF NOT EXISTS subscription_plan_history (
    id SERIAL PRIMARY KEY,
    subscription_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
    plan_id INTEGER REFERENCES plans(id) ON DELETE RESTRICT,
    changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    changed_by INTEGER REFERENCES users(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS subscription_plan_history_subscription_id
    ON subscription_plan_history(subscription_id, changed_at DESC);

-- Журнал действий: кто, что и когда сделал.
CREATE TABLE IF NOT EXISTS audit_log (
    id BIGSERIAL PRIMARY KEY,
    actor_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    actor_name TEXT,
    action TEXT NOT NULL,
    target_type TEXT,
    target_id TEXT,
    details JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS audit_log_created_at ON audit_log(created_at DESC);
