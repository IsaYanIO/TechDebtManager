-- Нормализация схемы:
--   1) projects хранит только описание проекта, итоги проверки — в runs;
--   2) файлы отчётов принадлежат только конкретной проверке (FK на runs);
--   3) места по тарифу и выданные доступы ссылаются на projects(id),
--      repo_key не дублируется (берётся из projects.repo).

-- 1. Итог проверки по SLA хранится в runs.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS sla_met BOOLEAN;

UPDATE runs r
SET sla_met = p.sla_met
FROM projects p
WHERE p.id = r.project_id
  AND r.sla_met IS NULL
  AND p.sla_met IS NOT NULL
  AND r.id = (
      SELECT r2.id FROM runs r2
      WHERE r2.project_id = p.id
      ORDER BY r2.scanned_at DESC NULLS LAST, r2.id DESC
      LIMIT 1
  );

-- 2. Убираем дубль «последних» файлов: последние файлы = файлы свежего запуска.
--    Если у старого проекта не было запусков, создаём для его файлов запуск.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'projects' AND column_name = 'last_run'
    ) THEN
        INSERT INTO runs (project_id, run_id, scanned_at, duration_seconds, issues, sla_met)
        SELECT p.id,
               COALESCE(NULLIF(p.last_run, ''), 'legacy'),
               p.scanned_at, p.duration_seconds, p.issues, p.sla_met
        FROM projects p
        WHERE EXISTS (
            SELECT 1 FROM project_files f
            WHERE f.project_id = p.id AND f.run_id = ''
        )
          AND NOT EXISTS (
            SELECT 1 FROM runs r WHERE r.project_id = p.id
          )
        ON CONFLICT (project_id, run_id) DO NOTHING;

        UPDATE project_files f
        SET run_id = COALESCE(NULLIF(p.last_run, ''), 'legacy')
        FROM projects p
        WHERE p.id = f.project_id AND f.run_id = ''
          AND NOT EXISTS (
              SELECT 1 FROM project_files dup
              WHERE dup.project_id = f.project_id
                AND dup.run_id = COALESCE(NULLIF(p.last_run, ''), 'legacy')
                AND dup.filename = f.filename
          );
    END IF;
END $$;

DELETE FROM project_files f
WHERE f.run_id = ''
  AND EXISTS (SELECT 1 FROM runs r WHERE r.project_id = f.project_id);

DELETE FROM project_files f
WHERE f.run_id = ''
  AND NOT EXISTS (
      SELECT 1 FROM runs r
      WHERE r.project_id = f.project_id AND r.run_id = f.run_id
  );

ALTER TABLE project_files ALTER COLUMN run_id DROP DEFAULT;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'project_files_run_fkey'
    ) THEN
        ALTER TABLE project_files
            ADD CONSTRAINT project_files_run_fkey
            FOREIGN KEY (project_id, run_id)
            REFERENCES runs(project_id, run_id)
            ON DELETE CASCADE ON UPDATE CASCADE;
    END IF;
END $$;

-- 3. projects — только описание проекта.
ALTER TABLE projects
    DROP COLUMN IF EXISTS directory,
    DROP COLUMN IF EXISTS last_run,
    DROP COLUMN IF EXISTS scanned_at,
    DROP COLUMN IF EXISTS duration_seconds,
    DROP COLUMN IF EXISTS sla_met,
    DROP COLUMN IF EXISTS issues;

CREATE INDEX IF NOT EXISTS projects_repo_lower ON projects(lower(repo));

-- 4. Места по тарифу и доступы — через projects(id), без копии repo_key.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'subscription_repos' AND column_name = 'project_key'
    ) THEN
        CREATE TABLE subscription_repos_new (
            subscription_id INTEGER NOT NULL
                REFERENCES subscriptions(id) ON DELETE CASCADE,
            project_id INTEGER NOT NULL
                REFERENCES projects(id) ON DELETE CASCADE,
            scanned_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (subscription_id, project_id)
        );
        INSERT INTO subscription_repos_new (subscription_id, project_id, scanned_at)
        SELECT sr.subscription_id, p.id, sr.scanned_at
        FROM subscription_repos sr
        JOIN projects p ON p.project_key = sr.project_key;
        DROP TABLE subscription_repos;
        ALTER TABLE subscription_repos_new RENAME TO subscription_repos;
    END IF;

    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'subscription_access' AND column_name = 'project_key'
    ) THEN
        CREATE TABLE subscription_access_new (
            project_id INTEGER NOT NULL
                REFERENCES projects(id) ON DELETE CASCADE,
            subscription_id INTEGER NOT NULL
                REFERENCES subscriptions(id) ON DELETE CASCADE,
            granted_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            granted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (project_id, subscription_id)
        );
        INSERT INTO subscription_access_new
            (project_id, subscription_id, granted_by, granted_at)
        SELECT p.id, sa.subscription_id, sa.granted_by, sa.granted_at
        FROM subscription_access sa
        JOIN projects p ON p.project_key = sa.project_key;
        DROP TABLE subscription_access;
        ALTER TABLE subscription_access_new RENAME TO subscription_access;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS subscription_repos_project_id
    ON subscription_repos(project_id);
CREATE INDEX IF NOT EXISTS subscription_access_subscription_id
    ON subscription_access(subscription_id);
