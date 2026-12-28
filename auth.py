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
import re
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
# Скрытый безлимитный тариф администраторов. Его видит только администратор.
ADMIN_PLAN = "admin"

# Поля тарифа в SELECT-запросах пользователей.
PLAN_SELECT = (
    "p.code AS plan_code, p.title AS plan_title, p.max_repos AS plan_max_repos,"
    " p.price_rub AS plan_price_rub, p.target_segment AS plan_target_segment,"
    " p.admin_only AS plan_admin_only, p.unlimited AS plan_unlimited"
)
PLAN_JOIN = (
    "LEFT JOIN companies co ON co.id = u.company_id"
    " LEFT JOIN plans p ON p.id = co.plan_id"
)

# Занятые места по тарифу считаются один раз на компанию. Место
# принадлежит компании и не освобождается при удалении сотрудника.
USED_REPOS_JOIN = (
    " LEFT JOIN ("
    "SELECT cr.company_id, COUNT(DISTINCT lower(pr.repo)) AS used_repos"
    " FROM company_repos cr JOIN projects pr ON pr.id = cr.project_id"
    " GROUP BY cr.company_id"
    ") ur ON ur.company_id = u.company_id"
)
USED_REPOS_SELECT = "COALESCE(ur.used_repos, 0)"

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


_pool = None
_pool_lock = threading.Lock()


def _get_pool():
    """Общий пул соединений: одно TCP-соединение на запрос не открывается."""
    global _pool
    if _pool is not None:
        return _pool
    with _pool_lock:
        if _pool is None:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool

            config = db_config()
            conninfo = config.pop("conninfo", "")
            config["connect_timeout"] = 5
            config["row_factory"] = dict_row
            _pool = ConnectionPool(
                conninfo, kwargs=config, min_size=1, max_size=16,
                timeout=10, open=True,
            )
        return _pool


def connect():
    """Соединение из пула для `with connect() as db:`."""
    return _get_pool().connection()


def _role_id(db, code):
    row = db.execute("SELECT id FROM roles WHERE code = %s", (code,)).fetchone()
    return row["id"] if row else None


def _plan_row(db, code):
    """Строка тарифа: id, код, только для админов и безлимит."""
    return db.execute(
        "SELECT id, code, admin_only, unlimited FROM plans WHERE code = %s",
        (code,),
    ).fetchone()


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
            "unlimited": bool(row.get("plan_unlimited")),
            "admin_only": bool(row.get("plan_admin_only")),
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
    if row.get("company_name") is not None:
        result["company"] = {
            "id": row["company_id"],
            "name": row["company_name"],
        }
    # У администратора личная компания с безлимитным тарифом «admin».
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


def _clean_company_name(name):
    name = (name or "").strip()
    if not name:
        raise ValueError("Укажите название компании")
    if len(name) > 100:
        raise ValueError("Название компании длиннее 100 символов")
    return name


def _create_company(db, name, plan_id):
    """Создаёт компанию и возвращает её id."""
    row = db.execute(
        "INSERT INTO companies (name, plan_id)"
        " VALUES (%s, %s) RETURNING id",
        (_clean_company_name(name), plan_id),
    ).fetchone()
    return row["id"]


def _ensure_company(db, user_id, username, plan_id):
    """Возвращает id компании пользователя. Создаёт личную, если её нет."""
    row = db.execute(
        "SELECT company_id FROM users WHERE id = %s", (user_id,)
    ).fetchone()
    if row is None:
        return None
    if row["company_id"] is not None:
        return row["company_id"]
    company_id = _create_company(db, username, plan_id)
    db.execute(
        "UPDATE users SET company_id = %s WHERE id = %s",
        (company_id, user_id),
    )
    return company_id


