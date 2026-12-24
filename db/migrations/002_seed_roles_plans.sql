-- Роли и тарифы. Названия и лимиты можно менять: повторный запуск обновит их.
-- У администратора тарифа нет.

INSERT INTO roles (code, title) VALUES
    ('admin', 'Администратор'),
    ('user', 'Пользователь')
ON CONFLICT (code) DO UPDATE SET title = EXCLUDED.title;

INSERT INTO plans (code, title, max_repos, price_rub, target_segment) VALUES
    ('free', 'Free', 1, 0, 'Trial/open-source'),
    ('starter', 'Starter', 5, 9900, 'Команды 10-30 чел.'),
    ('growth', 'Growth', 20, 29900, 'Основной таргет 30-100 чел.')
ON CONFLICT (code) DO UPDATE SET
    title = EXCLUDED.title,
    max_repos = EXCLUDED.max_repos,
    price_rub = EXCLUDED.price_rub,
    target_segment = EXCLUDED.target_segment;
