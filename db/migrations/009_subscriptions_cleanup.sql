-- Нормализация схемы подписок.
-- Подписка связана с одним тарифом и многими пользователями. Владелец
-- подписки не нужен: он дублировал участника и создавал циклическую ссылку.

-- 1. Убираем владельца подписки (вместе с его внешним ключом и индексами).
ALTER TABLE subscriptions DROP COLUMN IF EXISTS owner_id;

-- 2. Убираем лишние проверки, добавленные прошлой версией миграции.
ALTER TABLE roles DROP CONSTRAINT IF EXISTS roles_code_check;
ALTER TABLE roles DROP CONSTRAINT IF EXISTS roles_title_check;
ALTER TABLE plans DROP CONSTRAINT IF EXISTS plans_code_check;
ALTER TABLE plans DROP CONSTRAINT IF EXISTS plans_title_check;
ALTER TABLE subscriptions DROP CONSTRAINT IF EXISTS subscriptions_title_check;
ALTER TABLE action_types DROP CONSTRAINT IF EXISTS action_types_code_check;
ALTER TABLE action_types DROP CONSTRAINT IF EXISTS action_types_title_check;

-- 3. Индекс истории тарифов под фильтр по подписке и сортировку по времени и id.
DROP INDEX IF EXISTS subscription_plan_history_subscription_id;
CREATE INDEX IF NOT EXISTS subscription_plan_history_subscription_id
    ON subscription_plan_history(subscription_id, changed_at DESC, id DESC);

-- 4. Сессия не может истечь раньше создания.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'sessions_expires_at_check'
    ) THEN
        ALTER TABLE sessions ADD CONSTRAINT sessions_expires_at_check
            CHECK (expires_at > created_at);
    END IF;
END $$;
