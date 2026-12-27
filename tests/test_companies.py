"""Проверка связей «тариф — компания — пользователь» в PostgreSQL.

Запуск в контейнере API:
    docker compose exec -T api python -m unittest discover -s tests -v
"""

import unittest
import uuid

import auth


def _name(prefix):
    return f"test_{prefix}_{uuid.uuid4().hex[:8]}"


class CompaniesTest(unittest.TestCase):
    def setUp(self):
        self.created_users = []

    def tearDown(self):
        for user_id in reversed(self.created_users):
            with auth.connect() as db:
                exists = db.execute(
                    "SELECT 1 FROM users WHERE id = %s", (user_id,)
                ).fetchone()
            if exists:
                auth.delete_user(user_id)

    def _create_user(self, prefix, role="user", plan=None):
        username = _name(prefix)
        user = auth.create_user(username, "secret123", role=role, plan=plan)
        self.created_users.append(user["id"])
        return user

    def _scalar(self, sql, params=()):
        with auth.connect() as db:
            return db.execute(sql, params).fetchone()["n"]

    # --- Структура и данные ---

    def test_three_plans(self):
        plans = auth.list_plans()
        self.assertEqual(
            sorted(item["code"] for item in plans),
            ["free", "growth", "starter"],
        )
        limits = {item["code"]: item["max_repos"] for item in plans}
        self.assertEqual(limits, {"free": 1, "starter": 5, "growth": 20})
        self.assertTrue(all(not item["admin_only"] for item in plans))

        all_plans = auth.list_plans(include_admin=True)
        admin_plan = next(item for item in all_plans if item["code"] == "admin")
        self.assertTrue(admin_plan["admin_only"])
        self.assertTrue(admin_plan["unlimited"])

    def test_schema_constraints(self):
        with auth.connect() as db:
            user_col = db.execute(
                "SELECT is_nullable FROM information_schema.columns"
                " WHERE table_schema = current_schema()"
                " AND table_name = 'users' AND column_name = 'company_id'"
            ).fetchone()
            plan_col = db.execute(
                "SELECT is_nullable FROM information_schema.columns"
                " WHERE table_schema = current_schema()"
                " AND table_name = 'companies' AND column_name = 'plan_id'"
            ).fetchone()
            user_fk = db.execute(
                "SELECT confdeltype FROM pg_constraint"
                " WHERE conname = 'users_company_id_fkey'"
            ).fetchone()
            plan_fk = db.execute(
                "SELECT confdeltype FROM pg_constraint"
                " WHERE conname = 'companies_plan_id_fkey'"
            ).fetchone()

        self.assertEqual(user_col["is_nullable"], "NO")
        self.assertEqual(plan_col["is_nullable"], "NO")
        # r = ON DELETE RESTRICT
        self.assertEqual(user_fk["confdeltype"], "r")
        self.assertEqual(plan_fk["confdeltype"], "r")

    def test_no_orphans_and_links(self):
        self.assertEqual(
            self._scalar(
                "SELECT count(*) AS n FROM users WHERE company_id IS NULL"
            ),
            0,
        )
        self.assertEqual(
            self._scalar(
                "SELECT count(*) AS n FROM companies s"
                " WHERE NOT EXISTS ("
                "   SELECT 1 FROM users u WHERE u.company_id = s.id)"
            ),
            0,
        )
        self.assertEqual(
            self._scalar(
                "SELECT count(*) AS n FROM companies s"
                " WHERE s.plan_id IS NULL"
            ),
            0,
        )
    def test_admin_has_hidden_unlimited_plan(self):
        with auth.connect() as db:
            admin = db.execute(
                "SELECT u.id, u.company_id, p.code AS plan_code"
                " FROM users u JOIN roles r ON r.id = u.role_id"
                " JOIN companies s ON s.id = u.company_id"
                " JOIN plans p ON p.id = s.plan_id"
                " WHERE r.code = 'admin' ORDER BY u.id LIMIT 1"
            ).fetchone()
        self.assertIsNotNone(admin)
        self.assertIsNotNone(admin["company_id"])
        self.assertEqual(admin["plan_code"], "admin")

        info = auth.get_user(admin["id"])
        self.assertEqual(info["plan"]["code"], "admin")
        self.assertTrue(info["plan"]["unlimited"])
        listed = next(
            item for item in auth.list_users() if item["id"] == admin["id"]
        )
        self.assertEqual(listed["plan"]["code"], "admin")
        visible = [item["code"] for item in auth.list_plans()]
        self.assertNotIn("admin", visible)

    # --- Создание, смена тарифа, общие компании ---

    def test_create_user_creates_company_with_plan(self):
        user = self._create_user("starter", plan="starter")
        with auth.connect() as db:
            sub = db.execute(
                "SELECT s.id, s.name, p.code AS plan_code"
                " FROM users u"
                " JOIN companies s ON s.id = u.company_id"
                " JOIN plans p ON p.id = s.plan_id"
                " WHERE u.id = %s",
                (user["id"],),
            ).fetchone()
            history = db.execute(
                "SELECT p.code AS plan_code FROM company_plan_history h"
                " JOIN plans p ON p.id = h.plan_id"
                " WHERE h.company_id = %s ORDER BY h.id DESC LIMIT 1",
                (sub["id"],),
            ).fetchone()
        self.assertEqual(sub["plan_code"], "starter")
        self.assertEqual(sub["name"], user["username"])
        self.assertEqual(history["plan_code"], "starter")
        self.assertEqual(user["plan"]["code"], "starter")

    def test_admin_create_gets_admin_plan(self):
        user = self._create_user("admin", role="admin")
        self.assertEqual(user["plan"]["code"], "admin")
        self.assertTrue(user["plan"]["unlimited"])
        self.assertTrue(user["plan"]["admin_only"])
        with auth.connect() as db:
            sub = db.execute(
                "SELECT s.id, p.code AS plan_code"
                " FROM users u"
                " JOIN companies s ON s.id = u.company_id"
                " JOIN plans p ON p.id = s.plan_id"
                " WHERE u.id = %s",
                (user["id"],),
            ).fetchone()
        self.assertIsNotNone(sub)
        self.assertEqual(sub["plan_code"], "admin")

    def test_plan_change_updates_company_and_history(self):
        user = self._create_user("plan", plan="free")
        auth.update_user_plan(user["id"], "growth")
        with auth.connect() as db:
            plan_code = db.execute(
                "SELECT p.code AS plan_code FROM users u"
                " JOIN companies s ON s.id = u.company_id"
                " JOIN plans p ON p.id = s.plan_id"
                " WHERE u.id = %s",
                (user["id"],),
            ).fetchone()["plan_code"]
        self.assertEqual(plan_code, "growth")
        latest = auth.list_plan_history(user["id"])[0]
        self.assertEqual(latest["plan"], "growth")

    def test_many_users_share_one_company(self):
        owner = self._create_user("owner", plan="starter")
        member = self._create_user("member", plan="free")
        with auth.connect() as db:
            shared_id = db.execute(
                "SELECT company_id FROM users WHERE id = %s",
                (owner["id"],),
            ).fetchone()["company_id"]
            old_id = db.execute(
                "SELECT company_id FROM users WHERE id = %s",
                (member["id"],),
            ).fetchone()["company_id"]
            db.execute(
                "UPDATE users SET company_id = %s WHERE id = %s",
                (shared_id, member["id"]),
            )
            db.execute("DELETE FROM companies WHERE id = %s", (old_id,))
        self.assertEqual(
            self._scalar(
                "SELECT count(*) AS n FROM users WHERE company_id = %s",
                (shared_id,),
            ),
            2,
        )

        # Администратор получает свою компанию с тарифом «admin».
        auth.update_user_role(member["id"], "admin")
        admin_info = auth.get_user(member["id"])
        self.assertEqual(admin_info["plan"]["code"], "admin")
        self.assertTrue(admin_info["plan"]["unlimited"])
        with auth.connect() as db:
            after = db.execute(
                "SELECT company_id FROM users WHERE id = %s",
                (member["id"],),
            ).fetchone()["company_id"]
        self.assertNotEqual(after, shared_id)

        # Бывший администратор уходит из админ-компании на Free.
        auth.update_user_role(member["id"], "user")
        self.assertEqual(auth.get_user(member["id"])["plan"]["code"], "free")
        with auth.connect() as db:
            after = db.execute(
                "SELECT company_id FROM users WHERE id = %s",
                (member["id"],),
            ).fetchone()["company_id"]
        self.assertNotEqual(after, shared_id)

        # Удаление участника не удаляет общую компанию.
        auth.delete_user(member["id"])
        self.created_users.remove(member["id"])
        self.assertEqual(
            self._scalar(
                "SELECT count(*) AS n FROM companies WHERE id = %s",
                (shared_id,),
            ),
            1,
        )
        self.assertEqual(
            self._scalar(
                "SELECT count(*) AS n FROM users WHERE id = %s",
                (owner["id"],),
            ),
            1,
        )

    def test_new_company_name_and_existing_company_choice(self):
        first = auth.create_user(
            _name("acme1"), "secret123", plan="starter", company_name="Acme"
        )
        self.created_users.append(first["id"])
        company_id = first["company"]["id"]
        second = auth.create_user(
            _name("acme2"), "secret123", company_id=company_id
        )
        self.created_users.append(second["id"])
        self.assertEqual(second["company"], {"id": company_id, "name": "Acme"})
        self.assertEqual(second["plan"]["code"], "starter")
        listed = {
            item["username"]: item for item in auth.list_users()
        }
        self.assertEqual(listed[second["username"]]["company"]["name"], "Acme")
        companies = {item["id"]: item for item in auth.list_companies()}
        self.assertEqual(companies[company_id]["name"], "Acme")
        self.assertEqual(companies[company_id]["users_count"], 2)

    # --- Ограничения БД ---

    def test_db_rejects_invalid_links(self):
        user = self._create_user("db", plan="free")
        with auth.connect() as db:
            sub_id = db.execute(
                "SELECT company_id FROM users WHERE id = %s",
                (user["id"],),
            ).fetchone()["company_id"]

        # Пользователь без компании запрещён.
        with auth.connect() as db:
            with self.assertRaises(Exception):
                db.execute(
                    "INSERT INTO users"
                    " (username, password_hash, role_id, company_id)"
                    " SELECT %s, 'x', r.id, NULL FROM roles r"
                    " WHERE r.code = 'user'",
                    (_name("null"),),
                )
            db.rollback()

        # Подписку с участниками удалить нельзя.
        with auth.connect() as db:
            with self.assertRaises(Exception):
                db.execute("DELETE FROM companies WHERE id = %s", (sub_id,))
            db.rollback()

        # Компания без тарифа запрещена.
        with auth.connect() as db:
            with self.assertRaises(Exception):
                db.execute(
                    "INSERT INTO companies (name, plan_id)"
                    " VALUES ('x', NULL)"
                )
            db.rollback()

        # Тариф, занятый компанией, удалить нельзя.
        with auth.connect() as db:
            plan_id = db.execute(
                "SELECT plan_id FROM companies WHERE id = %s", (sub_id,)
            ).fetchone()["plan_id"]
            with self.assertRaises(Exception):
                db.execute("DELETE FROM plans WHERE id = %s", (plan_id,))
            db.rollback()

    def test_admin_scan_does_not_take_plan_seat(self):
        project_key = f"test-project-{uuid.uuid4().hex[:8]}"
        repo = f"test/repo-{uuid.uuid4().hex[:8]}"
        with auth.connect() as db:
            admin = db.execute(
                "SELECT u.id, u.company_id FROM users u"
                " JOIN roles r ON r.id = u.role_id"
                " WHERE r.code = 'admin' ORDER BY u.id LIMIT 1"
            ).fetchone()
            db.execute(
                "INSERT INTO projects (project_key, repo) VALUES (%s, %s)",
                (project_key, repo),
            )
        try:
            auth.record_user_repo(admin["id"], repo, project_key)
            self.assertEqual(
                self._scalar(
                    "SELECT count(*) AS n FROM company_repos"
                    " WHERE company_id = %s AND project_id ="
                    " (SELECT id FROM projects WHERE project_key = %s)",
                    (admin["company_id"], project_key),
                ),
                0,
            )
        finally:
            with auth.connect() as db:
                db.execute(
                    "DELETE FROM projects WHERE project_key = %s", (project_key,)
                )

    def test_deleting_last_user_removes_personal_company(self):
        user = self._create_user("last", plan="free")
        with auth.connect() as db:
            sub_id = db.execute(
                "SELECT company_id FROM users WHERE id = %s",
                (user["id"],),
            ).fetchone()["company_id"]
        auth.delete_user(user["id"])
        self.created_users.remove(user["id"])
        self.assertEqual(
            self._scalar(
                "SELECT count(*) AS n FROM companies WHERE id = %s",
                (sub_id,),
            ),
            0,
        )

    def test_admin_plan_only_for_admins(self):
        admin = self._create_user("adm_only", role="admin")
        regular = self._create_user("reg_only", plan="starter")

        # Обычному пользователю админ-тариф не назначить.
        with self.assertRaises(ValueError):
            auth.update_user_plan(regular["id"], "admin")
        with self.assertRaises(ValueError):
            auth.create_user(_name("bad"), "secret123", role="user", plan="admin")
        with self.assertRaises(ValueError):
            auth.create_company(_name("badcomp"), "admin")
        company = auth.create_company(_name("comp_admin"), "starter")
        company_id = company["id"]
        try:
            with self.assertRaises(ValueError):
                auth.update_company(company_id, plan="admin")
            # В компанию администратора нельзя добавить обычного пользователя.
            with self.assertRaises(ValueError):
                auth.create_user(
                    _name("join"), "secret123", role="user",
                    company_id=admin["company"]["id"],
                )
            # Администратору нельзя назначить обычную компанию.
            with self.assertRaises(ValueError):
                auth.create_user(
                    _name("join"), "secret123", role="admin",
                    company_id=company_id,
                )
        finally:
            with auth.connect() as db:
                db.execute(
                    "DELETE FROM companies WHERE id = %s AND NOT EXISTS ("
                    " SELECT 1 FROM users u WHERE u.company_id = companies.id)",
                    (company_id,),
                )

        # Админ-тариф нельзя изменить или удалить.
        with self.assertRaises(ValueError):
            auth.update_plan("admin", "X", 1, 0, "")
        with self.assertRaises(ValueError):
            auth.delete_plan("admin")

        # Смена роли на администратора и обратно сама меняет тариф.
        auth.update_user_role(regular["id"], "admin")
        self.assertEqual(auth.get_user(regular["id"])["plan"]["code"], "admin")
        auth.update_user_role(regular["id"], "user")
        self.assertEqual(auth.get_user(regular["id"])["plan"]["code"], "free")

        # Администратору тариф автоматический: менять его нельзя.
        self.assertIsNone(auth.update_user_plan(admin["id"], "starter"))

    def test_admin_manages_companies(self):
        name = _name("comp")
        company = auth.create_company(name, "starter")
        company_id = company["id"]
        try:
            self.assertEqual(company["name"], name)
            self.assertEqual(company["plan_code"], "starter")
            updated = auth.update_company(company_id, "Renamed", "growth")
            self.assertEqual(updated["name"], "Renamed")
            self.assertEqual(updated["plan_code"], "growth")
            renamed = auth.update_company(company_id, "OnlyName")
            self.assertEqual(renamed["name"], "OnlyName")
            self.assertEqual(renamed["plan_code"], "growth")
            with self.assertRaises(ValueError):
                auth.update_company(company_id, "X", "missing")
            with self.assertRaises(ValueError):
                auth.update_company(999999999, "X")
            with self.assertRaises(ValueError):
                auth.create_company("  ", "free")
        finally:
            with auth.connect() as db:
                db.execute("DELETE FROM companies WHERE id = %s", (company_id,))

    # --- Нормализация ключей и связей ---

    def test_normalized_ids_and_links(self):
        with auth.connect() as db:
            for table in ("company_repos", "company_access", "project_files"):
                pk = db.execute(
                    "SELECT pg_get_constraintdef(oid) AS def FROM pg_constraint"
                    " WHERE conrelid = %s::regclass AND contype = 'p'",
                    (table,),
                ).fetchone()
                self.assertEqual(pk["def"], "PRIMARY KEY (id)")

            fk = db.execute(
                "SELECT pg_get_constraintdef(oid) AS def FROM pg_constraint"
                " WHERE conrelid = 'project_files'::regclass"
                " AND contype = 'f'"
            ).fetchone()
            self.assertIn("FOREIGN KEY (run_id) REFERENCES runs(id)", fk["def"])
            self.assertIn("ON DELETE CASCADE", fk["def"])

            old_col = db.execute(
                "SELECT 1 FROM information_schema.columns"
                " WHERE table_schema = current_schema()"
                " AND table_name = 'project_files' AND column_name = 'project_id'"
            ).fetchone()
            self.assertIsNone(old_col)

            for name, definition in (
                ("company_repos_company_project_key", "UNIQUE (company_id, project_id)"),
                ("company_access_project_company_key", "UNIQUE (project_id, company_id)"),
                ("project_files_run_filename_key", "UNIQUE (run_id, filename)"),
            ):
                uniq = db.execute(
                    "SELECT pg_get_constraintdef(oid) AS def FROM pg_constraint"
                    " WHERE conname = %s",
                    (name,),
                ).fetchone()
                self.assertEqual(uniq["def"], definition)

    def test_project_files_linked_by_run_and_ids(self):
        project_key = f"test-files-{uuid.uuid4().hex[:8]}"
        with auth.connect() as db:
            project_id = db.execute(
                "INSERT INTO projects (project_key, repo) VALUES (%s, %s)"
                " RETURNING id",
                (project_key, f"test/files-{uuid.uuid4().hex[:8]}"),
            ).fetchone()["id"]
            db.execute(
                "INSERT INTO runs (project_id, run_id, scanned_at)"
                " VALUES (%s, 'run-1', now())",
                (project_id,),
            )
        try:
            auth.save_project_files(project_key, "run-1", {"roadmap.json": "{}"})
            self.assertEqual(
                auth.get_project_file(project_key, "roadmap.json", "run-1"), "{}"
            )
            self.assertEqual(
                auth.get_project_file(project_key, "roadmap.json"), "{}"
            )
            self.assertEqual(auth.project_file_names(project_key), {"roadmap.json"})
            self.assertIn(
                "roadmap.json",
                auth.list_project_file_names().get(project_key, set()),
            )
            auth.save_project_file(project_key, "metrics_snapshot.json", '{"a": 1}')
            self.assertEqual(
                auth.project_file_names(project_key),
                {"roadmap.json", "metrics_snapshot.json"},
            )

            with auth.connect() as db:
                rows = db.execute(
                    "SELECT f.id, r.run_id FROM project_files f"
                    " JOIN runs r ON r.id = f.run_id"
                    " JOIN projects p ON p.id = r.project_id"
                    " WHERE p.project_key = %s ORDER BY f.id",
                    (project_key,),
                ).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(row["id"] for row in rows))
            self.assertTrue(all(row["run_id"] == "run-1" for row in rows))
            file_ids = [row["id"] for row in rows]

            # Удаление проверки удаляет её файлы (каскад по runs(id)).
            with auth.connect() as db:
                db.execute("DELETE FROM runs WHERE project_id = %s", (project_id,))
            self.assertEqual(
                self._scalar(
                    "SELECT count(*) AS n FROM project_files"
                    " WHERE id = ANY(%s)",
                    (file_ids,),
                ),
                0,
            )
        finally:
            with auth.connect() as db:
                db.execute("DELETE FROM projects WHERE id = %s", (project_id,))

    def test_company_link_tables_have_ids_and_unique_pairs(self):
        first = self._create_user("links1", plan="starter")
        second = self._create_user("links2", plan="free")
        project_key = f"test-link-{uuid.uuid4().hex[:8]}"
        with auth.connect() as db:
            company_id = db.execute(
                "SELECT company_id FROM users WHERE id = %s", (first["id"],)
            ).fetchone()["company_id"]
            project_id = db.execute(
                "INSERT INTO projects (project_key, repo) VALUES (%s, %s)"
                " RETURNING id",
                (project_key, f"test/link-{uuid.uuid4().hex[:8]}"),
            ).fetchone()["id"]
        try:
            with auth.connect() as db:
                repo_row = db.execute(
                    "INSERT INTO company_repos (company_id, project_id)"
                    " VALUES (%s, %s) RETURNING id",
                    (company_id, project_id),
                ).fetchone()
                access_row = db.execute(
                    "INSERT INTO company_access (project_id, company_id)"
                    " VALUES (%s, %s) RETURNING id",
                    (project_id, company_id),
                ).fetchone()
            self.assertIsNotNone(repo_row["id"])
            self.assertIsNotNone(access_row["id"])

            with auth.connect() as db:
                with self.assertRaises(Exception):
                    db.execute(
                        "INSERT INTO company_repos (company_id, project_id)"
                        " VALUES (%s, %s)",
                        (company_id, project_id),
                    )
                db.rollback()
                with self.assertRaises(Exception):
                    db.execute(
                        "INSERT INTO company_access (project_id, company_id)"
                        " VALUES (%s, %s)",
                        (project_id, company_id),
                    )
                db.rollback()
        finally:
            with auth.connect() as db:
                db.execute("DELETE FROM projects WHERE id = %s", (project_id,))
        self.assertIsNotNone(second["company"]["id"])


    # --- Безопасность входа ---

    def test_login_username_validation_and_sqli_safe(self):
        self.assertTrue(auth.is_valid_username("Admin"))
        self.assertTrue(auth.is_valid_username("test_user-1@example.com"))
        for bad in (
            "",
            "a",
            "x" * 51,
            "admin' OR '1'='1",
            "admin'--",
            "admin; DROP TABLE users",
            "admin\x00",
            "имя пользователя",
            "admin\n",
        ):
            self.assertFalse(auth.is_valid_username(bad), bad)
        with self.assertRaises(ValueError):
            auth.create_user("bad'login", "secret123")
        self.assertIsNone(auth.authenticate("Admin' OR '1'='1", "x"))
        self.assertIsNone(auth.authenticate("Admin'--", "x"))



if __name__ == "__main__":
    unittest.main()
