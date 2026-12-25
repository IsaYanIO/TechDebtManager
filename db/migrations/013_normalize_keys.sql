-- Нормализация ключей и связей:
--   1) У таблиц связей company_repos и company_access появляется свой id,
--      уникальность пар внешних ключей сохраняется.
--   2) project_files ссылается на проверку по runs(id), а не по текстовому
--      (project_id, run_id). Дубль project_id убран: он берётся через runs.
--   3) Пустые значения в plans.code и plans.title запрещены, у companies.name
--      убран пустой DEFAULT (CHECK уже требует непустое имя).

CREATE OR REPLACE FUNCTION pg_temp.ensure_link_table_id(table_name TEXT, pk_name TEXT, unique_name TEXT, unique_cols TEXT)
RETURNS VOID AS $$
DECLARE
    cur_pk TEXT;
BEGIN
    EXECUTE format('ALTER TABLE %I ADD COLUMN IF NOT EXISTS id SERIAL', table_name);
    SELECT conname INTO cur_pk
    FROM pg_constraint
    WHERE conrelid = table_name::regclass AND contype = 'p';
    IF cur_pk IS NOT NULL THEN
        EXECUTE format('ALTER TABLE %I DROP CONSTRAINT %I', table_name, cur_pk);
    END IF;
    EXECUTE format(
        'ALTER TABLE %I ADD CONSTRAINT %I PRIMARY KEY (id)', table_name, pk_name
    );
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = unique_name
    ) THEN
        EXECUTE format(
            'ALTER TABLE %I ADD CONSTRAINT %I UNIQUE (%s)',
            table_name, unique_name, unique_cols
        );
    END IF;
END $$ LANGUAGE plpgsql;

SELECT pg_temp.ensure_link_table_id(
    'company_repos', 'company_repos_pkey',
    'company_repos_company_project_key', 'company_id, project_id'
);
SELECT pg_temp.ensure_link_table_id(
    'company_access', 'company_access_pkey',
    'company_access_project_company_key', 'project_id, company_id'
);

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'project_files'
          AND column_name = 'project_id'
    ) THEN
        CREATE TABLE project_files_new (
            id BIGSERIAL PRIMARY KEY,
            run_id INTEGER NOT NULL
                REFERENCES runs(id) ON UPDATE CASCADE ON DELETE CASCADE,
            filename TEXT NOT NULL
                CONSTRAINT project_files_filename_check
                CHECK (filename ~ '^[A-Za-z0-9][A-Za-z0-9._-]*$'),
            content TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT project_files_run_filename_key
                UNIQUE (run_id, filename)
        );
        INSERT INTO project_files_new (run_id, filename, content, updated_at)
        SELECT r.id, f.filename, f.content, f.updated_at
        FROM project_files f
        JOIN runs r ON r.project_id = f.project_id AND r.run_id = f.run_id;
        DROP TABLE project_files;
        ALTER TABLE project_files_new RENAME TO project_files;
        ALTER TABLE project_files
            RENAME CONSTRAINT project_files_new_pkey TO project_files_pkey;
        ALTER SEQUENCE project_files_new_id_seq RENAME TO project_files_id_seq;
    END IF;
END $$;

-- Чистые имена ограничений, если таблица была пересобрана.
DO $$
DECLARE
    rec RECORD;
BEGIN
    FOR rec IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'project_files'::regclass
          AND conname LIKE 'project_files_new_%'
    LOOP
        EXECUTE format(
            'ALTER TABLE project_files RENAME CONSTRAINT %I TO %I',
            rec.conname, replace(rec.conname, 'project_files_new_', 'project_files_')
        );
    END LOOP;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'plans_code_check') THEN
        UPDATE plans SET code = 'plan-' || id WHERE btrim(code) = '';
        ALTER TABLE plans ADD CONSTRAINT plans_code_check
            CHECK (btrim(code) <> '');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'plans_title_check') THEN
        UPDATE plans SET title = code WHERE btrim(title) = '';
        ALTER TABLE plans ADD CONSTRAINT plans_title_check
            CHECK (btrim(title) <> '');
    END IF;
END $$;

ALTER TABLE companies ALTER COLUMN name DROP DEFAULT;
