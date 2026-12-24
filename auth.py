#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Авторизация дашборда: пользователи, роли и сессии в PostgreSQL.

Подключение берётся из переменных окружения:
  AUTH_DB_HOST (по умолчанию host.docker.internal), AUTH_DB_PORT (5432),
  AUTH_DB_NAME (techdebt), AUTH_DB_USER (techdebt), AUTH_DB_PASSWORD
или одной строкой AUTH_DATABASE_URL.

Пароли хранятся как PBKDF2-SHA256 с солью, сессии — как SHA-256 от случайного
токена; сам токен уходит в браузер в HttpOnly-cookie.
"""

import hashlib
import json
import os
import secrets
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

COOKIE_NAME = "tdm_session"
SESSION_TTL_HOURS = 24 * 7
PBKDF2_ROUNDS = 200_000

ROLES = (
    ("admin", "Администратор"),
    ("user", "Пользователь"),
)
ROLE_CODES = tuple(code for code, _title in ROLES)

# Тарифы: код, название, лимит репозиториев, цена руб./мес., целевой сегмент.
# У администратора тарифа нет.
PLANS = (
    ("free", "Free", 1, 0, "Trial/open-source"),
    ("starter", "Starter", 5, 9900, "Команды 10-30 чел."),
    ("growth", "Growth", 20, 29900, "Основной таргет 30-100 чел."),
)
PLAN_CODES = tuple(code for code, *_rest in PLANS)
DEFAULT_PLAN = "free"

# Поля тарифа в SELECT-запросах пользователей.
PLAN_SELECT = (
    "p.code AS plan_code, p.title AS plan_title, p.max_repos AS plan_max_repos,"
    " p.price_rub AS plan_price_rub, p.target_segment AS plan_target_segment"
)
PLAN_JOIN = (
    "LEFT JOIN subscriptions su ON su.id = u.subscription_id"
    " LEFT JOIN plans p ON p.id = su.plan_id"
)

# Репозитории, которые занимают место по тарифу: место принадлежит подписке
# и не освобождается при удалении сотрудника. Без подписки — только свои.
USED_REPOS_SQL = (
    "(SELECT COUNT(DISTINCT lower(p.repo)) FROM subscription_repos sr"
    " JOIN projects p ON p.id = sr.project_id"
    " WHERE sr.subscription_id = u.subscription_id)"
)

_lock = threading.RLock()


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db_config():
    url = (os.environ.get("AUTH_DATABASE_URL") or "").strip()
    if url:
        return {"conninfo": url}
    return {
        "host": (os.environ.get("AUTH_DB_HOST") or "host.docker.internal").strip(),
        "port": int(os.environ.get("AUTH_DB_PORT") or 5432),
        "dbname": (os.environ.get("AUTH_DB_NAME") or "techdebt").strip(),
        "user": (os.environ.get("AUTH_DB_USER") or "techdebt").strip(),
        "password": os.environ.get("AUTH_DB_PASSWORD") or "",
        "sslmode": (os.environ.get("AUTH_DB_SSLMODE") or "prefer").strip(),
    }


def connect():
    import psycopg
    from psycopg.rows import dict_row

    config = db_config()
    if "conninfo" in config:
        return psycopg.connect(
            config["conninfo"], row_factory=dict_row, connect_timeout=5
        )
    config["connect_timeout"] = 5
    return psycopg.connect(**config, row_factory=dict_row)


def _role_id(db, code):
    row = db.execute("SELECT id FROM roles WHERE code = %s", (code,)).fetchone()
    return row["id"] if row else None


def _plan_id(db, code):
    row = db.execute("SELECT id FROM plans WHERE code = %s", (code,)).fetchone()
    return row["id"] if row else None


def _plan_fields(row):
    """Тариф пользователя из строки запроса или None (у администратора)."""
    if not row or not row.get("plan_code"):
        return {"plan": None}
    return {
        "plan": {
            "code": row["plan_code"],
            "title": row["plan_title"],
            "max_repos": row["plan_max_repos"],
            "price_rub": row["plan_price_rub"],
            "target_segment": row["plan_target_segment"],
        }
    }


def _user_dict(row):
    if row is None:
        return None
    result = {
        "id": row["id"],
        "username": row["username"],
        "role": row["role"],
    }
    result.update(_plan_fields(row))
    if row.get("used_repos") is not None:
        result["used_repos"] = row["used_repos"]
    return result


def _audit(db, actor_id, action, target_type=None, target_id=None, details=None):
    """Пишет действие в audit_log. Имя автора хранится отдельно от ссылки,
    чтобы оно осталось после удаления пользователя."""
    actor_name = None
    if actor_id is not None:
        row = db.execute(
            "SELECT username FROM users WHERE id = %s", (actor_id,)
        ).fetchone()
        actor_name = row["username"] if row else None
    from psycopg.types.json import Jsonb

    db.execute(
        "INSERT INTO audit_log (actor_id, actor_name, action, target_type,"
        " target_id, details) VALUES (%s, %s, %s, %s, %s, %s)",
        (
            actor_id,
            actor_name,
            action,
            target_type,
            None if target_id is None else str(target_id),
            Jsonb(details) if details is not None else None,
        ),
    )


def _create_subscription(db, title, plan_id, owner_id):
    """Создаёт подписку и возвращает её id."""
    row = db.execute(
        "INSERT INTO subscriptions (title, plan_id, owner_id)"
        " VALUES (%s, %s, %s) RETURNING id",
        (title, plan_id, owner_id),
    ).fetchone()
    return row["id"]


def _ensure_subscription(db, user_id, username, plan_id):
    """Возвращает id подписки пользователя. Создаёт личную, если её нет."""
    row = db.execute(
        "SELECT subscription_id FROM users WHERE id = %s", (user_id,)
    ).fetchone()
    if row is None:
        return None
    if row["subscription_id"] is not None:
        return row["subscription_id"]
    subscription_id = _create_subscription(db, username, plan_id, user_id)
    db.execute(
        "UPDATE users SET subscription_id = %s WHERE id = %s",
        (subscription_id, user_id),
    )
    return subscription_id


def _remember_plan(db, subscription_id, plan_id, changed_by=None):
    """Добавляет запись в историю тарифов подписки."""
    if plan_id is None or subscription_id is None:
        return
    db.execute(
        "INSERT INTO subscription_plan_history"
        " (subscription_id, plan_id, changed_by) VALUES (%s, %s, %s)",
        (subscription_id, plan_id, changed_by),
    )


MIGRATIONS_DIR = BASE_DIR / "db" / "migrations"


def _run_migrations(db):
    """Применяет файлы db/migrations/*.sql по порядку имён.

    Выполненный файл записывается в schema_migrations и второй раз не идёт.
    """
    db.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version TEXT PRIMARY KEY,"
        " applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
    )
    applied = {
        row["version"]
        for row in db.execute("SELECT version FROM schema_migrations").fetchall()
    }
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if path.name in applied:
            continue
        db.execute(path.read_text(encoding="utf-8"))
        db.execute(
            "INSERT INTO schema_migrations (version) VALUES (%s)", (path.name,)
        )


def init_db():
    """Создаёт и обновляет схему базы по файлам db/migrations."""
    with _lock:
        with connect() as db:
            _run_migrations(db)


def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), PBKDF2_ROUNDS
    )
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt}${digest.hex()}"


def verify_password(password, stored):
    try:
        algorithm, rounds, salt, expected = stored.split("$")
    except ValueError:
        return False

    if algorithm != "pbkdf2_sha256":
        return False

    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), int(rounds)
    )
    return secrets.compare_digest(digest.hex(), expected)


def count_users():
    with _lock:
        with connect() as db:
            return db.execute("SELECT COUNT(*) AS count FROM users").fetchone()["count"]


def list_projects(limit=50):
    """История проверок из базы: свежие первыми."""
    limit = max(1, min(int(limit), 500))
    with _lock:
        with connect() as db:
            rows = db.execute(
                "SELECT p.project_key, p.repo, p.repo_url, p.branch,"
                " lr.run_id AS run, lr.scanned_at, lr.duration_seconds,"
                " lr.sla_met, lr.issues"
                " FROM projects p"
                " JOIN LATERAL ("
                "   SELECT r.run_id, r.scanned_at, r.duration_seconds,"
                "          r.sla_met, r.issues FROM runs r"
                "   WHERE r.project_id = p.id"
                "   ORDER BY r.scanned_at DESC NULLS LAST, r.id DESC LIMIT 1"
                " ) lr ON TRUE"
                " ORDER BY lr.scanned_at DESC NULLS LAST, p.project_key LIMIT %s",
                (limit,),
            ).fetchall()
    return [
        {
            "project_key": row["project_key"],
            "directory": row["project_key"],
            "repo": row["repo"],
            "repo_url": row["repo_url"],
            "branch": row["branch"],
            "run": row["run"],
            "scanned_at": row["scanned_at"].isoformat(timespec="seconds") if row["scanned_at"] else None,
            "duration_seconds": row["duration_seconds"],
            "sla_met": row["sla_met"],
            "issues": row["issues"],
        }
        for row in rows
    ]


def get_project(project_key):
    """Проект из истории по ключу или None."""
    with _lock:
        with connect() as db:
            row = db.execute(
                "SELECT project_key, repo, repo_url, branch, hidden"
                " FROM projects WHERE project_key = %s",
                (project_key,),
            ).fetchone()
    return dict(row) if row else None


def list_project_runs(project_key, limit=50):
    """Проверки одного проекта из базы: свежие первыми."""
    limit = max(1, min(int(limit), 500))
    with _lock:
        with connect() as db:
            rows = db.execute(
                "SELECT r.run_id AS run, r.scanned_at, r.duration_seconds,"
                " r.issues, r.snapshot FROM runs r"
                " JOIN projects p ON p.id = r.project_id"
                " WHERE p.project_key = %s"
                " ORDER BY r.scanned_at DESC, r.id DESC LIMIT %s",
                (project_key, limit),
            ).fetchall()
    result = []
    for row in rows:
        item = {
            "run": row["run"],
            "scanned_at": row["scanned_at"].isoformat(timespec="seconds") if row["scanned_at"] else None,
            "duration_seconds": row["duration_seconds"],
            "issues": row["issues"],
        }
        if row["snapshot"] is not None:
            item["snapshot"] = row["snapshot"]
        result.append(item)
    return result


def save_project_entry(entry, run=None):
    """Записывает проект и проверку в базу. Проект обновляется по ключу."""
    project_key = entry["project_key"]
    with _lock:
        with connect() as db:
            row = db.execute(
                """
                INSERT INTO projects (project_key, repo, repo_url, branch, hidden)
                VALUES (%s, %s, %s, %s, FALSE)
                ON CONFLICT (project_key) DO UPDATE SET
                    repo = EXCLUDED.repo,
                    repo_url = EXCLUDED.repo_url,
                    branch = EXCLUDED.branch,
                    hidden = FALSE,
                    updated_at = now()
                RETURNING id
                """,
                (
                    project_key,
                    entry.get("repo"),
                    entry.get("repo_url"),
                    entry.get("branch"),
                ),
            ).fetchone()
            if run is None:
                return
            from psycopg.types.json import Jsonb

            db.execute(
                "INSERT INTO runs (project_id, run_id, scanned_at, duration_seconds,"
                " issues, sla_met, snapshot) VALUES (%s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (project_id, run_id) DO UPDATE SET"
                " scanned_at = EXCLUDED.scanned_at,"
                " duration_seconds = EXCLUDED.duration_seconds,"
                " issues = EXCLUDED.issues, sla_met = EXCLUDED.sla_met,"
                " snapshot = EXCLUDED.snapshot",
                (
                    row["id"],
                    run.get("run"),
                    run.get("scanned_at"),
                    run.get("duration_seconds"),
                    run.get("issues"),
                    run.get("sla_met", entry.get("sla_met")),
                    Jsonb(run.get("snapshot"))
                    if run.get("snapshot") is not None
                    else None,
                ),
            )
            # Храним последние 50 проверок проекта.
            db.execute(
                "DELETE FROM runs WHERE project_id = %s AND id NOT IN ("
                " SELECT id FROM runs WHERE project_id = %s"
                " ORDER BY scanned_at DESC, id DESC LIMIT 50)",
                (row["id"], row["id"]),
            )


def delete_project_entry(project_key):
    """Удаляет проект; проверки, файлы, места и доступы уходят каскадом."""
    with _lock:
        with connect() as db:
            db.execute("DELETE FROM projects WHERE project_key = %s", (project_key,))


PROJECT_FILE_NAMES = (
    "sonar_full_data.json",
    "semgrep_full_data.json",
    "gigachat_explanations.txt",
    "roadmap.json",
    "comparison.json",
    "metrics_snapshot.json",
)


def save_project_files(project_key, run_id, files):
    """Сохраняет файлы отчётов конкретной проверки."""
    if not run_id:
        return
    with _lock:
        with connect() as db:
            row = db.execute(
                "SELECT id FROM projects WHERE project_key = %s", (project_key,)
            ).fetchone()
            if row is None:
                return
            project_id = row["id"]
            db.execute(
                "DELETE FROM project_files WHERE project_id = %s AND run_id = %s",
                (project_id, run_id),
            )
            for filename, content in files.items():
                if content is None:
                    continue
                db.execute(
                    "INSERT INTO project_files"
                    " (project_id, run_id, filename, content, updated_at)"
                    " VALUES (%s, %s, %s, %s, now())",
                    (project_id, run_id, filename, content),
                )


def save_project_file(project_key, filename, content):
    """Сохраняет или обновляет файл в последней проверке проекта."""
    with _lock:
        with connect() as db:
            db.execute(
                "INSERT INTO project_files"
                " (project_id, run_id, filename, content, updated_at)"
                " SELECT r.project_id, r.run_id, %s, %s, now()"
                " FROM runs r JOIN projects p ON p.id = r.project_id"
                " WHERE p.project_key = %s"
                " ORDER BY r.scanned_at DESC NULLS LAST, r.id DESC LIMIT 1"
                " ON CONFLICT (project_id, run_id, filename) DO UPDATE SET"
                " content = EXCLUDED.content, updated_at = now()",
                (filename, content, project_key),
            )


def get_project_file(project_key, filename, run=None):
    """Содержимое файла: указанной проверки или последней."""
    run = run or None
    with _lock:
        with connect() as db:
            row = db.execute(
                "SELECT f.content FROM project_files f"
                " JOIN runs r ON r.project_id = f.project_id AND r.run_id = f.run_id"
                " JOIN projects p ON p.id = f.project_id"
                " WHERE p.project_key = %s AND f.filename = %s"
                " AND (%s::text IS NULL OR f.run_id = %s)"
                " ORDER BY r.scanned_at DESC NULLS LAST, r.id DESC LIMIT 1",
                (project_key, filename, run, run),
            ).fetchone()
    return row["content"] if row else None


def project_file_names(project_key):
    """Имена файлов последней проверки проекта."""
    with _lock:
        with connect() as db:
            rows = db.execute(
                "WITH latest AS ("
                " SELECT r.project_id, r.run_id FROM runs r"
                " JOIN projects p ON p.id = r.project_id"
                " WHERE p.project_key = %s"
                " ORDER BY r.scanned_at DESC NULLS LAST, r.id DESC LIMIT 1)"
                " SELECT f.filename FROM project_files f"
                " JOIN latest l ON l.project_id = f.project_id AND l.run_id = f.run_id"
                " ORDER BY f.filename",
                (project_key,),
            ).fetchall()
    return {row["filename"] for row in rows}


def list_project_file_names():
    """Имена файлов последних проверок всех проектов одним запросом."""
    with _lock:
        with connect() as db:
            rows = db.execute(
                "WITH latest AS ("
                " SELECT DISTINCT ON (r.project_id) r.project_id, r.run_id"
                " FROM runs r"
                " ORDER BY r.project_id, r.scanned_at DESC NULLS LAST, r.id DESC)"
                " SELECT p.project_key, f.filename"
                " FROM latest l"
                " JOIN projects p ON p.id = l.project_id"
                " JOIN project_files f"
                "   ON f.project_id = l.project_id AND f.run_id = l.run_id"
            ).fetchall()
    result = {}
    for row in rows:
        result.setdefault(row["project_key"], set()).add(row["filename"])
    return result


def list_all_project_runs():
    """Проверки всех проектов одним запросом: свежие первыми."""
    with _lock:
        with connect() as db:
            rows = db.execute(
                "SELECT p.project_key, r.run_id AS run, r.scanned_at,"
                " r.duration_seconds, r.issues FROM runs r"
                " JOIN projects p ON p.id = r.project_id"
                " ORDER BY p.project_key, r.scanned_at DESC NULLS LAST, r.id DESC"
            ).fetchall()
    result = {}
    for row in rows:
        result.setdefault(row["project_key"], []).append(
            {
                "run": row["run"],
                "scanned_at": row["scanned_at"].isoformat(timespec="seconds")
                if row["scanned_at"]
                else None,
                "duration_seconds": row["duration_seconds"],
                "issues": row["issues"],
            }
        )
    return result


def get_schedule(include_tokens=False):
    """Расписание проверок из БД."""
    with _lock:
        with connect() as db:
            settings = db.execute(
                "SELECT enabled, interval_minutes FROM schedule_settings WHERE id = 1"
            ).fetchone()
            rows = db.execute(
                "SELECT repo_url, branch, git_token, interval_minutes, last_run"
                " FROM schedule_repos ORDER BY id"
            ).fetchall()
    repos = []
    for row in rows:
        item = {
            "repo_url": row["repo_url"],
            "branch": row["branch"],
            "interval_minutes": row["interval_minutes"],
            "last_run": row["last_run"].isoformat(timespec="seconds")
            if row["last_run"]
            else None,
        }
        token = row["git_token"] or ""
        if include_tokens:
            item["git_token"] = token
        else:
            item["git_token"] = "***" if token else ""
        repos.append(item)
    return {
        "enabled": bool(settings["enabled"]) if settings else False,
        "interval_minutes": settings["interval_minutes"] if settings else 60,
        "repos": repos,
    }


def save_schedule(data, include_tokens=False):
    """Сохраняет расписание в БД. Прежние last_run и токены сохраняются."""
    with _lock:
        with connect() as db:
            db.execute(
                "INSERT INTO schedule_settings (id, enabled, interval_minutes, updated_at)"
                " VALUES (1, %s, %s, now())"
                " ON CONFLICT (id) DO UPDATE SET enabled = EXCLUDED.enabled,"
                " interval_minutes = EXCLUDED.interval_minutes, updated_at = now()",
                (bool(data.get("enabled")), int(data.get("interval_minutes") or 60)),
            )
            previous = {
                row["repo_url"]: row
                for row in db.execute(
                    "SELECT repo_url, git_token, last_run FROM schedule_repos"
                ).fetchall()
            }
            urls = []
            for item in data.get("repos") or []:
                url = item.get("repo_url")
                if not url:
                    continue
                urls.append(url)
                old = previous.get(url)
                token = item.get("git_token")
                if token is None or token == "***":
                    token = old["git_token"] if old else ""
                token = (token or "").strip()
                db.execute(
                    "INSERT INTO schedule_repos"
                    " (repo_url, branch, git_token, interval_minutes, last_run)"
                    " VALUES (%s, %s, %s, %s, %s)"
                    " ON CONFLICT (repo_url) DO UPDATE SET"
                    " branch = EXCLUDED.branch, git_token = EXCLUDED.git_token,"
                    " interval_minutes = EXCLUDED.interval_minutes",
                    (
                        url,
                        (item.get("branch") or "").strip() or None,
                        token,
                        item.get("interval_minutes"),
                        old["last_run"] if old else None,
                    ),
                )
            if urls:
                db.execute(
                    "DELETE FROM schedule_repos WHERE NOT (repo_url = ANY(%s))",
                    (urls,),
                )
            else:
                db.execute("DELETE FROM schedule_repos")
    return get_schedule(include_tokens=include_tokens)


def set_schedule_last_run(repo_url, timestamp):
    with _lock:
        with connect() as db:
            db.execute(
                "UPDATE schedule_repos SET last_run = %s WHERE repo_url = %s",
                (timestamp, repo_url),
            )


def list_hidden_projects():
    with _lock:
        with connect() as db:
            rows = db.execute(
                "SELECT project_key FROM projects WHERE hidden ORDER BY project_key"
            ).fetchall()
    return [row["project_key"] for row in rows]


def set_hidden_projects(keys):
    """Помечает скрытые проекты. Скрытый проект без проверок получает запись."""
    keys = sorted({str(key) for key in keys if key})
    with _lock:
        with connect() as db:
            db.execute(
                "UPDATE projects SET hidden = FALSE, updated_at = now()"
                " WHERE hidden AND NOT (project_key = ANY(%s))",
                (keys,),
            )
            for key in keys:
                db.execute(
                    "INSERT INTO projects (project_key, hidden)"
                    " VALUES (%s, TRUE)"
                    " ON CONFLICT (project_key) DO UPDATE SET"
                    " hidden = TRUE, updated_at = now()",
                    (key,),
                )


def user_exists(username):
    with _lock:
        with connect() as db:
            return (
                db.execute(
                    "SELECT 1 FROM users WHERE username = %s", (username,)
                ).fetchone()
                is not None
            )


def change_password(user_id, current_password, new_password, keep_token=None):
    """Меняет пароль, если текущий указан верно; остальные сессии сбрасываются."""
    with _lock:
        with connect() as db:
            row = db.execute(
                "SELECT password_hash FROM users WHERE id = %s", (user_id,)
            ).fetchone()
            if row is None:
                return False
            if not verify_password(current_password, row["password_hash"]):
                return False

            db.execute(
                "UPDATE users SET password_hash = %s, updated_at = now()"
                " WHERE id = %s",
                (hash_password(new_password), user_id),
            )
            _audit(db, user_id, "user.password_change", "user", user_id)
            # Текущая сессия остаётся, все остальные входы закрываются.
            if keep_token:
                db.execute(
                    "DELETE FROM sessions WHERE user_id = %s AND token_hash != %s",
                    (user_id, token_hash(keep_token)),
                )
            else:
                db.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,))
            return True


def _clean_role(role):
    role = (role or "user").strip().lower()
    if role not in ROLE_CODES:
        raise ValueError(f"Неизвестная роль: {role}")
    return role


def _clean_plan(plan):
    plan = (plan or DEFAULT_PLAN).strip().lower()
    if plan not in PLAN_CODES:
        raise ValueError(f"Неизвестный тариф: {plan}")
    return plan


def list_plans():
    with _lock:
        with connect() as db:
            rows = db.execute(
                "SELECT code, title, max_repos, price_rub, target_segment"
                " FROM plans ORDER BY price_rub, id"
            ).fetchall()
    return [
        {
            "code": row["code"],
            "title": row["title"],
            "max_repos": row["max_repos"],
            "price_rub": row["price_rub"],
            "target_segment": row["target_segment"],
        }
        for row in rows
    ]


def create_user(username, password, role="user", plan=None, actor_id=None):
    role = _clean_role(role)
    plan_code = None if role == "admin" else _clean_plan(plan)
    with _lock:
        with connect() as db:
            role_id = _role_id(db, role)
            plan_id = _plan_id(db, plan_code) if plan_code else None
            row = db.execute(
                "INSERT INTO users (username, password_hash, role_id, created_at)"
                " VALUES (%s, %s, %s, %s) RETURNING id, username",
                (username, hash_password(password), role_id, now_iso()),
            ).fetchone()
            subscription_id = None
            if plan_code:
                # Личная подписка нового пользователя; участников можно добавить позже.
                subscription_id = _create_subscription(
                    db, username, plan_id, row["id"]
                )
                db.execute(
                    "UPDATE users SET subscription_id = %s WHERE id = %s",
                    (subscription_id, row["id"]),
                )
            _remember_plan(db, subscription_id, plan_id, actor_id)
            _audit(
                db,
                actor_id,
                "user.create",
                "user",
                row["id"],
                {"username": row["username"], "role": role, "plan": plan_code},
            )
    plan_info = None
    if plan_code:
        plan_info = next(
            (
                p
                for p in list_plans()
                if p["code"] == plan_code
            ),
            None,
        )
    return {
        "id": row["id"],
        "username": row["username"],
        "role": role,
        "plan": plan_info,
    }


def set_credentials(username, password, role="admin"):
    """Создаёт администратора при первом запуске или обновляет его пароль."""
    role = _clean_role(role)
    if not user_exists(username):
        create_user(username, password, role=role)
        return
    with _lock:
        with connect() as db:
            exists = db.execute(
                "SELECT id FROM users WHERE username = %s", (username,)
            ).fetchone()
            db.execute(
                "UPDATE users SET password_hash = %s WHERE id = %s",
                (hash_password(password), exists["id"]),
            )
            # старые сессии с прежним паролем больше не действуют
            db.execute(
                "DELETE FROM sessions WHERE user_id = %s", (exists["id"],)
            )


def authenticate(username, password):
    with _lock:
        with connect() as db:
            row = db.execute(
                "SELECT u.id, u.username, u.password_hash, r.code AS role, "
                + PLAN_SELECT
                + " FROM users u JOIN roles r ON r.id = u.role_id "
                + PLAN_JOIN
                + " WHERE u.username = %s",
                (username,),
            ).fetchone()

    if row is None:
        # Считаем хеш впустую, чтобы время ответа не выдавало существование логина.
        verify_password(password, hash_password("dummy"))
        return None
    if not verify_password(password, row["password_hash"]):
        return None
    return _user_dict(row)


def token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(user_id):
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(hours=SESSION_TTL_HOURS)

    with _lock:
        with connect() as db:
            db.execute("DELETE FROM sessions WHERE expires_at <= now()")
            db.execute(
                "INSERT INTO sessions (token_hash, user_id, created_at, expires_at)"
                " VALUES (%s, %s, now(), %s)",
                (token_hash(token), user_id, expires_at),
            )

    return token


def session_user(token):
    if not token:
        return None

    with _lock:
        with connect() as db:
            row = db.execute(
                "SELECT u.id, u.username, r.code AS role, s.expires_at, "
                + PLAN_SELECT
                + ", " + USED_REPOS_SQL + " AS used_repos"
                " FROM sessions s"
                " JOIN users u ON u.id = s.user_id"
                " JOIN roles r ON r.id = u.role_id "
                + PLAN_JOIN
                + " WHERE s.token_hash = %s",
                (token_hash(token),),
            ).fetchone()
            if row is None:
                return None
            if row["expires_at"] <= datetime.now(timezone.utc):
                db.execute(
                    "DELETE FROM sessions WHERE token_hash = %s",
                    (token_hash(token),),
                )
                return None
    return _user_dict(row)


def delete_session(token):
    if not token:
        return
    with _lock:
        with connect() as db:
            db.execute(
                "DELETE FROM sessions WHERE token_hash = %s", (token_hash(token),)
            )


def delete_expired_sessions():
    """Убирает просроченные сессии, чтобы таблица не росла."""
    with _lock:
        with connect() as db:
            db.execute("DELETE FROM sessions WHERE expires_at <= now()")


def list_roles():
    with _lock:
        with connect() as db:
            rows = db.execute("SELECT code, title FROM roles ORDER BY id").fetchall()
    return [{"code": row["code"], "title": row["title"]} for row in rows]


def list_users():
    with _lock:
        with connect() as db:
            rows = db.execute(
                """
                SELECT u.id, u.username, r.code AS role, r.title AS role_title,
                       u.created_at,
                       (SELECT COUNT(*) FROM sessions s
                        WHERE s.user_id = u.id AND s.expires_at > now()) AS active_sessions,
                """
                + USED_REPOS_SQL
                + """ AS used_repos,
                       """
                + PLAN_SELECT
                + """
                FROM users u
                JOIN roles r ON r.id = u.role_id
                """
                + PLAN_JOIN
                + " ORDER BY u.id"
            ).fetchall()
    result = []
    for row in rows:
        item = {
            "id": row["id"],
            "username": row["username"],
            "role": row["role"],
            "role_title": row["role_title"],
            "created_at": row["created_at"].isoformat(timespec="seconds"),
            "active_sessions": row["active_sessions"],
            "used_repos": row["used_repos"],
        }
        item.update(_plan_fields(row))
        result.append(item)
    return result


def get_user(user_id):
    with _lock:
        with connect() as db:
            row = db.execute(
                "SELECT u.id, u.username, r.code AS role, r.title AS role_title,"
                " u.created_at, "
                + PLAN_SELECT
                + " FROM users u JOIN roles r ON r.id = u.role_id "
                + PLAN_JOIN
                + " WHERE u.id = %s",
                (user_id,),
            ).fetchone()
    return _user_dict(row) if row else None


def count_admins():
    with _lock:
        with connect() as db:
            return db.execute(
                "SELECT COUNT(*) AS count FROM users u"
                " JOIN roles r ON r.id = u.role_id WHERE r.code = 'admin'"
            ).fetchone()["count"]


def update_user_role(user_id, role, actor_id=None):
    """Меняет роль. Админ без тарифа; пользователь при смене роли получает Free."""
    role = _clean_role(role)
    with _lock:
        with connect() as db:
            before = db.execute(
                "SELECT r.code AS role, s.plan_id FROM users u"
                " JOIN roles r ON r.id = u.role_id"
                " LEFT JOIN subscriptions s ON s.id = u.subscription_id"
                " WHERE u.id = %s",
                (user_id,),
            ).fetchone()
            role_id = _role_id(db, role)
            subscription_id = None
            if role == "admin":
                row = db.execute(
                    "UPDATE users SET role_id = %s, subscription_id = NULL,"
                    " updated_at = now()"
                    " WHERE id = %s RETURNING id, username",
                    (role_id, user_id),
                ).fetchone()
                plan_id = None
            else:
                plan_id = before["plan_id"] if before else None
                if plan_id is None:
                    plan_id = _plan_id(db, DEFAULT_PLAN)
                row = db.execute(
                    "UPDATE users SET role_id = %s, updated_at = now()"
                    " WHERE id = %s RETURNING id, username",
                    (role_id, user_id),
                ).fetchone()
                if row is None:
                    return None
                subscription_id = _ensure_subscription(
                    db, row["id"], row["username"], plan_id
                )
            if row is None:
                return None
            if before is not None and before["role"] != role:
                _audit(
                    db,
                    actor_id,
                    "user.role",
                    "user",
                    user_id,
                    {"from": before["role"], "to": role},
                )
            if before is not None and before["plan_id"] != plan_id:
                _remember_plan(db, subscription_id, plan_id, actor_id)
    return {"id": row["id"], "username": row["username"], "role": role}


def update_user_plan(user_id, plan, actor_id=None):
    plan = _clean_plan(plan)
    with _lock:
        with connect() as db:
            plan_id = _plan_id(db, plan)
            row = db.execute(
                "SELECT u.id, u.username, r.code AS role, s.plan_id AS current_plan_id"
                " FROM users u JOIN roles r ON r.id = u.role_id"
                " LEFT JOIN subscriptions s ON s.id = u.subscription_id"
                " WHERE u.id = %s",
                (user_id,),
            ).fetchone()
            if row is None or row["role"] == "admin":
                return None
            if row["current_plan_id"] == plan_id:
                return {"id": row["id"], "username": row["username"]}
            # Тариф принадлежит подписке: меняется для всех её участников.
            subscription_id = _ensure_subscription(
                db, row["id"], row["username"], plan_id
            )
            db.execute(
                "UPDATE subscriptions SET plan_id = %s, updated_at = now()"
                " WHERE id = %s",
                (plan_id, subscription_id),
            )
            _remember_plan(db, subscription_id, plan_id, actor_id)
            _audit(
                db,
                actor_id,
                "user.plan",
                "user",
                user_id,
                {"username": row["username"], "plan": plan},
            )
    return {"id": row["id"], "username": row["username"]}


def record_user_repo(user_id, repo_key, project_key):
    """Запоминает проверку репозитория подпиской пользователя.

    Место и доступ принадлежат подписке: все её участники получают доступ
    к проекту, а место не освобождается при удалении сотрудника.
    """
    with _lock:
        with connect() as db:
            db.execute(
                "INSERT INTO subscription_repos (subscription_id, project_id)"
                " SELECT u.subscription_id, p.id FROM users u, projects p"
                " WHERE u.id = %s AND u.subscription_id IS NOT NULL"
                " AND p.project_key = %s"
                " ON CONFLICT (subscription_id, project_id) DO NOTHING",
                (user_id, project_key),
            )


def list_repo_project_keys():
    """Ключи проектов, которые занимают места по тарифу."""
    with _lock:
        with connect() as db:
            rows = db.execute(
                "SELECT DISTINCT p.project_key FROM subscription_repos sr"
                " JOIN projects p ON p.id = sr.project_id"
            ).fetchall()
    return [row["project_key"] for row in rows]


def release_project_repos(project_key):
    """Удаление проекта освобождает место по тарифу и закрывает доступ."""
    with _lock:
        with connect() as db:
            db.execute(
                "DELETE FROM subscription_repos sr USING projects p"
                " WHERE p.id = sr.project_id AND p.project_key = %s",
                (project_key,),
            )
            db.execute(
                "DELETE FROM subscription_access sa USING projects p"
                " WHERE p.id = sa.project_id AND p.project_key = %s",
                (project_key,),
            )


def user_can_scan(user_id, repo_key):
    """Проверяет лимит тарифа. Возвращает None, если можно, или данные блокировки."""
    repo_key = (repo_key or "").lower()
    with _lock:
        with connect() as db:
            row = db.execute(
                "SELECT r.code AS role, u.subscription_id, "
                + PLAN_SELECT
                + " FROM users u JOIN roles r ON r.id = u.role_id "
                + PLAN_JOIN
                + " WHERE u.id = %s",
                (user_id,),
            ).fetchone()
            if row is None:
                return {"reason": "Пользователь не найден"}
            if row["role"] == "admin":
                return None
            subscription_id = row["subscription_id"]
            # Лимит и занятые места общие на подписку: репозиторий другого
            # участника или бывшего сотрудника не новый.
            already = db.execute(
                "SELECT 1 FROM subscription_repos sr"
                " JOIN projects p ON p.id = sr.project_id"
                " WHERE sr.subscription_id = %s AND lower(p.repo) = %s LIMIT 1",
                (subscription_id, repo_key),
            ).fetchone()
            if already:
                return None
            used = db.execute(
                "SELECT COUNT(DISTINCT lower(p.repo)) AS count"
                " FROM subscription_repos sr"
                " JOIN projects p ON p.id = sr.project_id"
                " WHERE sr.subscription_id = %s",
                (subscription_id,),
            ).fetchone()["count"]
            max_repos = row["plan_max_repos"] or 0
            if used < max_repos:
                return None
            return {
                "reason": "limit",
                "plan": row["plan_title"] or DEFAULT_PLAN,
                "max_repos": max_repos,
                "used_repos": used,
            }


def owned_project_keys(user_id):
    """Проекты, которые занимают место подписки пользователя."""
    with _lock:
        with connect() as db:
            rows = db.execute(
                "SELECT p.project_key FROM subscription_repos sr"
                " JOIN projects p ON p.id = sr.project_id"
                " JOIN users u ON u.subscription_id = sr.subscription_id"
                " WHERE u.id = %s",
                (user_id,),
            ).fetchall()
    return {row["project_key"] for row in rows}


def accessible_project_keys(user_id):
    """Проекты, к которым есть доступ у подписки пользователя."""
    with _lock:
        with connect() as db:
            rows = db.execute(
                "SELECT p.project_key FROM subscription_repos sr"
                " JOIN projects p ON p.id = sr.project_id"
                " WHERE sr.subscription_id ="
                " (SELECT subscription_id FROM users WHERE id = %s)"
                " UNION SELECT p.project_key FROM subscription_access sa"
                " JOIN projects p ON p.id = sa.project_id"
                " WHERE sa.subscription_id ="
                " (SELECT subscription_id FROM users WHERE id = %s)",
                (user_id, user_id),
            ).fetchall()
    return {row["project_key"] for row in rows}


def user_has_project_access(user_id, project_key):
    """Доступ к проекту даёт владение или выдача подписке пользователя."""
    with _lock:
        with connect() as db:
            return (
                db.execute(
                    "SELECT 1 FROM users u"
                    " WHERE u.id = %s AND u.subscription_id IS NOT NULL AND ("
                    " EXISTS (SELECT 1 FROM subscription_repos sr"
                    " JOIN projects p ON p.id = sr.project_id"
                    " WHERE sr.subscription_id = u.subscription_id"
                    " AND p.project_key = %s)"
                    " OR EXISTS (SELECT 1 FROM subscription_access sa"
                    " JOIN projects p ON p.id = sa.project_id"
                    " WHERE sa.subscription_id = u.subscription_id"
                    " AND p.project_key = %s))",
                    (user_id, project_key, project_key),
                ).fetchone()
                is not None
            )


def user_scanned_project(user_id, project_key):
    """Занимает ли подписка пользователя место за этот проект."""
    with _lock:
        with connect() as db:
            return (
                db.execute(
                    "SELECT 1 FROM subscription_repos sr"
                    " JOIN projects p ON p.id = sr.project_id"
                    " JOIN users u ON u.subscription_id = sr.subscription_id"
                    " WHERE u.id = %s AND p.project_key = %s",
                    (user_id, project_key),
                ).fetchone()
                is not None
            )


def user_has_repo_access(user_id, repo_key):
    """Есть ли у подписки пользователя доступ к этому репозиторию."""
    repo_key = (repo_key or "").lower()
    with _lock:
        with connect() as db:
            return (
                db.execute(
                    "SELECT 1 FROM users u"
                    " WHERE u.id = %s AND u.subscription_id IS NOT NULL AND ("
                    " EXISTS (SELECT 1 FROM subscription_repos sr"
                    " JOIN projects p ON p.id = sr.project_id"
                    " WHERE sr.subscription_id = u.subscription_id"
                    " AND lower(p.repo) = %s)"
                    " OR EXISTS (SELECT 1 FROM subscription_access sa"
                    " JOIN projects p ON p.id = sa.project_id"
                    " WHERE sa.subscription_id = u.subscription_id"
                    " AND lower(p.repo) = %s))",
                    (user_id, repo_key, repo_key),
                ).fetchone()
                is not None
            )


def other_repo_owner_exists(user_id, repo_key):
    """Занят ли репозиторий другой подпиской."""
    repo_key = (repo_key or "").lower()
    with _lock:
        with connect() as db:
            return (
                db.execute(
                    "SELECT 1 FROM subscription_repos sr"
                    " JOIN projects p ON p.id = sr.project_id"
                    " WHERE lower(p.repo) = %s"
                    " AND sr.subscription_id IS DISTINCT FROM"
                    " (SELECT subscription_id FROM users WHERE id = %s) LIMIT 1",
                    (repo_key, user_id),
                ).fetchone()
                is not None
            )


def list_all_projects():
    """Все проекты для панели администратора: свежие первыми."""
    with _lock:
        with connect() as db:
            rows = db.execute(
                "SELECT p.project_key, p.repo, p.branch, p.hidden, lr.scanned_at"
                " FROM projects p"
                " LEFT JOIN LATERAL ("
                "   SELECT r.scanned_at FROM runs r WHERE r.project_id = p.id"
                "   ORDER BY r.scanned_at DESC NULLS LAST, r.id DESC LIMIT 1"
                " ) lr ON TRUE"
                " ORDER BY lr.scanned_at DESC NULLS LAST, p.project_key"
            ).fetchall()
    return [
        {
            "project_key": row["project_key"],
            "directory": row["project_key"],
            "repo": row["repo"],
            "branch": row["branch"],
            "scanned_at": row["scanned_at"].isoformat(timespec="seconds")
            if row["scanned_at"]
            else None,
            "hidden": row["hidden"],
        }
        for row in rows
    ]


def list_repo_access(project_key):
    """Кто имеет доступ к проекту: участники подписок-владельцев и получивших доступ."""
    with _lock:
        with connect() as db:
            rows = db.execute(
                """
                SELECT u.id AS user_id, u.username, r.code AS role,
                       (o.subscription_id IS NOT NULL) AS owner
                FROM (
                    SELECT sr.subscription_id FROM subscription_repos sr
                    JOIN projects p ON p.id = sr.project_id
                    WHERE p.project_key = %s
                    UNION
                    SELECT sa.subscription_id FROM subscription_access sa
                    JOIN projects p ON p.id = sa.project_id
                    WHERE p.project_key = %s
                ) acc
                JOIN users u ON u.subscription_id = acc.subscription_id
                JOIN roles r ON r.id = u.role_id
                LEFT JOIN subscription_repos o
                    ON o.subscription_id = acc.subscription_id
                    AND o.project_id =
                        (SELECT id FROM projects WHERE project_key = %s)
                ORDER BY owner DESC, lower(u.username)
                """,
                (project_key, project_key, project_key),
            ).fetchall()
    return [
        {
            "user_id": row["user_id"],
            "username": row["username"],
            "role": row["role"],
            "owner": row["owner"],
        }
        for row in rows
    ]


def grant_repo_access(project_key, user_id, actor_id=None):
    """Выдаёт подписке пользователя доступ к проекту."""
    with _lock:
        with connect() as db:
            subscription = db.execute(
                "SELECT subscription_id FROM users WHERE id = %s", (user_id,)
            ).fetchone()
            if subscription is None or subscription["subscription_id"] is None:
                return False
            subscription_id = subscription["subscription_id"]
            owns = db.execute(
                "SELECT 1 FROM subscription_repos sr"
                " JOIN projects p ON p.id = sr.project_id"
                " WHERE sr.subscription_id = %s AND p.project_key = %s",
                (subscription_id, project_key),
            ).fetchone()
            if owns:
                return True
            project = db.execute(
                "SELECT id FROM projects WHERE project_key = %s", (project_key,)
            ).fetchone()
            if project is None:
                return False
            db.execute(
                "INSERT INTO subscription_access"
                " (project_id, subscription_id, granted_by)"
                " VALUES (%s, %s, %s)"
                " ON CONFLICT (project_id, subscription_id) DO UPDATE SET"
                " granted_by = EXCLUDED.granted_by, granted_at = now()",
                (project["id"], subscription_id, actor_id),
            )
            _audit(
                db,
                actor_id,
                "repo.access_grant",
                "project",
                project_key,
                {"user_id": user_id, "subscription_id": subscription_id},
            )
    return True


def revoke_repo_access(project_key, user_id, actor_id=None):
    """Забирает у подписки пользователя выданный доступ к проекту."""
    with _lock:
        with connect() as db:
            row = db.execute(
                "DELETE FROM subscription_access sa"
                " USING users u, projects p"
                " WHERE u.id = %s AND sa.subscription_id = u.subscription_id"
                " AND p.id = sa.project_id AND p.project_key = %s"
                " RETURNING sa.subscription_id",
                (user_id, project_key),
            ).fetchone()
            if row is None:
                return False
            _audit(
                db,
                actor_id,
                "repo.access_revoke",
                "project",
                project_key,
                {"user_id": user_id, "subscription_id": row["subscription_id"]},
            )
    return True


def reset_user_password(user_id, new_password, actor_id=None):
    with _lock:
        with connect() as db:
            row = db.execute(
                "UPDATE users SET password_hash = %s, updated_at = now()"
                " WHERE id = %s RETURNING id, username",
                (hash_password(new_password), user_id),
            ).fetchone()
            if row is None:
                return None
            db.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,))
            _audit(
                db,
                actor_id,
                "user.password_reset",
                "user",
                user_id,
                {"username": row["username"]},
            )
    return {"id": row["id"], "username": row["username"]}


def delete_user(user_id, actor_id=None):
    with _lock:
        with connect() as db:
            target = db.execute(
                "SELECT username FROM users WHERE id = %s", (user_id,)
            ).fetchone()
            if target is None:
                return False
            _audit(
                db,
                actor_id,
                "user.delete",
                "user",
                user_id,
                {"username": target["username"]},
            )
            db.execute("DELETE FROM users WHERE id = %s", (user_id,))
            # Подписка без участников больше не нужна: её места и доступы
            # уходят каскадом. Общие подписки с другими участниками остаются.
            db.execute(
                "DELETE FROM subscriptions s WHERE NOT EXISTS ("
                " SELECT 1 FROM users u WHERE u.subscription_id = s.id)"
            )
    return True


def list_plan_history(user_id, limit=50):
    """История тарифов подписки пользователя: последняя запись первой."""
    with _lock:
        with connect() as db:
            rows = db.execute(
                "SELECT h.id, h.changed_at, p.code AS plan_code,"
                " p.title AS plan_title, a.username AS changed_by_name"
                " FROM subscription_plan_history h"
                " JOIN users u ON u.subscription_id = h.subscription_id"
                " LEFT JOIN plans p ON p.id = h.plan_id"
                " LEFT JOIN users a ON a.id = h.changed_by"
                " WHERE u.id = %s"
                " ORDER BY h.changed_at DESC, h.id DESC LIMIT %s",
                (user_id, int(limit)),
            ).fetchall()
    return [
        {
            "id": row["id"],
            "changed_at": row["changed_at"].isoformat(timespec="seconds"),
            "plan": row["plan_code"],
            "plan_title": row["plan_title"],
            "changed_by": row["changed_by_name"],
        }
        for row in rows
    ]


def list_audit_log(limit=100):
    """Журнал действий: последняя запись первой."""
    limit = max(1, min(int(limit), 500))
    with _lock:
        with connect() as db:
            rows = db.execute(
                "SELECT id, actor_name, action, target_type, target_id, details,"
                " created_at FROM audit_log"
                " ORDER BY created_at DESC, id DESC LIMIT %s",
                (limit,),
            ).fetchall()
    return [
        {
            "id": row["id"],
            "actor": row["actor_name"],
            "action": row["action"],
            "target_type": row["target_type"],
            "target_id": row["target_id"],
            "details": row["details"],
            "created_at": row["created_at"].isoformat(timespec="seconds"),
        }
        for row in rows
    ]