def _remember_plan(db, company_id, plan_id, changed_by=None):
    """Добавляет запись в историю тарифов компании."""
    if plan_id is None or company_id is None:
        return
    db.execute(
        "INSERT INTO company_plan_history"
        " (company_id, plan_id, changed_by) VALUES (%s, %s, %s)",
        (company_id, plan_id, changed_by),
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


def user_company(company_id):
    """Компания пользователя и её сотрудники для страницы «Аккаунт»."""
    if company_id is None:
        return None
    with _lock:
        with connect() as db:
            row = db.execute(
                "SELECT c.id, c.name, p.code AS plan_code, p.title AS plan_title,"
                " p.max_repos AS max_repos, p.price_rub AS price_rub,"
                " p.target_segment AS target_segment,"
                " p.admin_only AS admin_only, p.unlimited AS unlimited"
                " FROM companies c JOIN plans p ON p.id = c.plan_id"
                " WHERE c.id = %s",
                (company_id,),
            ).fetchone()
            if row is None:
                return None
            used = db.execute(
                "SELECT COUNT(DISTINCT lower(pr.repo)) AS used_repos"
                " FROM company_repos cr JOIN projects pr ON pr.id = cr.project_id"
                " WHERE cr.company_id = %s",
                (company_id,),
            ).fetchone()["used_repos"]
            users = db.execute(
                "SELECT u.id, u.username, r.code AS role, r.title AS role_title,"
                " u.created_at"
                " FROM users u JOIN roles r ON r.id = u.role_id"
                " WHERE u.company_id = %s ORDER BY u.id",
                (company_id,),
            ).fetchall()
    return {
        "id": row["id"],
        "name": row["name"],
        "plan": {
            "code": row["plan_code"],
            "title": row["plan_title"],
            "max_repos": row["max_repos"],
            "price_rub": row["price_rub"],
            "target_segment": row["target_segment"],
            "admin_only": bool(row["admin_only"]),
            "unlimited": bool(row["unlimited"]),
        },
        "used_repos": used or 0,
        "users": [
            {
                "id": item["id"],
                "username": item["username"],
                "role": item["role"],
                "role_title": item["role_title"],
                "created_at": item["created_at"].isoformat(timespec="seconds"),
            }
            for item in users
        ],
    }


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
                " r.issues FROM runs r"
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
            db.execute(
                "INSERT INTO runs (project_id, run_id, scanned_at, duration_seconds,"
                " issues, sla_met) VALUES (%s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (project_id, run_id) DO UPDATE SET"
                " scanned_at = EXCLUDED.scanned_at,"
                " duration_seconds = EXCLUDED.duration_seconds,"
                " issues = EXCLUDED.issues, sla_met = EXCLUDED.sla_met",
                (
                    row["id"],
                    run.get("run"),
                    run.get("scanned_at"),
                    run.get("duration_seconds"),
                    run.get("issues"),
                    run.get("sla_met", entry.get("sla_met")),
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


def _project_action(db, project_id, action, actor_id=None, actor_name=None,
                    details=None):
    """Пишет событие репозитория. Действие берётся из справочника action_types,
    имя автора сохраняется снимком на случай удаления пользователя."""
    row = db.execute(
        "SELECT id FROM action_types WHERE code = %s", (action,)
    ).fetchone()
    if row is None:
        raise ValueError(f"Неизвестное действие: {action}")
    if actor_id is not None and actor_name is None:
        actor = db.execute(
            "SELECT username FROM users WHERE id = %s", (actor_id,)
        ).fetchone()
        actor_name = actor["username"] if actor else None
    if actor_name is None:
        actor_name = "Система"
    from psycopg.types.json import Jsonb

    db.execute(
        "INSERT INTO project_actions"
        " (project_id, action_id, actor_id, actor_name, details)"
        " VALUES (%s, %s, %s, %s, %s)",
        (
            project_id,
            row["id"],
            actor_id,
            actor_name,
            Jsonb(details) if details is not None else None,
        ),
    )


def record_project_action(project_key, action, actor_id=None, details=None):
    """Добавляет действие в историю репозитория."""
    with _lock:
        with connect() as db:
            project = db.execute(
                "SELECT id FROM projects WHERE project_key = %s", (project_key,)
            ).fetchone()
            if project is None:
                return False
            _project_action(db, project["id"], action, actor_id, details=details)
    return True


def list_project_actions(project_key, limit=100):
    """История действий репозитория: свежие записи первыми."""
    limit = max(1, min(int(limit), 500))
    with _lock:
        with connect() as db:
            rows = db.execute(
                "SELECT pa.id, at.code AS action, at.title AS action_title,"
                " COALESCE(u.username, pa.actor_name, 'Система') AS actor,"
                " pa.details, pa.created_at"
                " FROM project_actions pa"
                " JOIN projects p ON p.id = pa.project_id"
                " JOIN action_types at ON at.id = pa.action_id"
                " LEFT JOIN users u ON u.id = pa.actor_id"
                " WHERE p.project_key = %s"
                " ORDER BY pa.created_at DESC, pa.id DESC LIMIT %s",
                (project_key, limit),
            ).fetchall()
    return [
        {
            "id": row["id"],
            "action": row["action"],
            "action_title": row["action_title"],
            "actor": row["actor"],
            "details": row["details"],
            "created_at": row["created_at"].isoformat(timespec="seconds"),
        }
        for row in rows
    ]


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
                "SELECT r.id AS run_pk FROM runs r"
                " JOIN projects p ON p.id = r.project_id"
                " WHERE p.project_key = %s AND r.run_id = %s",
                (project_key, run_id),
            ).fetchone()
            if row is None:
                return
            run_pk = row["run_pk"]
            db.execute(
                "DELETE FROM project_files WHERE run_id = %s", (run_pk,)
            )
            for filename, content in files.items():
                if content is None:
                    continue
                db.execute(
                    "INSERT INTO project_files"
                    " (run_id, filename, content, updated_at)"
                    " VALUES (%s, %s, %s, now())",
                    (run_pk, filename, content),
                )


def save_project_file(project_key, filename, content):
    """Сохраняет или обновляет файл в последней проверке проекта."""
    with _lock:
        with connect() as db:
            db.execute(
                "INSERT INTO project_files"
                " (run_id, filename, content, updated_at)"
                " SELECT r.id, %s, %s, now()"
                " FROM runs r JOIN projects p ON p.id = r.project_id"
                " WHERE p.project_key = %s"
                " ORDER BY r.scanned_at DESC NULLS LAST, r.id DESC LIMIT 1"
                " ON CONFLICT (run_id, filename) DO UPDATE SET"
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
                " JOIN runs r ON r.id = f.run_id"
                " JOIN projects p ON p.id = r.project_id"
                " WHERE p.project_key = %s AND f.filename = %s"
                " AND (%s::text IS NULL OR r.run_id = %s)"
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
                " SELECT r.id AS run_pk FROM runs r"
                " JOIN projects p ON p.id = r.project_id"
                " WHERE p.project_key = %s"
                " ORDER BY r.scanned_at DESC NULLS LAST, r.id DESC LIMIT 1)"
                " SELECT f.filename FROM project_files f"
                " JOIN latest l ON l.run_pk = f.run_id"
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
                " SELECT DISTINCT ON (r.project_id) r.id AS run_pk, r.project_id"
                " FROM runs r"
                " ORDER BY r.project_id, r.scanned_at DESC NULLS LAST, r.id DESC)"
                " SELECT p.project_key, f.filename"
                " FROM latest l"
                " JOIN projects p ON p.id = l.project_id"
                " JOIN project_files f ON f.run_id = l.run_pk"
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


# Логин: буквы, цифры и _ . - @. Кавычки, точка с запятой, пробелы и
# комментарии недопустимы: это дополнительная защита от SQL-инъекций
# вместе с параметризованными запросами.
USERNAME_PATTERN = re.compile(r"^[A-Za-zА-Яа-яЁё0-9_.@-]{2,50}$")


def is_valid_username(username):
    return isinstance(username, str) and bool(USERNAME_PATTERN.fullmatch(username))


def _clean_role(role):
    role = (role or "user").strip().lower()
    if role not in ROLE_CODES:
        raise ValueError(f"Неизвестная роль: {role}")
    return role


def _clean_plan(plan):
    plan = (plan or DEFAULT_PLAN).strip().lower()
    if not plan:
        raise ValueError("Укажите код тарифа")
    return plan


def list_plans(include_admin=False):
    """Тарифы. Скрытый тариф администраторов отдаётся только по запросу админа."""
    query = (
        "SELECT code, title, max_repos, price_rub, target_segment,"
        " admin_only, unlimited FROM plans"
    )
    if not include_admin:
        query += " WHERE NOT admin_only"
    query += " ORDER BY price_rub, id"
    with _lock:
        with connect() as db:
            rows = db.execute(query).fetchall()
    return [
        {
            "code": row["code"],
            "title": row["title"],
            "max_repos": row["max_repos"],
            "price_rub": row["price_rub"],
            "target_segment": row["target_segment"],
            "admin_only": bool(row["admin_only"]),
            "unlimited": bool(row["unlimited"]),
        }
        for row in rows
    ]


_PLAN_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def _plan_code_from_title(title):
    """Делает код тарифа из названия: латиница, цифры и дефис."""
    parts = []
    for ch in title.lower():
        if ch.isascii() and ch.isalnum():
            parts.append(ch)
        elif ch in _PLAN_TRANSLIT:
            parts.append(_PLAN_TRANSLIT[ch])
        else:
            parts.append("-")
    code = "".join(parts).strip("-")
    while "--" in code:
        code = code.replace("--", "-")
    code = code[:30].strip("-")
    return code or "plan"


def create_plan(code, title, max_repos, price_rub=0, target_segment="", actor_id=None):
    """Создаёт новый тариф и возвращает его поля."""
    code = (code or "").strip().lower()
    if code and (
        len(code) > 40
        or not code.isascii()
        or not all(ch.isalnum() or ch in "_-" for ch in code)
    ):
        raise ValueError(
            "Код тарифа: латинские буквы, цифры, дефис или подчёркивание"
        )
    title = (title or "").strip()
    if not title:
        raise ValueError("Укажите название тарифа")
    if len(title) > 100:
        raise ValueError("Название тарифа длиннее 100 символов")
    try:
        max_repos = int(max_repos)
        price_rub = int(price_rub or 0)
    except (TypeError, ValueError):
        raise ValueError("Лимит и цена должны быть целыми числами")
    if max_repos < 0:
        raise ValueError("Лимит репозиториев не может быть отрицательным")
    if price_rub < 0:
        raise ValueError("Цена не может быть отрицательной")
    target_segment = (target_segment or "").strip()
    if len(target_segment) > 200:
        raise ValueError("Целевой сегмент длиннее 200 символов")
    with _lock:
        with connect() as db:
            if not code:
                base = _plan_code_from_title(title)
                code = base
                number = 2
                while db.execute(
                    "SELECT id FROM plans WHERE code = %s", (code,)
                ).fetchone() is not None:
                    code = f"{base}-{number}"
                    number += 1
            else:
                exists = db.execute(
                    "SELECT id FROM plans WHERE code = %s", (code,)
                ).fetchone()
                if exists is not None:
                    raise ValueError("Тариф с таким кодом уже есть")
            row = db.execute(
                "INSERT INTO plans (code, title, max_repos, price_rub,"
                " target_segment) VALUES (%s, %s, %s, %s, %s)"
                " RETURNING code, title, max_repos, price_rub, target_segment",
                (code, title, max_repos, price_rub, target_segment),
            ).fetchone()
            _audit(
                db,
                actor_id,
                "plan.create",
                "plan",
                code,
                {
                    "title": title,
                    "max_repos": max_repos,
                    "price_rub": price_rub,
                    "target_segment": target_segment,
                },
            )
    return dict(row)


def update_plan(code, title, max_repos, price_rub=0, target_segment="", actor_id=None):
    """Изменяет поля тарифа. Код тарифа не меняется."""
    code = (code or "").strip().lower()
    title = (title or "").strip()
    if not title:
        raise ValueError("Укажите название тарифа")
    if len(title) > 100:
        raise ValueError("Название тарифа длиннее 100 символов")
    try:
        max_repos = int(max_repos)
        price_rub = int(price_rub or 0)
    except (TypeError, ValueError):
        raise ValueError("Лимит и цена должны быть целыми числами")
    if max_repos < 0:
        raise ValueError("Лимит репозиториев не может быть отрицательным")
    if price_rub < 0:
        raise ValueError("Цена не может быть отрицательной")
    target_segment = (target_segment or "").strip()
    if len(target_segment) > 200:
        raise ValueError("Целевой сегмент длиннее 200 символов")
    with _lock:
        with connect() as db:
            current = db.execute(
                "SELECT admin_only FROM plans WHERE code = %s", (code,)
            ).fetchone()
            if current is None:
                raise ValueError("Тариф не найден")
            if current["admin_only"]:
                raise ValueError("Тариф администратора изменить нельзя")
            row = db.execute(
                "UPDATE plans SET title = %s, max_repos = %s, price_rub = %s,"
                " target_segment = %s WHERE code = %s"
                " RETURNING code, title, max_repos, price_rub, target_segment",
                (title, max_repos, price_rub, target_segment, code),
            ).fetchone()
            if row is None:
                raise ValueError("Тариф не найден")
            _audit(
                db,
                actor_id,
                "plan.update",
                "plan",
                code,
                {
                    "title": title,
                    "max_repos": max_repos,
                    "price_rub": price_rub,
                    "target_segment": target_segment,
                },
            )
    return dict(row)


def delete_plan(code, actor_id=None):
    """Удаляет тариф, если он не используется компаниями и не попал в историю."""
    code = (code or "").strip().lower()
    with _lock:
        with connect() as db:
            row = db.execute(
                "SELECT id, title, admin_only FROM plans WHERE code = %s", (code,)
            ).fetchone()
            if row is None:
                raise ValueError("Тариф не найден")
            if row["admin_only"]:
                raise ValueError("Тариф администратора удалить нельзя")
            if code == DEFAULT_PLAN:
                raise ValueError("Базовый тариф Free удалить нельзя")
            companies = db.execute(
                "SELECT COUNT(*) AS count FROM companies WHERE plan_id = %s",
                (row["id"],),
            ).fetchone()["count"]
            if companies:
                raise ValueError(
                    f"Тариф используют компании: {companies}."
                    " Сначала смените им тариф"
                )
            history = db.execute(
                "SELECT COUNT(*) AS count FROM company_plan_history"
                " WHERE plan_id = %s",
                (row["id"],),
            ).fetchone()["count"]
            if history:
                raise ValueError(
                    "Тариф есть в истории смены тарифов. Удалить его нельзя"
                )
            db.execute("DELETE FROM plans WHERE id = %s", (row["id"],))
            _audit(
                db, actor_id, "plan.delete", "plan", code,
                {"title": row["title"]},
            )
    return {"deleted": code}


def create_user(
    username, password, role="user", plan=None, actor_id=None,
    company_id=None, company_name=None,
):
    """Создаёт пользователя. Компания — существующая или новая с названием.

    Администратор всегда получает личную компанию со скрытым безлимитным
    тарифом «admin». Обычному пользователю этот тариф назначить нельзя.
    """
    username = (username or "").strip()
    if not is_valid_username(username):
        raise ValueError("Логин: 2–50 символов, буквы, цифры и _ . - @")
    role = _clean_role(role)
    with _lock:
        with connect() as db:
            role_id = _role_id(db, role)
            if role == "admin":
                if company_id is not None:
                    raise ValueError("Администратор получает личную компанию")
                admin_plan = _plan_row(db, ADMIN_PLAN)
                if admin_plan is None:
                    raise ValueError("Не найден тариф администратора")
                company_plan_id = admin_plan["id"]
                company_id = _create_company(
                    db, company_name or username, company_plan_id
                )
                new_company = True
            elif company_id is not None:
                if plan is not None:
                    raise ValueError("Тариф задаётся для новой компании")
                exists = db.execute(
                    "SELECT c.id, p.admin_only FROM companies c"
                    " JOIN plans p ON p.id = c.plan_id WHERE c.id = %s",
                    (company_id,),
                ).fetchone()
                if exists is None:
                    raise ValueError("Компания не найдена")
                if exists["admin_only"]:
                    raise ValueError(
                        "В компанию администратора нельзя добавить пользователя"
                    )
                company_plan_id = None
                new_company = False
            else:
                plan_code = _clean_plan(plan)
                company_plan = _plan_row(db, plan_code)
                if company_plan is None:
                    raise ValueError(f"Неизвестный тариф: {plan_code}")
                if company_plan["admin_only"]:
                    raise ValueError(
                        "Тариф администратора можно назначить только администратору"
                    )
                company_plan_id = company_plan["id"]
                company_id = _create_company(
                    db, company_name or username, company_plan_id
                )
                new_company = True
            row = db.execute(
                "INSERT INTO users (username, password_hash, role_id,"
                " company_id, created_at)"
                " VALUES (%s, %s, %s, %s, %s) RETURNING id, username",
                (
                    username,
                    hash_password(password),
                    role_id,
                    company_id,
                    now_iso(),
                ),
            ).fetchone()
            if new_company:
                _remember_plan(db, company_id, company_plan_id, actor_id)
            company = db.execute(
                "SELECT c.name, p.code AS plan_code FROM companies c"
                " JOIN plans p ON p.id = c.plan_id WHERE c.id = %s",
                (company_id,),
            ).fetchone()
            _audit(
                db,
                actor_id,
                "user.create",
                "user",
                row["id"],
                {
                    "username": row["username"],
                    "role": role,
                    "plan": company["plan_code"],
                    "company_id": company_id,
                    "company_name": company["name"],
                },
            )
    plan_info = next(
        (
            p
            for p in list_plans(include_admin=True)
            if p["code"] == company["plan_code"]
        ),
        None,
    )
    return {
        "id": row["id"],
        "username": row["username"],
        "role": role,
        "plan": plan_info,
        "company": {"id": company_id, "name": company["name"]},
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
                "SELECT u.id, u.username, r.code AS role, s.expires_at,"
                " u.company_id, co.name AS company_name, "
                + PLAN_SELECT
                + ", " + USED_REPOS_SELECT + " AS used_repos"
                " FROM sessions s"
                " JOIN users u ON u.id = s.user_id"
                " JOIN roles r ON r.id = u.role_id "
                + PLAN_JOIN
                + USED_REPOS_JOIN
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


def list_companies():
    """Компании с тарифом и числом сотрудников."""
    with _lock:
        with connect() as db:
            rows = db.execute(
                "SELECT c.id, c.name, p.code AS plan_code,"
                " p.title AS plan_title, p.max_repos AS max_repos,"
                " p.admin_only AS admin_only, p.unlimited AS unlimited,"
                " (SELECT COUNT(*) FROM users u"
                "  WHERE u.company_id = c.id) AS users_count"
                " FROM companies c JOIN plans p ON p.id = c.plan_id"
                " ORDER BY c.id"
            ).fetchall()
    return [_company_row_to_dict(row) for row in rows]


def _company_row_to_dict(row):
    return {
        "id": row["id"],
        "name": row["name"],
        "plan_code": row["plan_code"],
        "plan_title": row["plan_title"],
        "max_repos": row["max_repos"],
        "admin_only": bool(row.get("admin_only")),
        "unlimited": bool(row.get("unlimited")),
        "users_count": row["users_count"],
    }


_COMPANY_SELECT = (
    "SELECT c.id, c.name, p.code AS plan_code,"
    " p.title AS plan_title, p.max_repos AS max_repos,"
    " p.admin_only AS admin_only, p.unlimited AS unlimited,"
    " (SELECT COUNT(*) FROM users u"
    "  WHERE u.company_id = c.id) AS users_count"
    " FROM companies c JOIN plans p ON p.id = c.plan_id"
)


def get_company(company_id):
    """Компания с тарифом и числом сотрудников."""
    with _lock:
        with connect() as db:
            row = db.execute(
                _COMPANY_SELECT + " WHERE c.id = %s", (company_id,)
            ).fetchone()
    return _company_row_to_dict(row) if row else None


def create_company(name, plan=None, actor_id=None):
    """Создаёт компанию с тарифом."""
    name = _clean_company_name(name)
    plan_code = _clean_plan(plan)
    with _lock:
        with connect() as db:
            plan_row = _plan_row(db, plan_code)
            if plan_row is None:
                raise ValueError(f"Неизвестный тариф: {plan_code}")
            if plan_row["admin_only"]:
                raise ValueError(
                    "Тариф администратора назначается только администратору"
                )
            plan_id = plan_row["id"]
            company_id = _create_company(db, name, plan_id)
            _remember_plan(db, company_id, plan_id, actor_id)
            _audit(
                db,
                actor_id,
                "company.create",
                "company",
                company_id,
                {"name": name, "plan": plan_code},
            )
    return get_company(company_id)


def update_company(company_id, name=None, plan=None, actor_id=None):
    """Переименовывает компанию и меняет её тариф."""
    new_name = _clean_company_name(name) if name is not None else None
    new_plan = _clean_plan(plan) if plan is not None else None
    with _lock:
        with connect() as db:
            row = db.execute(
                "SELECT c.id, c.name, c.plan_id, p.code AS plan_code,"
                " p.admin_only AS admin_only"
                " FROM companies c JOIN plans p ON p.id = c.plan_id"
                " WHERE c.id = %s",
                (company_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Компания не найдена")
            plan_id = row["plan_id"]
            if new_plan is not None and new_plan != row["plan_code"]:
                if row["admin_only"]:
                    raise ValueError("Тариф администратора изменить нельзя")
                plan_row = _plan_row(db, new_plan)
                if plan_row is None:
                    raise ValueError(f"Неизвестный тариф: {new_plan}")
                if plan_row["admin_only"]:
                    raise ValueError(
                        "Тариф администратора назначается только администратору"
                    )
                plan_id = plan_row["id"]
            final_name = new_name if new_name is not None else row["name"]
            changed = final_name != row["name"] or plan_id != row["plan_id"]
            if changed:
                db.execute(
                    "UPDATE companies SET name = %s, plan_id = %s,"
                    " updated_at = now() WHERE id = %s",
                    (final_name, plan_id, company_id),
                )
            if plan_id != row["plan_id"]:
                _remember_plan(db, company_id, plan_id, actor_id)
            if changed:
                _audit(
                    db,
                    actor_id,
                    "company.update",
                    "company",
                    company_id,
                    {"name": final_name, "plan": new_plan or row["plan_code"]},
                )
    return get_company(company_id)


def list_users():
    with _lock:
        with connect() as db:
            rows = db.execute(
                "SELECT u.id, u.username, r.code AS role, r.title AS role_title,"
                " u.created_at, u.company_id, co.name AS company_name,"
                " COALESCE(ss.active_sessions, 0) AS active_sessions, "
                + USED_REPOS_SELECT
                + " AS used_repos, "
                + PLAN_SELECT
                + " FROM users u JOIN roles r ON r.id = u.role_id "
                + PLAN_JOIN
                + USED_REPOS_JOIN
                + " LEFT JOIN ("
                " SELECT user_id, COUNT(*) AS active_sessions FROM sessions"
                " WHERE expires_at > now() GROUP BY user_id"
                ") ss ON ss.user_id = u.id"
                " ORDER BY u.id"
            ).fetchall()
    result = []
    for row in rows:
        item = {
            "id": row["id"],
            "username": row["username"],
            "role": row["role"],
            "role_title": row["role_title"],
            "company": {"id": row["company_id"], "name": row["company_name"]},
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
                " u.created_at, u.company_id, co.name AS company_name, "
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
    """Меняет роль. Администратор получает личную компанию с тарифом «admin»,
    обычный пользователь — без админ-тарифа."""
    role = _clean_role(role)
    with _lock:
        with connect() as db:
            before = db.execute(
                "SELECT u.username, r.code AS role, u.company_id,"
                " p.admin_only AS company_admin_only"
                " FROM users u JOIN roles r ON r.id = u.role_id"
                " LEFT JOIN companies s ON s.id = u.company_id"
                " LEFT JOIN plans p ON p.id = s.plan_id"
                " WHERE u.id = %s",
                (user_id,),
            ).fetchone()
            if before is None:
                return None
            role_id = _role_id(db, role)
            db.execute(
                "UPDATE users SET role_id = %s, updated_at = now()"
                " WHERE id = %s",
                (role_id, user_id),
            )
            company_id = before["company_id"]
            old_company_id = company_id
            if role == "admin" and not before["company_admin_only"]:
                admin_plan = _plan_row(db, ADMIN_PLAN)
                if admin_plan is None:
                    raise ValueError("Не найден тариф администратора")
                company_id = _create_company(
                    db, before["username"], admin_plan["id"]
                )
                db.execute(
                    "UPDATE users SET company_id = %s WHERE id = %s",
                    (company_id, user_id),
                )
                _remember_plan(db, company_id, admin_plan["id"], actor_id)
            elif role != "admin" and before["company_admin_only"]:
                free_plan = _plan_row(db, DEFAULT_PLAN)
                company_id = _create_company(
                    db, before["username"], free_plan["id"]
                )
                db.execute(
                    "UPDATE users SET company_id = %s WHERE id = %s",
                    (company_id, user_id),
                )
                _remember_plan(db, company_id, free_plan["id"], actor_id)
            elif company_id is None:
                default_plan = _plan_row(db, DEFAULT_PLAN)
                company_id = _create_company(
                    db, before["username"], default_plan["id"]
                )
                db.execute(
                    "UPDATE users SET company_id = %s WHERE id = %s",
                    (company_id, user_id),
                )
                _remember_plan(db, company_id, default_plan["id"], actor_id)
            # Личная компания со старым тарифом без участников не нужна.
            if old_company_id is not None and old_company_id != company_id:
                db.execute(
                    "DELETE FROM companies s WHERE s.id = %s AND NOT EXISTS ("
                    " SELECT 1 FROM users u WHERE u.company_id = s.id)",
                    (old_company_id,),
                )
            if before["role"] != role:
                _audit(
                    db,
                    actor_id,
                    "user.role",
                    "user",
                    user_id,
                    {"from": before["role"], "to": role},
                )
    return {"id": user_id, "username": before["username"], "role": role}

def update_user_plan(user_id, plan, actor_id=None):
    plan = _clean_plan(plan)
    with _lock:
        with connect() as db:
            plan_row = _plan_row(db, plan)
            if plan_row is None:
                raise ValueError(f"Неизвестный тариф: {plan}")
            if plan_row["admin_only"]:
                raise ValueError(
                    "Тариф администратора можно назначить только администратору"
                )
            plan_id = plan_row["id"]
            row = db.execute(
                "SELECT u.id, u.username, r.code AS role,"
                " s.plan_id AS current_plan_id,"
                " p.admin_only AS company_admin_only"
                " FROM users u JOIN roles r ON r.id = u.role_id"
                " LEFT JOIN companies s ON s.id = u.company_id"
                " LEFT JOIN plans p ON p.id = s.plan_id"
                " WHERE u.id = %s",
                (user_id,),
            ).fetchone()
            if row is None or row["role"] == "admin":
                return None
            if row["company_admin_only"]:
                return None
            if row["current_plan_id"] == plan_id:
                return {"id": row["id"], "username": row["username"]}
            # Тариф принадлежит компании: меняется для всех её участников.
            company_id = _ensure_company(
                db, row["id"], row["username"], plan_id
            )
            db.execute(
                "UPDATE companies SET plan_id = %s, updated_at = now()"
                " WHERE id = %s",
                (plan_id, company_id),
            )
            _remember_plan(db, company_id, plan_id, actor_id)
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
    """Запоминает проверку репозитория компанией пользователя.

    Место и доступ принадлежат компании: все её участники получают доступ
    к проекту, а место не освобождается при удалении сотрудника.
    """
    with _lock:
        with connect() as db:
            db.execute(
                "INSERT INTO company_repos (company_id, project_id)"
                " SELECT u.company_id, p.id"
                " FROM users u JOIN roles r ON r.id = u.role_id, projects p"
                " WHERE u.id = %s AND u.company_id IS NOT NULL"
                " AND r.code <> 'admin' AND p.project_key = %s"
                " ON CONFLICT (company_id, project_id) DO NOTHING",
                (user_id, project_key),
            )


def list_repo_project_keys():
    """Ключи проектов, которые занимают места по тарифу."""
    with _lock:
        with connect() as db:
            rows = db.execute(
                "SELECT DISTINCT p.project_key FROM company_repos sr"
                " JOIN projects p ON p.id = sr.project_id"
            ).fetchall()
    return [row["project_key"] for row in rows]


def release_project_repos(project_key):
    """Удаление проекта освобождает место по тарифу и закрывает доступ."""
    release_project_repos_many([project_key])


def release_project_repos_many(project_keys):
    """Освобождает места и доступы для нескольких проектов одним запросом."""
    keys = [key for key in project_keys if key]
    if not keys:
        return
    with _lock:
        with connect() as db:
            db.execute(
                "DELETE FROM company_repos sr USING projects p"
                " WHERE p.id = sr.project_id AND p.project_key = ANY(%s)",
                (keys,),
            )
            db.execute(
                "DELETE FROM company_access sa USING projects p"
                " WHERE p.id = sa.project_id AND p.project_key = ANY(%s)",
                (keys,),
            )


def user_can_scan(user_id, repo_key):
    """Проверяет лимит тарифа. Возвращает None, если можно, или данные блокировки."""
    repo_key = (repo_key or "").lower()
    with _lock:
        with connect() as db:
            row = db.execute(
                "SELECT r.code AS role, u.company_id, "
                + PLAN_SELECT
                + " FROM users u JOIN roles r ON r.id = u.role_id "
                + PLAN_JOIN
                + " WHERE u.id = %s",
                (user_id,),
            ).fetchone()
            if row is None:
                return {"reason": "Пользователь не найден"}
            if row["role"] == "admin" or row.get("plan_unlimited"):
                return None
            company_id = row["company_id"]
            # Лимит и занятые места общие на компанию: репозиторий другого
            # участника или бывшего сотрудника не новый.
            already = db.execute(
                "SELECT 1 FROM company_repos sr"
                " JOIN projects p ON p.id = sr.project_id"
                " WHERE sr.company_id = %s AND lower(p.repo) = %s LIMIT 1",
                (company_id, repo_key),
            ).fetchone()
            if already:
                return None
            used = db.execute(
                "SELECT COUNT(DISTINCT lower(p.repo)) AS count"
                " FROM company_repos sr"
                " JOIN projects p ON p.id = sr.project_id"
                " WHERE sr.company_id = %s",
                (company_id,),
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
    """Проекты, которые занимают место компании пользователя."""
    with _lock:
        with connect() as db:
            rows = db.execute(
                "SELECT p.project_key FROM company_repos sr"
                " JOIN projects p ON p.id = sr.project_id"
                " JOIN users u ON u.company_id = sr.company_id"
                " WHERE u.id = %s",
                (user_id,),
            ).fetchall()
    return {row["project_key"] for row in rows}


def accessible_project_keys(user_id):
    """Проекты, к которым есть доступ у компании пользователя."""
    with _lock:
        with connect() as db:
            rows = db.execute(
                "SELECT p.project_key FROM company_repos sr"
                " JOIN projects p ON p.id = sr.project_id"
                " WHERE sr.company_id ="
                " (SELECT company_id FROM users WHERE id = %s)"
                " UNION SELECT p.project_key FROM company_access sa"
                " JOIN projects p ON p.id = sa.project_id"
                " WHERE sa.company_id ="
                " (SELECT company_id FROM users WHERE id = %s)",
                (user_id, user_id),
            ).fetchall()
    return {row["project_key"] for row in rows}


def user_has_project_access(user_id, project_key):
    """Доступ к проекту даёт владение или выдача компании пользователя."""
    with _lock:
        with connect() as db:
            return (
                db.execute(
                    "SELECT 1 FROM users u"
                    " WHERE u.id = %s AND u.company_id IS NOT NULL AND ("
                    " EXISTS (SELECT 1 FROM company_repos sr"
                    " JOIN projects p ON p.id = sr.project_id"
                    " WHERE sr.company_id = u.company_id"
                    " AND p.project_key = %s)"
                    " OR EXISTS (SELECT 1 FROM company_access sa"
                    " JOIN projects p ON p.id = sa.project_id"
                    " WHERE sa.company_id = u.company_id"
                    " AND p.project_key = %s))",
                    (user_id, project_key, project_key),
                ).fetchone()
                is not None
            )


def user_scanned_project(user_id, project_key):
    """Занимает ли компания пользователя место за этот проект."""
    with _lock:
        with connect() as db:
            return (
                db.execute(
                    "SELECT 1 FROM company_repos sr"
                    " JOIN projects p ON p.id = sr.project_id"
                    " JOIN users u ON u.company_id = sr.company_id"
                    " WHERE u.id = %s AND p.project_key = %s",
                    (user_id, project_key),
                ).fetchone()
                is not None
            )


def user_has_repo_access(user_id, repo_key):
    """Есть ли у компании пользователя доступ к этому репозиторию."""
    repo_key = (repo_key or "").lower()
    with _lock:
        with connect() as db:
            return (
                db.execute(
                    "SELECT 1 FROM users u"
                    " WHERE u.id = %s AND u.company_id IS NOT NULL AND ("
                    " EXISTS (SELECT 1 FROM company_repos sr"
                    " JOIN projects p ON p.id = sr.project_id"
                    " WHERE sr.company_id = u.company_id"
                    " AND lower(p.repo) = %s)"
                    " OR EXISTS (SELECT 1 FROM company_access sa"
                    " JOIN projects p ON p.id = sa.project_id"
                    " WHERE sa.company_id = u.company_id"
                    " AND lower(p.repo) = %s))",
                    (user_id, repo_key, repo_key),
                ).fetchone()
                is not None
            )


def other_repo_owner_exists(user_id, repo_key):
    """Занят ли репозиторий другой компанией."""
    repo_key = (repo_key or "").lower()
    with _lock:
        with connect() as db:
            return (
                db.execute(
                    "SELECT 1 FROM company_repos sr"
                    " JOIN projects p ON p.id = sr.project_id"
                    " WHERE lower(p.repo) = %s"
                    " AND sr.company_id IS DISTINCT FROM"
                    " (SELECT company_id FROM users WHERE id = %s) LIMIT 1",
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


def _repo_access(project_key=None):
    """Доступы к проекту или ко всем проектам: компании-владельцы и выданные."""
    query = (
        "SELECT p.project_key, u.id AS user_id, u.username, r.code AS role,"
        " (o.company_id IS NOT NULL) AS owner"
        " FROM projects p"
        " JOIN ("
        "   SELECT sr.project_id, sr.company_id FROM company_repos sr"
        "   UNION"
        "   SELECT sa.project_id, sa.company_id FROM company_access sa"
        " ) acc ON acc.project_id = p.id"
        " JOIN users u ON u.company_id = acc.company_id"
        " JOIN roles r ON r.id = u.role_id"
        " LEFT JOIN company_repos o"
        "   ON o.company_id = acc.company_id AND o.project_id = p.id"
    )
    params = ()
    if project_key is not None:
        query += " WHERE p.project_key = %s"
        params = (project_key,)
    query += " ORDER BY p.project_key, owner DESC, lower(u.username)"
    with _lock:
        with connect() as db:
            rows = db.execute(query, params).fetchall()
    return [
        {
            "project_key": row["project_key"],
            "user_id": row["user_id"],
            "username": row["username"],
            "role": row["role"],
            "owner": row["owner"],
        }
        for row in rows
    ]


def _access_entry(row):
    return {
        "user_id": row["user_id"],
        "username": row["username"],
        "role": row["role"],
        "owner": row["owner"],
    }


def list_repo_access(project_key):
    """Кто имеет доступ к проекту: участники компаний-владельцев и получивших доступ."""
    return [_access_entry(row) for row in _repo_access(project_key)]


def list_all_repo_access():
    """Доступы сразу ко всем проектам одним запросом: {project_key: [...]}."""
    result = {}
    for row in _repo_access():
        result.setdefault(row["project_key"], []).append(_access_entry(row))
    return result


def grant_repo_access(project_key, user_id, actor_id=None):
    """Выдаёт компании пользователя доступ к проекту."""
    with _lock:
        with connect() as db:
            company = db.execute(
                "SELECT company_id FROM users WHERE id = %s", (user_id,)
            ).fetchone()
            if company is None or company["company_id"] is None:
                return False
            company_id = company["company_id"]
            owns = db.execute(
                "SELECT 1 FROM company_repos sr"
                " JOIN projects p ON p.id = sr.project_id"
                " WHERE sr.company_id = %s AND p.project_key = %s",
                (company_id, project_key),
            ).fetchone()
            if owns:
                return True
            project = db.execute(
                "SELECT id FROM projects WHERE project_key = %s", (project_key,)
            ).fetchone()
            if project is None:
                return False
            target = db.execute(
                "SELECT username FROM users WHERE id = %s", (user_id,)
            ).fetchone()
            target_name = target["username"] if target else None
            db.execute(
                "INSERT INTO company_access"
                " (project_id, company_id, granted_by)"
                " VALUES (%s, %s, %s)"
                " ON CONFLICT (project_id, company_id) DO UPDATE SET"
                " granted_by = EXCLUDED.granted_by, granted_at = now()",
                (project["id"], company_id, actor_id),
            )
            details = {
                "user_id": user_id,
                "username": target_name,
                "company_id": company_id,
            }
            _audit(
                db, actor_id, "repo.access_grant", "project", project_key, details
            )
            _project_action(
                db, project["id"], "repo.access_grant", actor_id, details=details
            )
    return True


def revoke_repo_access(project_key, user_id, actor_id=None):
    """Забирает у компании пользователя выданный доступ к проекту."""
    with _lock:
        with connect() as db:
            row = db.execute(
                "DELETE FROM company_access sa"
                " USING users u, projects p"
                " WHERE u.id = %s AND sa.company_id = u.company_id"
                " AND p.id = sa.project_id AND p.project_key = %s"
                " RETURNING sa.company_id, sa.project_id",
                (user_id, project_key),
            ).fetchone()
            if row is None:
                return False
            target = db.execute(
                "SELECT username FROM users WHERE id = %s", (user_id,)
            ).fetchone()
            details = {
                "user_id": user_id,
                "username": target["username"] if target else None,
                "company_id": row["company_id"],
            }
            _audit(
                db, actor_id, "repo.access_revoke", "project", project_key, details
            )
            _project_action(
                db, row["project_id"], "repo.access_revoke", actor_id,
                details=details,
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
            # Компания без участников больше не нужна: её места и доступы
            # уходят каскадом. Общие компании с другими участниками остаются.
            db.execute(
                "DELETE FROM companies s WHERE NOT EXISTS ("
                " SELECT 1 FROM users u WHERE u.company_id = s.id)"
            )
    return True


def list_plan_history(user_id, limit=50):
    """История тарифов компании пользователя: последняя запись первой."""
    with _lock:
        with connect() as db:
            rows = db.execute(
                "SELECT h.id, h.changed_at, p.code AS plan_code,"
                " p.title AS plan_title, a.username AS changed_by_name"
                " FROM company_plan_history h"
                " JOIN users u ON u.company_id = h.company_id"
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
