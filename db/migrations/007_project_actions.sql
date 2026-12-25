-- История действий с репозиториями.
--   1) action_types — справочник действий: код и понятное название.
--   2) project_actions — события репозитория: кто (ссылка на users + снимок
--      имени, чтобы история осталась после удаления пользователя), что
--      (ссылка на action_types), когда и подробности в JSONB.

CREATE TABLE IF NOT EXISTS action_types (
    id SERIAL PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL
);

INSERT INTO action_types (code, title) VALUES
    ('repo.scan', 'Проверка репозитория'),
    ('repo.access_grant', 'Выдан доступ к репозиторию'),
    ('repo.access_revoke', 'Отозван доступ к репозиторию')
ON CONFLICT (code) DO NOTHING;

CREATE TABLE IF NOT EXISTS project_actions (
    id BIGSERIAL PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    action_id INTEGER NOT NULL REFERENCES action_types(id) ON DELETE RESTRICT,
    actor_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    actor_name TEXT,
    details JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT project_actions_details_check
        CHECK (details IS NULL OR jsonb_typeof(details) = 'object')
);

CREATE INDEX IF NOT EXISTS project_actions_project_created_at
    ON project_actions(project_id, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS project_actions_actor_id
    ON project_actions(actor_id);
CREATE INDEX IF NOT EXISTS project_actions_action_id
    ON project_actions(action_id);

-- Перенос прошлых проверок: каждая проверка — событие «Проверка репозитория».
INSERT INTO project_actions (project_id, action_id, actor_name, details, created_at)
SELECT r.project_id,
       at.id,
       'Система',
       jsonb_build_object(
           'run', r.run_id,
           'branch', p.branch,
           'issues', r.issues,
           'duration_seconds', r.duration_seconds,
           'sla_met', r.sla_met
       ),
       r.scanned_at
FROM runs r
JOIN projects p ON p.id = r.project_id
JOIN action_types at ON at.code = 'repo.scan'
WHERE NOT EXISTS (
    SELECT 1 FROM project_actions pa
    WHERE pa.project_id = r.project_id
      AND pa.action_id = at.id
      AND pa.details->>'run' = r.run_id
);

-- Перенос выдач и отзывов доступа из audit_log.
INSERT INTO project_actions
    (project_id, action_id, actor_id, actor_name, details, created_at)
SELECT p.id, at.id, a.actor_id, a.actor_name, a.details, a.created_at
FROM audit_log a
JOIN action_types at ON at.code = a.action
JOIN projects p ON p.project_key = a.target_id
WHERE a.target_type = 'project'
  AND a.action IN ('repo.access_grant', 'repo.access_revoke')
  AND NOT EXISTS (
      SELECT 1 FROM project_actions pa
      WHERE pa.project_id = p.id
        AND pa.action_id = at.id
        AND pa.created_at = a.created_at
        AND pa.actor_id IS NOT DISTINCT FROM a.actor_id
        AND pa.details IS NOT DISTINCT FROM a.details
  );
