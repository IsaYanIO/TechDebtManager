-- Снимок метрик проверки хранится один раз — в файле
-- metrics_snapshot.json (project_files). Копия в runs.snapshot не нужна.

ALTER TABLE runs DROP COLUMN IF EXISTS snapshot;
