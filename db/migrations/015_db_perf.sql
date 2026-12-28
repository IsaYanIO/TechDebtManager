-- Оптимизация запросов после 014.
--   1) Журнал аудита читается как ORDER BY created_at DESC, id DESC LIMIT N.
--      Индекс по паре (created_at, id) убирает досортировку.
--   2) Индексы под внешние ключи: удаление пользователя (SET NULL в
--      audit_log, company_plan_history, company_access) и проверка удаления
--      тарифа (company_plan_history.plan_id) больше не читают всю таблицу.
--   3) Статистика планировщика для всех таблиц.

DROP INDEX IF EXISTS audit_log_created_at;
CREATE INDEX IF NOT EXISTS audit_log_created_at_id
    ON audit_log (created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS audit_log_actor_id
    ON audit_log (actor_id);
CREATE INDEX IF NOT EXISTS company_plan_history_changed_by
    ON company_plan_history (changed_by);
CREATE INDEX IF NOT EXISTS company_plan_history_plan_id
    ON company_plan_history (plan_id);
CREATE INDEX IF NOT EXISTS company_access_granted_by
    ON company_access (granted_by);

ANALYZE;
