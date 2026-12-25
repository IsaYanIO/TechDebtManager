-- У компании есть название, а не техническое имя владельца.

ALTER TABLE companies RENAME COLUMN title TO name;

UPDATE companies SET name = 'Компания ' || id WHERE btrim(name) = '';

ALTER TABLE companies ADD CONSTRAINT companies_name_check
    CHECK (btrim(name) <> '');
