-- Оптимизация схемы и целостности данных после нормализации (005).

-- 1. Неиспользуемый столбец: место по тарифу важно только парой
--    (подписка, проект).
ALTER TABLE subscription_repos DROP COLUMN IF EXISTS scanned_at;

-- 2. Чистые имена ограничений и индексов после пересборки таблиц в 005.
DO $$
DECLARE
    rec RECORD;
BEGIN
    FOR rec IN
        SELECT conname, conrelid::regclass AS tbl
        FROM pg_constraint
        WHERE connamespace = 'public'::regnamespace
          AND conname LIKE '%\_new\_%' ESCAPE '\'
    LOOP
        EXECUTE format(
            'ALTER TABLE %s RENAME CONSTRAINT %I TO %I',
            rec.tbl, rec.conname, replace(rec.conname, '_new_', '_')
        );
    END LOOP;
END $$;

-- 3. Дублирующиеся индексы: уникальность token_hash и project_id уже
--    обеспечены первичными ключами.
DROP INDEX IF EXISTS sessions_token_hash_key;
DROP INDEX IF EXISTS project_files_project_id;

-- 4. Индексы под реальные запросы.
DROP INDEX IF EXISTS runs_project_scanned_at;
CREATE INDEX IF NOT EXISTS runs_project_scanned_at
    ON runs(project_id, scanned_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS projects_hidden_partial
    ON projects(project_key) WHERE hidden;

-- 5. Целостность и обязательность данных.
UPDATE runs SET scanned_at = created_at WHERE scanned_at IS NULL;
ALTER TABLE runs ALTER COLUMN scanned_at SET NOT NULL;

UPDATE subscription_plan_history h
SET plan_id = s.plan_id
FROM subscriptions s
WHERE s.id = h.subscription_id AND h.plan_id IS NULL;
ALTER TABLE subscription_plan_history ALTER COLUMN plan_id SET NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'project_files_filename_check'
    ) THEN
        ALTER TABLE project_files ADD CONSTRAINT project_files_filename_check
            CHECK (filename ~ '^[A-Za-z0-9][A-Za-z0-9._-]*$');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'project_files_run_id_check'
    ) THEN
        ALTER TABLE project_files ADD CONSTRAINT project_files_run_id_check
            CHECK (run_id <> '');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'projects_project_key_check'
    ) THEN
        ALTER TABLE projects ADD CONSTRAINT projects_project_key_check
            CHECK (project_key <> '');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'runs_run_id_check'
    ) THEN
        ALTER TABLE runs ADD CONSTRAINT runs_run_id_check
            CHECK (run_id <> '');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'runs_counts_check'
    ) THEN
        ALTER TABLE runs ADD CONSTRAINT runs_counts_check
            CHECK (
                (duration_seconds IS NULL OR duration_seconds >= 0)
                AND (issues IS NULL OR issues >= 0)
            );
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'runs_snapshot_check'
    ) THEN
        ALTER TABLE runs ADD CONSTRAINT runs_snapshot_check
            CHECK (snapshot IS NULL OR jsonb_typeof(snapshot) = 'object');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'users_username_check'
    ) THEN
        ALTER TABLE users ADD CONSTRAINT users_username_check
            CHECK (username <> '');
    END IF;
END $$;

-- 6. Подписки без участников (остались после удаления пользователей).
DELETE FROM subscriptions s
WHERE NOT EXISTS (
    SELECT 1 FROM users u WHERE u.subscription_id = s.id
);
