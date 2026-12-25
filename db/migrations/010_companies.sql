-- Компания вместо подписки: явная связь «тариф — компания — пользователь».
--   1) plans 1 ── N companies: у компании один тариф (цена и лимиты — в plans).
--   2) companies 1 ── N users: в компании много сотрудников; компания
--      обязательна у каждого пользователя (включая администратора).
--   3) Места по тарифу, выданные доступы и история тарифов принадлежат
--      компании.

ALTER TABLE subscriptions RENAME TO companies;
ALTER SEQUENCE subscriptions_id_seq RENAME TO companies_id_seq;

ALTER TABLE users RENAME COLUMN subscription_id TO company_id;

ALTER TABLE subscription_repos RENAME TO company_repos;
ALTER TABLE company_repos RENAME COLUMN subscription_id TO company_id;

ALTER TABLE subscription_access RENAME TO company_access;
ALTER TABLE company_access RENAME COLUMN subscription_id TO company_id;

ALTER TABLE subscription_plan_history RENAME TO company_plan_history;
ALTER SEQUENCE subscription_plan_history_id_seq
    RENAME TO company_plan_history_id_seq;
ALTER TABLE company_plan_history RENAME COLUMN subscription_id TO company_id;

-- Имена ограничений и индексов приводим к новым именам таблиц и столбцов.
DO $$
DECLARE
    rec RECORD;
BEGIN
    FOR rec IN
        SELECT c.conrelid::regclass AS tbl, c.conname
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        WHERE t.relnamespace = current_schema()::regnamespace
          AND c.conname LIKE '%subscription%'
    LOOP
        EXECUTE format(
            'ALTER TABLE %s RENAME CONSTRAINT %I TO %I',
            rec.tbl,
            rec.conname,
            replace(replace(rec.conname, 'subscriptions', 'companies'), 'subscription', 'company')
        );
    END LOOP;

    FOR rec IN
        SELECT indexname
        FROM pg_indexes
        WHERE schemaname = current_schema()
          AND indexname LIKE '%subscription%'
    LOOP
        EXECUTE format(
            'ALTER INDEX %I RENAME TO %I',
            rec.indexname,
            replace(replace(rec.indexname, 'subscriptions', 'companies'), 'subscription', 'company')
        );
    END LOOP;
END $$;
