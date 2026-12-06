#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Авторизация дашборда: пользователи и сессии в маленькой базе SQLite.

База лежит в data/auth.db (каталог ./data смонтирован в контейнеры), поэтому
переживает перезапуск. Пароли хранятся как PBKDF2-SHA256 с солью, сессии — как
SHA-256 от случайного токена; сам токен уходит в браузер в HttpOnly-cookie.
"""

import hashlib
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "data" / "auth.db"

COOKIE_NAME = "tdm_session"
SESSION_TTL_HOURS = 24 * 7
PBKDF2_ROUNDS = 200_000

_lock = threading.Lock()


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=15)
    connection.row_factory = sqlite3.Row
    return connection


def init_db():
    with _lock, connect() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS sessions_user_id ON sessions(user_id);
            """
        )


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
    with _lock, connect() as db:
        return db.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def user_exists(username):
    with _lock, connect() as db:
        return (
            db.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone()
            is not None
        )


def change_password(user_id, current_password, new_password, keep_token=None):
    """Меняет пароль, если текущий указан верно; остальные сессии сбрасываются."""
    with _lock, connect() as db:
        row = db.execute(
            "SELECT password_hash FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if row is None:
            return False
        if not verify_password(current_password, row["password_hash"]):
            return False

        db.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (hash_password(new_password), user_id),
        )
        # Текущая сессия остаётся, все остальные входы закрываются.
        if keep_token:
            db.execute(
                "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                (user_id, token_hash(keep_token)),
            )
        else:
            db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        return True


def create_user(username, password):
    with _lock, connect() as db:
        db.execute(
            "INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
            (username, hash_password(password), now_iso()),
        )
        return db.execute(
            "SELECT id, username FROM users WHERE username = ?", (username,)
        ).fetchone()


def set_credentials(username, password):
    """Создаёт пользователя или обновляет его пароль."""
    with _lock, connect() as db:
        exists = db.execute(
            "SELECT id FROM users WHERE username = ?", (username,)
        ).fetchone()

        if exists is None:
            db.execute(
                "INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
                (username, hash_password(password), now_iso()),
            )
        else:
            db.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (hash_password(password), exists["id"]),
            )
            # старые сессии с прежним паролем больше не действуют
            db.execute("DELETE FROM sessions WHERE user_id = ?", (exists["id"],))


def authenticate(username, password):
    with _lock, connect() as db:
        row = db.execute(
            "SELECT id, username, password_hash FROM users WHERE username = ?",
            (username,),
        ).fetchone()

    if row is None:
        # Считаем хеш впустую, чтобы время ответа не выдавало существование логина.
        verify_password(password, hash_password("dummy"))
        return None
    if not verify_password(password, row["password_hash"]):
        return None
    return {"id": row["id"], "username": row["username"]}


def token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(user_id):
    token = secrets.token_urlsafe(32)
    expires_at = (
        datetime.now(timezone.utc) + timedelta(hours=SESSION_TTL_HOURS)
    ).isoformat(timespec="seconds")

    with _lock, connect() as db:
        db.execute("DELETE FROM sessions WHERE expires_at <= ?", (now_iso(),))
        db.execute(
            "INSERT INTO sessions (token_hash, user_id, created_at, expires_at)"
            " VALUES (?, ?, ?, ?)",
            (token_hash(token), user_id, now_iso(), expires_at),
        )

    return token


def session_user(token):
    if not token:
        return None

    with _lock, connect() as db:
        row = db.execute(
            "SELECT u.id, u.username, s.expires_at FROM sessions s"
            " JOIN users u ON u.id = s.user_id"
            " WHERE s.token_hash = ?",
            (token_hash(token),),
        ).fetchone()

    if row is None:
        return None
    if row["expires_at"] <= now_iso():
        delete_session(token)
        return None
    return {"id": row["id"], "username": row["username"]}


def delete_session(token):
    if not token:
        return
    with _lock, connect() as db:
        db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),))
