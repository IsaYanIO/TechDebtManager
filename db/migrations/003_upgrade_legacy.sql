-- Переход со старой схемы (users.plan_id, user_repos, repo_access,
-- user_plan_history) на подписки. На новой базе все шаги ничего не делают:
-- старых таблиц и столбцов там нет.

CREATE TABLE IF NOT EXISTS subscriptions (
    id SERIAL PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    plan_id INTEGER REFERENCES plans(id) ON DELETE RESTRICT,
    owner_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS updated_at
    TIMESTAMPTZ NOT NULL DEFAULT now();
CREATE INDEX IF NOT EXISTS subscriptions_plan_id ON subscriptions(plan_id);
CREATE INDEX IF NOT EXISTS subscriptions_owner_id ON subscriptions(owner_id);

ALTER TABLE users ADD COLUMN IF NOT EXISTS subscription_id
    INTEGER REFERENCES subscriptions(id) ON DELETE SET NULL;
ALTER TABLE users ADD COLUMN IF NOT EXISTS updated_at
    TIMESTAMPTZ NOT NULL DEFAULT now();
CREATE INDEX IF NOT EXISTS users_subscription_id ON users(subscription_id);

CREATE TABLE IF NOT EXISTS subscription_repos (
    subscription_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
    project_key TEXT NOT NULL REFERENCES projects(project_key) ON DELETE CASCADE,
    repo_key TEXT NOT NULL,
    scanned_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (subscription_id, project_key)
);

CREATE INDEX IF NOT EXISTS subscription_repos_project_key
    ON subscription_repos(project_key);
CREATE INDEX IF NOT EXISTS subscription_repos_repo_key
    ON subscription_repos(repo_key);

CREATE TABLE IF NOT EXISTS subscription_access (
    project_key TEXT NOT NULL REFERENCES projects(project_key) ON DELETE CASCADE,
    repo_key TEXT NOT NULL DEFAULT '',
    subscription_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
    granted_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    granted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (project_key, subscription_id)
);

CREATE INDEX IF NOT EXISTS subscription_access_subscription_id
    ON subscription_access(subscription_id);
CREATE INDEX IF NOT EXISTS subscription_access_repo_key
    ON subscription_access(repo_key);

CREATE TABLE IF NOT EXISTS subscription_plan_history (
    id SERIAL PRIMARY KEY,
    subscription_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
    plan_id INTEGER REFERENCES plans(id) ON DELETE RESTRICT,
    changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    changed_by INTEGER REFERENCES users(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS subscription_plan_history_subscription_id
    ON subscription_plan_history(subscription_id, changed_at DESC);

DO $$
DECLARE
    rec RECORD;
    sid INTEGER;
    free_id INTEGER;
    has_plan_id BOOLEAN;
BEGIN
    SELECT id INTO free_id FROM plans WHERE code = 'free';
    SELECT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'users' AND column_name = 'plan_id'
    ) INTO has_plan_id;

    -- Старые пользователи получают личную подписку со своим тарифом.
    IF has_plan_id THEN
        FOR rec IN
            SELECT users.id, users.username, users.plan_id
            FROM users
            JOIN roles ON roles.id = users.role_id
            WHERE roles.code <> 'admin' AND users.subscription_id IS NULL
        LOOP
            INSERT INTO subscriptions (title, plan_id, owner_id)
            VALUES (rec.username, COALESCE(rec.plan_id, free_id), rec.id)
            RETURNING id INTO sid;
            UPDATE users SET subscription_id = sid WHERE id = rec.id;
        END LOOP;
    END IF;

    -- Места по тарифу переходят от пользователей к их подпискам.
    IF to_regclass('user_repos') IS NOT NULL THEN
        INSERT INTO subscription_repos
            (subscription_id, project_key, repo_key, scanned_at)
        SELECT DISTINCT ON (u.subscription_id, ur.project_key)
               u.subscription_id, ur.project_key, lower(ur.repo_key), ur.scanned_at
        FROM user_repos ur
        JOIN users u ON u.id = ur.user_id
        JOIN projects p ON p.project_key = ur.project_key
        WHERE u.subscription_id IS NOT NULL
        ORDER BY u.subscription_id, ur.project_key, ur.scanned_at DESC
        ON CONFLICT (subscription_id, project_key) DO NOTHING;
    END IF;

    -- Выданные доступы переходят в подписки пользователей.
    IF to_regclass('repo_access') IS NOT NULL THEN
        INSERT INTO subscription_access
            (project_key, repo_key, subscription_id, granted_by, granted_at)
        SELECT DISTINCT ON (a.project_key, u.subscription_id)
               a.project_key, lower(a.repo_key), u.subscription_id,
               a.granted_by, a.granted_at
        FROM repo_access a
        JOIN users u ON u.id = a.user_id
        JOIN projects p ON p.project_key = a.project_key
        WHERE u.subscription_id IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM subscription_repos sr
              WHERE sr.subscription_id = u.subscription_id
                AND sr.project_key = a.project_key
          )
        ORDER BY a.project_key, u.subscription_id, a.granted_at DESC
        ON CONFLICT (project_key, subscription_id) DO NOTHING;
    END IF;

    -- История тарифов переходит к подпискам.
    IF to_regclass('user_plan_history') IS NOT NULL THEN
        INSERT INTO subscription_plan_history
            (subscription_id, plan_id, changed_at, changed_by)
        SELECT DISTINCT ON
               (u.subscription_id, h.plan_id, h.changed_at, h.changed_by)
               u.subscription_id, h.plan_id, h.changed_at, h.changed_by
        FROM user_plan_history h
        JOIN users u ON u.id = h.user_id
        WHERE u.subscription_id IS NOT NULL
        ORDER BY u.subscription_id, h.plan_id, h.changed_at, h.changed_by;
    END IF;
END $$;

-- Подписка без тарифа получает Free; у администратора подписки нет.
UPDATE subscriptions SET plan_id = (SELECT id FROM plans WHERE code = 'free')
WHERE plan_id IS NULL;

UPDATE users SET subscription_id = NULL
WHERE role_id = (SELECT id FROM roles WHERE code = 'admin')
  AND subscription_id IS NOT NULL;

-- Начальная запись истории для подписок, созданных раньше.
INSERT INTO subscription_plan_history (subscription_id, plan_id, changed_at)
SELECT s.id, s.plan_id, s.created_at
FROM subscriptions s
WHERE s.plan_id IS NOT NULL
  AND NOT EXISTS (
      SELECT 1 FROM subscription_plan_history h
      WHERE h.subscription_id = s.id
  );

-- Репозитории хранятся в нижнем регистре.
UPDATE subscription_repos SET repo_key = lower(repo_key)
WHERE repo_key <> lower(repo_key);
UPDATE subscription_access SET repo_key = lower(repo_key)
WHERE repo_key <> lower(repo_key);

-- Старые таблицы и столбец больше не нужны.
DROP TABLE IF EXISTS user_plan_history;
DROP TABLE IF EXISTS repo_access;
DROP TABLE IF EXISTS user_repos;
ALTER TABLE users DROP COLUMN IF EXISTS plan_id;

-- Тариф обязателен для подписки.
ALTER TABLE subscriptions ALTER COLUMN plan_id SET NOT NULL;

-- Итоговые ограничения целостности.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'audit_log'
          AND column_name = 'details'
          AND data_type <> 'jsonb'
    ) THEN
        ALTER TABLE audit_log ALTER COLUMN details TYPE JSONB
            USING NULLIF(details, '')::jsonb;
    END IF;
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'runs'
          AND column_name = 'snapshot'
          AND data_type <> 'jsonb'
    ) THEN
        ALTER TABLE runs ALTER COLUMN snapshot TYPE JSONB
            USING NULLIF(snapshot, '')::jsonb;
    END IF;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'subscription_repos_repo_key_lower'
    ) THEN
        ALTER TABLE subscription_repos
            ADD CONSTRAINT subscription_repos_repo_key_lower
            CHECK (repo_key = lower(repo_key));
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'subscription_access_repo_key_lower'
    ) THEN
        ALTER TABLE subscription_access
            ADD CONSTRAINT subscription_access_repo_key_lower
            CHECK (repo_key = lower(repo_key));
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'plans_max_repos_check'
    ) THEN
        ALTER TABLE plans
            ADD CONSTRAINT plans_max_repos_check CHECK (max_repos >= 0);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'plans_price_rub_check'
    ) THEN
        ALTER TABLE plans
            ADD CONSTRAINT plans_price_rub_check CHECK (price_rub >= 0);
    END IF;
END $$;
