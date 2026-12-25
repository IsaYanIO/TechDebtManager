-- Нормализация связей «тариф — подписка — пользователь».
--   1) Подписка обязательна у каждого пользователя (включая администратора).
--      У администратора личная подписка на Free, но тариф ему не назначается.
--   2) У подписки ровно один тариф (plan_id NOT NULL, FK ON DELETE RESTRICT).
--   3) У подписки один владелец; один пользователь владеет одной подпиской.
--   4) Подписки без пользователей удаляются, связь users.subscription_id
--      становится обязательной (NOT NULL) и запрещает удаление подписки
--      с участниками (ON DELETE RESTRICT).

DO $$
DECLARE
    rec RECORD;
    sid INTEGER;
    free_id INTEGER;
BEGIN
    SELECT id INTO free_id FROM plans WHERE code = 'free';

    -- 1. Пользователи без подписки получают личную подписку на Free.
    FOR rec IN
        SELECT id, username FROM users WHERE subscription_id IS NULL ORDER BY id
    LOOP
        INSERT INTO subscriptions (title, plan_id, owner_id)
        VALUES (rec.username, free_id, rec.id)
        RETURNING id INTO sid;
        UPDATE users SET subscription_id = sid WHERE id = rec.id;
        INSERT INTO subscription_plan_history (subscription_id, plan_id)
        VALUES (sid, free_id);
    END LOOP;
END $$;

-- 2. Подписки без пользователей не нужны.
DELETE FROM subscriptions s
WHERE NOT EXISTS (
    SELECT 1 FROM users u WHERE u.subscription_id = s.id
);

-- 3. История тарифа для подписок, у которых её нет.
INSERT INTO subscription_plan_history (subscription_id, plan_id, changed_at)
SELECT s.id, s.plan_id, s.created_at
FROM subscriptions s
WHERE NOT EXISTS (
    SELECT 1 FROM subscription_plan_history h
    WHERE h.subscription_id = s.id
);

-- 4. Владелец подписки — один пользователь, и он состоит в этой подписке.
UPDATE subscriptions s
SET owner_id = (
    SELECT u.id FROM users u
    WHERE u.subscription_id = s.id
    ORDER BY u.id LIMIT 1
)
WHERE s.owner_id IS NULL
   OR NOT EXISTS (
       SELECT 1 FROM users u
       WHERE u.id = s.owner_id AND u.subscription_id = s.id
   );

CREATE UNIQUE INDEX IF NOT EXISTS subscriptions_owner_id_key
    ON subscriptions(owner_id) WHERE owner_id IS NOT NULL;

-- 5. Обязательная подписка у пользователя и запрет удаления подписки
--    с участниками.
ALTER TABLE users DROP CONSTRAINT IF EXISTS users_subscription_id_fkey;
ALTER TABLE users
    ADD CONSTRAINT users_subscription_id_fkey
    FOREIGN KEY (subscription_id)
    REFERENCES subscriptions(id)
    ON DELETE RESTRICT;
ALTER TABLE users ALTER COLUMN subscription_id SET NOT NULL;

-- 6. Тариф у подписки уже обязателен и защищён от удаления (NOT NULL,
--    ON DELETE RESTRICT из 001/003); проверяем и восстанавливаем при необходимости.
UPDATE subscriptions SET plan_id = (SELECT id FROM plans WHERE code = 'free')
WHERE plan_id IS NULL;

ALTER TABLE subscriptions DROP CONSTRAINT IF EXISTS subscriptions_plan_id_fkey;
ALTER TABLE subscriptions
    ADD CONSTRAINT subscriptions_plan_id_fkey
    FOREIGN KEY (plan_id)
    REFERENCES plans(id)
    ON DELETE RESTRICT;
ALTER TABLE subscriptions ALTER COLUMN plan_id SET NOT NULL;
