-- Скрытый безлимитный тариф администраторов.
--   1) plans.admin_only — тариф виден и доступен только администраторам.
--   2) plans.unlimited — нет ограничения на число репозиториев.
--   3) Тариф «admin» создаётся автоматически. Личные компании, где есть
--      только администраторы, переводятся на него.

ALTER TABLE plans ADD COLUMN IF NOT EXISTS admin_only BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE plans ADD COLUMN IF NOT EXISTS unlimited BOOLEAN NOT NULL DEFAULT FALSE;

INSERT INTO plans (code, title, max_repos, price_rub, target_segment, admin_only, unlimited)
VALUES ('admin', 'Администратор', 0, 0, 'Без ограничений', TRUE, TRUE)
ON CONFLICT (code) DO UPDATE SET
    title = EXCLUDED.title,
    max_repos = EXCLUDED.max_repos,
    price_rub = EXCLUDED.price_rub,
    target_segment = EXCLUDED.target_segment,
    admin_only = TRUE,
    unlimited = TRUE;

WITH admin_plan AS (
    SELECT id FROM plans WHERE code = 'admin'
),
targets AS (
    SELECT c.id
    FROM companies c
    WHERE EXISTS (SELECT 1 FROM users u WHERE u.company_id = c.id)
      AND NOT EXISTS (
          SELECT 1 FROM users u
          JOIN roles r ON r.id = u.role_id
          WHERE u.company_id = c.id AND r.code <> 'admin'
      )
)
UPDATE companies c
SET plan_id = (SELECT id FROM admin_plan), updated_at = now()
FROM targets t
WHERE c.id = t.id
  AND c.plan_id <> (SELECT id FROM admin_plan);

INSERT INTO company_plan_history (company_id, plan_id, changed_by)
SELECT c.id, c.plan_id, NULL
FROM companies c
WHERE c.plan_id = (SELECT id FROM plans WHERE code = 'admin')
  AND NOT EXISTS (
      SELECT 1 FROM company_plan_history h
      JOIN plans p ON p.id = h.plan_id
      WHERE h.company_id = c.id AND p.code = 'admin'
  );
