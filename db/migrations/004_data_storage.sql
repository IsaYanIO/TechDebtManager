-- Данные приложения хранятся в PostgreSQL: расписание проверок и файлы отчётов.

CREATE TABLE IF NOT EXISTS schedule_settings (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    interval_minutes INTEGER NOT NULL DEFAULT 60
        CHECK (interval_minutes BETWEEN 1 AND 10080),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO schedule_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS schedule_repos (
    id SERIAL PRIMARY KEY,
    repo_url TEXT NOT NULL UNIQUE,
    branch TEXT,
    git_token TEXT,
    interval_minutes INTEGER CHECK (interval_minutes BETWEEN 1 AND 10080),
    last_run TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Файлы отчётов проекта. run_id = '' — последняя проверка, иначе конкретный запуск.
CREATE TABLE IF NOT EXISTS project_files (
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    run_id TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL,
    content TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, run_id, filename)
);

CREATE INDEX IF NOT EXISTS project_files_project_id ON project_files(project_id);
