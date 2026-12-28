#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HTTP API для дашборда: проверка репозитория и статус задачи.

Работает в том же образе, что и пайплайн, и переиспользует его функции:
clone -> SonarQube -> GigaChat. Задачи выполняются в фоновом потоке,
состояние хранится в памяти процесса, одновременно идёт одна проверка.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, Field

import auth
import main as pipeline

pipeline.load_env_file(pipeline.BASE_DIR / ".env")

API_DOCS = (os.environ.get("API_DOCS") or "").strip().lower() in ("1", "true", "yes")
app = FastAPI(
    title="TechDebtManager API",
    version="1.0.0",
    docs_url="/docs" if API_DOCS else None,
    redoc_url=None,
    openapi_url="/openapi.json" if API_DOCS else None,
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Cache-Control", "no-store")
    return response


COOKIE_SECURE = (os.environ.get("AUTH_COOKIE_SECURE") or "").strip().lower() in (
    "1",
    "true",
    "yes",
)

AUTH_USERNAME = (os.environ.get("AUTH_USERNAME") or "Admin").strip() or "Admin"
# Пароль не хранится в коде: если AUTH_PASSWORD не задан, он генерируется при
# создании учётной записи и печатается в лог API.
AUTH_PASSWORD = (os.environ.get("AUTH_PASSWORD") or "").strip()


def bootstrap_auth():
    """Гарантирует, что в базе есть учётная запись из AUTH_USERNAME / AUTH_PASSWORD."""
    auth.init_db()

    # Пароль из .env задаёт только первый вход; сменённый в дашборде пароль
    # при перезапуске не перезаписывается.
    if auth.user_exists(AUTH_USERNAME):
        return

    password = AUTH_PASSWORD
    if not password:
        password = secrets.token_urlsafe(12)

    auth.set_credentials(AUTH_USERNAME, password, role="admin")
    print(f"[auth] Учётная запись {AUTH_USERNAME} готова (администратор)", flush=True)
    if not AUTH_PASSWORD:
        print(f"[auth] Сгенерирован пароль: {password}", flush=True)


bootstrap_auth()

# Цель SLA: одна проверка должна занимать не больше 15 минут.
CHECK_SLA_SECONDS = int(os.environ.get("CHECK_SLA_SECONDS") or 900)
_scheduler_thread = None
_scheduler_stop = threading.Event()


_jobs = {}
_cancel_events = {}
_lock = threading.RLock()
_active_job_id = None

# Проекты, проверки и файлы отчётов хранятся в PostgreSQL.
PROJECTS_HISTORY_LIMIT = 50
# Цель пилота: Change lead time должен снизиться на 15% и более после внедрения рекомендаций.
CHANGE_LEAD_TIME_TARGET_PERCENT = -15.0
COMPARISON_FILENAME = "comparison.json"
SNAPSHOT_FILENAME = "metrics_snapshot.json"
# Метрики для сравнения «до/после»: (ключ, группа снимка, направление улучшения).
COMPARISON_METRICS = (
    ("issues", "metrics", "down"),
    ("bugs", "metrics", "down"),
    ("code_smells", "metrics", "down"),
    ("vulnerabilities", "metrics", "down"),
    ("coverage", "metrics", "up"),
    ("sqale_index", "metrics", "down"),
    ("duplicated_lines_density", "metrics", "down"),
    ("open_issues", "repo_metrics", "down"),
    ("commits_last_90_days", "repo_metrics", "up"),
    ("active_authors_last_90_days", "repo_metrics", "up"),
    ("contributors", "repo_metrics", "up"),
)
# Ключ проекта вместе с веткой должен оставаться читаемым; длиннее — убираем
# префикс TechDebtManager из начала названия.
PROJECT_KEY_MAX = 100
# Ветка в ключе проекта: <проект>-<владелец>-<репозиторий>--<ветка>.
BRANCH_SEPARATOR = "--"


class CheckRequest(BaseModel):
    repo_url: str = Field(min_length=8, max_length=500)
    branch: str | None = Field(default=None, max_length=200)
    git_token: str | None = Field(default=None, max_length=500)
    # Повторная проверка: ключ проекта из истории, чтобы результат лёг в ту же папку.
    project_key: str | None = Field(default=None, max_length=120)
    # Сборка .NET (dotnet build): переключатель доступен только администратору.
    allow_dotnet_build: bool | None = None


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def update_job(job_id, **fields):
    with _lock:
        if job_id in _jobs:
            _jobs[job_id].update(fields)


def ensure_not_cancelled(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise pipeline.JobCancelled("Проверка отменена")


def sanitize_project_key(*parts):
    joined = "-".join(str(part).strip() for part in parts if part and str(part).strip())
    return re.sub(r"[^A-Za-z0-9_.:-]+", "-", joined).strip("-.")


def project_key_for(owner, repo, branch=None):
    """Ключ проекта SonarQube с названием ветки.

    Без ветки в ключе проверка другой ветки перезаписывала бы проект
    в SonarQube. Слишком длинное имя теряет префикс TechDebtManager.
    """
    base = (pipeline.read_setting("PROJECT_KEY", pipeline.DEFAULT_PROJECT_KEY) or "").strip()
    base = base or pipeline.DEFAULT_PROJECT_KEY
    branch_part = sanitize_project_key(branch) if branch else ""

    def build(prefix):
        name = sanitize_project_key(prefix, owner, repo) if prefix else sanitize_project_key(owner, repo)
        return f"{name}{BRANCH_SEPARATOR}{branch_part}" if branch_part else name

    key = build(base)
    if len(key) > PROJECT_KEY_MAX:
        key = build(None)
    if len(key) > PROJECT_KEY_MAX:
        key = key[:PROJECT_KEY_MAX].strip("-.")
    return key or pipeline.DEFAULT_PROJECT_KEY


def is_known_project_key(project_key):
    """Наш ли это ключ проекта: префикс + владелец + репозиторий (+ ветка)."""
    if not project_key or safe_dir_name(project_key) != project_key:
        return False
    if project_key.startswith(f"{project_prefix()}-"):
        return True
    # Длинные имена теряют префикс, поэтому узнаём их по виду ключа.
    return project_key.count("-") >= 2


def safe_dir_name(project_key):
    return re.sub(r"[^A-Za-z0-9_.:-]+", "-", project_key).strip("-.") or "project"


def read_projects_index():
    """Список ранее просканированных проектов (сначала самые свежие)."""
    return auth.list_projects(PROJECTS_HISTORY_LIMIT)


def read_hidden_projects():
    return auth.list_hidden_projects()


def write_hidden_projects(keys):
    auth.set_hidden_projects(keys)


def hide_project(project_key):
    keys = read_hidden_projects()
    if project_key not in keys:
        keys.append(project_key)
    write_hidden_projects(keys)


def unhide_project(project_key):
    keys = read_hidden_projects()
    if project_key in keys:
        write_hidden_projects([key for key in keys if key != project_key])


def read_project_runs(project_key):
    return auth.list_project_runs(project_key, PROJECTS_HISTORY_LIMIT)


def new_run_id(existing_runs=()):
    """Идентификатор проверки: время в UTC, без двоеточий."""
    base = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
    used = {item.get("run") for item in existing_runs if isinstance(item, dict)}
    run_id = base
    attempt = 2
    while run_id in used:
        run_id = f"{base}-{attempt}"
        attempt += 1
    return run_id


def _as_number(value):
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return int(number) if number.is_integer() else round(number, 2)


def snapshot_from_sonar_payload(payload, issues_count=None, captured_at=None):
    """Короткий снимок метрик проверки для сравнения «до/после».

    Change lead time — среднее время от создания PR/MR до слияния (часы)
    из GitHub/GitLab API; null, если в репозитории нет данных о merge.
    """
    payload = payload if isinstance(payload, dict) else {}
    values = {}
    for item in payload.get("metrics") or []:
        if isinstance(item, dict) and item.get("key"):
            values[item["key"]] = item.get("value")
    repo = payload.get("repo_metrics") if isinstance(payload.get("repo_metrics"), dict) else {}
    if issues_count is None:
        issues_count = len(payload.get("issues") or [])
    pull_requests = repo.get("pull_requests_recent")
    if pull_requests is None:
        pull_requests = repo.get("merge_requests_recent")
    open_pull_requests = repo.get("open_pull_requests_recent")
    if open_pull_requests is None:
        open_pull_requests = repo.get("open_merge_requests_recent")

    return {
        "captured_at": captured_at or now(),
        "change_lead_time_hours": _as_number(repo.get("avg_merge_hours")),
        "metrics": {
            "issues": _as_number(issues_count),
            "bugs": _as_number(values.get("bugs")),
            "code_smells": _as_number(values.get("code_smells")),
            "vulnerabilities": _as_number(values.get("vulnerabilities")),
            "coverage": _as_number(values.get("coverage")),
            "sqale_index": _as_number(values.get("sqale_index")),
            "ncloc": _as_number(values.get("ncloc")),
            "duplicated_lines_density": _as_number(values.get("duplicated_lines_density")),
            "alert_status": values.get("alert_status"),
        },
        "repo_metrics": {
            "open_issues": _as_number(repo.get("open_issues")),
            "commits_last_90_days": _as_number(repo.get("commits_last_90_days")),
            "active_authors_last_90_days": _as_number(repo.get("active_authors_last_90_days")),
            "contributors": _as_number(repo.get("contributors")),
            "pull_requests_recent": _as_number(pull_requests),
            "open_pull_requests_recent": _as_number(open_pull_requests),
        },
    }


def snapshot_from_directory(directory, issues_count=None, captured_at=None):
    """Снимок метрик из рабочего файла SonarQube текущей проверки."""
    path = Path(directory) / pipeline.SONAR_DATA_PATH.name
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = {}
    return snapshot_from_sonar_payload(payload, issues_count, captured_at)


def snapshot_for_previous_run(project_key, run_entry):
    """Снимок метрик прошлой проверки из файла metrics_snapshot.json."""
    if not run_entry:
        return None
    raw = auth.get_project_file(
        project_key, SNAPSHOT_FILENAME, run=run_entry.get("run")
    )
    try:
        snapshot = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        return None
    if isinstance(snapshot, dict) and isinstance(snapshot.get("metrics"), dict):
        return snapshot
    return None


def build_comparison(current_snapshot, previous_snapshot, previous_entry, current_entry):
    """Сравнение метрик двух последних проверок и цель по Change lead time (−15%)."""
    changes = []
    for key, group, direction in COMPARISON_METRICS:
        before = _as_number((previous_snapshot.get(group) or {}).get(key))
        after = _as_number((current_snapshot.get(group) or {}).get(key))
        if before is None and after is None:
            continue
        delta = None
        delta_percent = None
        if before is not None and after is not None:
            delta = round(after - before, 2)
            if before != 0:
                delta_percent = round((after - before) / abs(before) * 100, 1)
        changes.append(
            {
                "key": key,
                "before": before,
                "after": after,
                "delta": delta,
                "delta_percent": delta_percent,
                "direction": direction,
            }
        )

    lead_before = _as_number(previous_snapshot.get("change_lead_time_hours"))
    lead_after = _as_number(current_snapshot.get("change_lead_time_hours"))
    lead_delta = None
    lead_delta_percent = None
    if lead_before is not None and lead_after is not None:
        lead_delta = round(lead_after - lead_before, 2)
        if lead_before != 0:
            lead_delta_percent = round((lead_after - lead_before) / lead_before * 100, 1)

    return {
        "available": True,
        "generated_at": now(),
        "previous": {
            "run": (previous_entry or {}).get("run"),
            "scanned_at": (previous_entry or {}).get("scanned_at"),
        },
        "current": {
            "run": (current_entry or {}).get("run"),
            "scanned_at": (current_entry or {}).get("scanned_at"),
        },
        "change_lead_time": {
            "before": lead_before,
            "after": lead_after,
            "delta": lead_delta,
            "delta_percent": lead_delta_percent,
            "target_percent": CHANGE_LEAD_TIME_TARGET_PERCENT,
            "target_met": (
                lead_delta_percent is not None
                and lead_delta_percent <= CHANGE_LEAD_TIME_TARGET_PERCENT
            ),
        },
        "metrics": changes,
    }


def save_project_result(
    project_key, repo, duration_seconds, issues, repo_url=None, branch=None,
    sla_met=None, actor_id=None
):
    """Сохраняет проект, проверку и файлы отчётов в PostgreSQL."""
    existing_runs = read_project_runs(project_key)
    run_id = new_run_id(existing_runs)
    scanned_at = now()

    entry = {
        "project_key": project_key,
        "directory": safe_dir_name(project_key),
        "run": run_id,
        "repo": repo,
        "repo_url": repo_url or f"https://github.com/{repo}",
        "branch": branch,
        "scanned_at": scanned_at,
        "duration_seconds": duration_seconds,
        "sla_met": sla_met,
        "issues": issues,
    }

    # Снимок метрик этой проверки и сравнение с предыдущей («до/после»).
    snapshot = snapshot_from_directory(pipeline.DATA_DIR, issues, scanned_at)
    previous_entry = existing_runs[0] if existing_runs else None
    previous_snapshot = snapshot_for_previous_run(project_key, previous_entry)
    if previous_snapshot is not None:
        comparison = build_comparison(snapshot, previous_snapshot, previous_entry, entry)
    else:
        comparison = {
            "available": False,
            "reason": "Это первая проверка проекта — сравнивать не с чем.",
        }

    auth.save_project_entry(
        entry,
        {
            "run": run_id,
            "scanned_at": scanned_at,
            "duration_seconds": duration_seconds,
            "issues": issues,
            "sla_met": sla_met,
        },
    )

    files = {
        SNAPSHOT_FILENAME: json.dumps(snapshot, indent=2, ensure_ascii=False),
        COMPARISON_FILENAME: json.dumps(comparison, indent=2, ensure_ascii=False),
    }
    for source in (
        pipeline.SONAR_DATA_PATH,
        pipeline.SEMGREP_DATA_PATH,
        pipeline.GIGACHAT_REPORT_PATH,
        pipeline.ROADMAP_PATH,
    ):
        if source.is_file():
            files[source.name] = source.read_text(encoding="utf-8")
    auth.save_project_files(project_key, run_id, files)
    auth.record_project_action(
        project_key,
        "repo.scan",
        actor_id=actor_id,
        details={
            "run": run_id,
            "branch": branch,
            "issues": issues,
            "duration_seconds": duration_seconds,
            "sla_met": sla_met,
        },
    )
    # Новая проверка возвращает проект в историю, даже если его удаляли.
    unhide_project(project_key)
    return entry


def project_prefix():
    base = pipeline.read_setting("PROJECT_KEY", pipeline.DEFAULT_PROJECT_KEY).strip()
    return base or pipeline.DEFAULT_PROJECT_KEY


def repo_url_from_entry(entry, project_key):
    """Ссылка на репозиторий для повторной проверки (у старых записей её не было)."""
    url = (entry or {}).get("repo_url")
    if url:
        return url
    repo = (entry or {}).get("repo") or repo_from_project_key(project_key)
    if repo.startswith(("http://", "https://")):
        return repo
    return f"https://github.com/{repo}"


def repo_from_project_key(project_key):
    """TechDebtManager-owner-repo--ветка -> owner/repo (папка проекта)."""
    rest = project_key.split(BRANCH_SEPARATOR, 1)[0]
    prefix = f"{project_prefix()}-"
    if rest.startswith(prefix):
        rest = rest[len(prefix):]
    owner, _, repo = rest.partition("-")
    return f"{owner}/{repo}" if owner and repo else rest


def workspace_dir_for_project(entry, project_key):
    """Папка скачанного кода проекта: workspace/<repo> (как её создаёт clone_repository)."""
    repo = (entry or {}).get("repo") or repo_from_project_key(project_key)
    name = repo.rstrip("/").split("/")[-1]
    if not name or name in ("", ".", ".."):
        return None
    directory = (pipeline.WORKSPACE_DIR / name).resolve()
    if directory.parent != pipeline.WORKSPACE_DIR.resolve():
        return None
    return directory


def workspace_branch(entry, project_key):
    """Ветка из скачанного кода проекта, если она не сохранена в истории."""
    directory = workspace_dir_for_project(entry, project_key)
    if directory is None or not (directory / ".git").exists():
        return None
    return pipeline.git_branch_name(directory)


def delete_sonar_project(project_key):
    """Удаляет проект из SonarQube.

    Возвращает "deleted" (удалён), "missing" (его уже нет) или "unavailable"
    (SonarQube недоступен или токен не может удалять проекты).
    """
    sonar_url = pipeline.read_setting("SONAR_URL", pipeline.DEFAULT_SONAR_URL)
    sonar_token = pipeline.read_setting("SONAR_TOKEN")
    if not sonar_token:
        return "unavailable"
    try:
        pipeline.require_requests()
        response = pipeline.requests.post(
            f"{sonar_url.rstrip('/')}/api/projects/delete",
            params={"project": project_key},
            auth=(sonar_token, ""),
            timeout=10,
        )
    except pipeline.PipelineError:
        return "unavailable"
    except pipeline.requests.RequestException:
        return "unavailable"
    if response.status_code == 204:
        return "deleted"
    if response.status_code == 404:
        return "missing"
    return "unavailable"


def purge_hidden_projects():
    """Дочищает проекты, удалённые старой версией: убирает их из SonarQube и
    из базы (флаг hidden). Если в истории или в data/projects проект ещё есть,
    запись остаётся, чтобы он не появился в списке раньше времени."""
    hidden = read_hidden_projects()
    if not hidden:
        return
    remaining = []
    for key in hidden:
        if auth.get_project(key) is not None:
            remaining.append(key)
        elif delete_sonar_project(key) == "unavailable":
            remaining.append(key)
        else:
            # Проекта в SonarQube уже нет: место по тарифу свободно.
            auth.release_project_repos(key)
    if set(remaining) != set(hidden):
        write_hidden_projects(remaining)


def sonar_components():
    """Все проекты, которые уже есть в SonarQube. Без доступного SonarQube — пусто."""
    sonar_url = pipeline.read_setting("SONAR_URL", pipeline.DEFAULT_SONAR_URL)
    sonar_token = pipeline.read_setting("SONAR_TOKEN")
    if not sonar_token:
        return []
    components = []
    page = 1
    while True:
        try:
            data = pipeline.sonar_get(
                "/api/projects/search",
                sonar_url,
                sonar_token,
                {"ps": 500, "p": page},
            )
        except pipeline.PipelineError:
            # Пустой список: SonarQube недоступен, чистку мест не запускаем.
            return []
        batch = data.get("components") or []
        components.extend(batch)
        if not batch or len(components) >= data.get("total", 0):
            return components
        page += 1


def release_missing_repos(components, prefix):
    """Освобождает место по тарифу за проекты, удалённые прямо в SonarQube.

    Работает, только когда SonarQube ответил. Если он недоступен, список пуст
    и чистка не идёт: иначе пропали бы все места пользователей.
    """
    if not components:
        return
    keys = {item.get("key") for item in components if item.get("key")}
    missing = [
        key
        for key in auth.list_repo_project_keys()
        if key.startswith(prefix) and key not in keys
    ]
    auth.release_project_repos_many(missing)


def build_projects_list():
    """История проверок: сохранённые отчёты (data/projects) + все проекты из SonarQube."""
    saved = {
        item.get("project_key"): item
        for item in read_projects_index()
        if item.get("project_key")
    }
    prefix = f"{project_prefix()}-"
    purge_hidden_projects()
    hidden = set(read_hidden_projects())
    items = []
    seen = set()

    components = sonar_components()
    release_missing_repos(components, prefix)
    all_files = auth.list_project_file_names()
    all_runs = auth.list_all_project_runs()
    for component in components:
        key = component.get("key")
        if not key or not key.startswith(prefix) or key in hidden:
            continue
        seen.add(key)
        entry = saved.get(key) or {}
        files = all_files.get(key, set())
        directory = entry.get("directory") or safe_dir_name(key)
        items.append(
            {
                "project_key": key,
                "directory": directory,
                "repo": entry.get("repo") or repo_from_project_key(key),
                "repo_url": repo_url_from_entry(entry, key),
                "branch": entry.get("branch") or workspace_branch(entry, key),
                "scanned_at": entry.get("scanned_at") or component.get("lastAnalysisDate"),
                "run": entry.get("run"),
                "duration_seconds": entry.get("duration_seconds"),
                "sla_met": entry.get("sla_met"),
                "issues": entry.get("issues"),
                "has_data": "sonar_full_data.json" in files,
                "has_report": "gigachat_explanations.txt" in files,
                "runs": all_runs.get(key, []),
            }
        )

    for key, entry in saved.items():
        if key in seen or key in hidden:
            continue
        files = all_files.get(key, set())
        directory = entry.get("directory") or safe_dir_name(key)
        items.append(
            {
                "project_key": key,
                "directory": directory,
                "repo": entry.get("repo") or repo_from_project_key(key),
                "repo_url": repo_url_from_entry(entry, key),
                "branch": entry.get("branch") or workspace_branch(entry, key),
                "scanned_at": entry.get("scanned_at"),
                "run": entry.get("run"),
                "duration_seconds": entry.get("duration_seconds"),
                "sla_met": entry.get("sla_met"),
                "issues": entry.get("issues"),
                "has_data": "sonar_full_data.json" in files,
                "has_report": "gigachat_explanations.txt" in files,
                "runs": all_runs.get(key, []),
            }
        )

    items.sort(key=lambda item: item.get("scanned_at") or "", reverse=True)
    return items


def user_allows_dotnet_build(user_id):
    """Сборка .NET (dotnet build) разрешена только администратору.

    Без пользователя (вебхук, расписание) сборка запрещена.
    """
    if user_id is None:
        return False
    actor = auth.get_user(user_id)
    return bool(actor and actor.get("role") == "admin")


def resolve_dotnet_build(user_id, requested=None):
    """Итоговое решение о сборке .NET для проверки.

    Сборка идёт только у администратора. Флажок в окне проверки может её
    выключить (requested=False), но включить для обычного пользователя не может.
    """
    return user_allows_dotnet_build(user_id) and requested is not False


def run_job(
    job_id, repo_url, branch, git_token, project_key=None, cancel_event=None,
    user_id=None, repo_key=None, allow_dotnet_build=None,
):
    global _active_job_id
    started = time.monotonic()
    project_key = None
    try:
        ensure_not_cancelled(cancel_event)
        _host, owner, repo = pipeline.parse_repo_url(repo_url)

        update_job(
            job_id,
            status="running",
            stage="cloning",
            message=f"Клонирую {owner}/{repo} в workspace/",
            started_at=now(),
        )
        destination = pipeline.clone_repository(
            repo_url,
            token=git_token or "",
            branch=branch,
            force=True,
            cancel_event=cancel_event,
        )

        sonar_url = pipeline.read_setting("SONAR_URL", pipeline.DEFAULT_SONAR_URL)
        sonar_token = pipeline.read_setting("SONAR_TOKEN")
        credentials = pipeline.read_setting("GIGACHAT_CREDENTIALS")

        if not sonar_token:
            raise pipeline.PipelineError(
                "Не задан SONAR_TOKEN. Добавьте токен SonarQube в .env и перезапустите API."
            )
        if not credentials:
            raise pipeline.PipelineError(
                "Не задан GIGACHAT_CREDENTIALS. Добавьте ключ GigaChat в .env и перезапустите API."
            )

        profile = pipeline.detect_project_profile(destination)
        update_job(
            job_id,
            stage="scanning",
            message=(
                f"Тип проекта: {pipeline.sonar_profile_summary(profile)}. "
                "SonarQube проверяет код: жду сервер и запускаю sonar-scanner"
            ),
        )
        ensure_not_cancelled(cancel_event)
        if not pipeline.wait_for_sonarqube(
            sonar_url, timeout=600, cancel_event=cancel_event
        ):
            raise pipeline.PipelineError(
                f"SonarQube недоступен по адресу {sonar_url}. Проверьте сервис sonarqube."
            )

        # Ключ проекта содержит ветку: проверки разных веток ложатся в разные
        # проекты SonarQube.
        branch_name = pipeline.git_branch_name(destination) or branch
        project_key = project_key_for(owner, repo, branch_name)

        def notify_stage(stage, message):
            update_job(job_id, stage=stage, message=message)

        # Сборка .NET (dotnet build) выполняет код из репозитория. Разрешаем её
        # только при проверке пользователем с ролью «admin». Администратор может
        # выключить сборку для этой проверки флажком (allow_dotnet_build=False).
        allow_dotnet_build = resolve_dotnet_build(user_id, allow_dotnet_build)

        ensure_not_cancelled(cancel_event)
        result = pipeline.analyze_source(
            destination,
            project_key,
            sonar_url,
            sonar_token,
            cancel_event=cancel_event,
            profile=profile,
            repo_url=repo_url,
            branch=branch,
            token=git_token or "",
            sonar_timeout=600,
            notify=notify_stage,
            allow_dotnet_build=allow_dotnet_build,
        )
        payload = result["payload"]
        sonar_error = result["sonar_error"]
        issues = payload.get("issues") or []
        semgrep_issues = len(
            [item for item in issues if isinstance(item, dict) and item.get("source") == "semgrep"]
        )

        ensure_not_cancelled(cancel_event)
        if issues:
            model = pipeline.read_setting("GIGACHAT_MODEL", pipeline.DEFAULT_GIGACHAT_MODEL)
            update_job(
                job_id,
                stage="planning",
                message="ML-модель и GigaChat оценивают риски, приоритеты и строят roadmap",
            )
            pipeline.prioritize_and_build_roadmap(
                pipeline.SONAR_DATA_PATH,
                pipeline.ROADMAP_PATH,
                credentials,
                model,
                cancel_event=cancel_event,
            )
            ensure_not_cancelled(cancel_event)
            update_job(
                job_id,
                stage="analyzing",
                message="GigaChat объясняет каждый пункт и предлагает рефакторинг",
            )
            pipeline.explain_and_rank_with_gigachat(
                pipeline.SONAR_DATA_PATH,
                pipeline.GIGACHAT_REPORT_PATH,
                credentials,
                model,
                cancel_event=cancel_event,
            )
        else:
            no_issue_text = "SonarQube и Semgrep не нашли проблем в проекте.\n"
            if sonar_error:
                no_issue_text = (
                    f"SonarQube не выполнил анализ: {sonar_error}\n"
                    "Semgrep не нашёл проблем в проекте.\n"
                )
            pipeline.GIGACHAT_REPORT_PATH.write_text(no_issue_text, encoding="utf-8")
            pipeline.persist_roadmap(
                [],
                {"summary": "Проблем не найдено.", "phases": []},
                pipeline.read_setting("GIGACHAT_MODEL", pipeline.DEFAULT_GIGACHAT_MODEL),
                "empty",
            )

        ensure_not_cancelled(cancel_event)
        duration_seconds = int(round(time.monotonic() - started))
        sla_met = duration_seconds <= CHECK_SLA_SECONDS
        if not sla_met:
            pipeline.log(
                f"⚠️  Проверка превысила SLA {CHECK_SLA_SECONDS} с: {duration_seconds} с"
            )
        entry = save_project_result(
            project_key=project_key,
            repo=f"{owner}/{repo}",
            duration_seconds=duration_seconds,
            issues=len(issues),
            repo_url=repo_url,
            branch=branch_name,
            sla_met=sla_met,
            actor_id=user_id,
        )
        if user_id is not None and repo_key:
            auth.record_user_repo(user_id, repo_key, project_key)
        # Отчёт уже в базе: рабочие файлы этапов больше не нужны.
        pipeline.cleanup_stage_files()

        update_job(
            job_id,
            status="done",
            stage="done",
            message="Проверка завершена",
            finished_at=now(),
            result={
                "repo": f"{owner}/{repo}",
                "project_key": project_key,
                "directory": entry["directory"],
                "issues": len(issues),
                "semgrep_issues": semgrep_issues,
                "duration_seconds": duration_seconds,
                "sla_met": sla_met,
                "sla_limit_seconds": CHECK_SLA_SECONDS,
                "scanned_at": entry["scanned_at"],
                "branch": branch_name,
                "profile": pipeline.profile_summary(profile),
            },
        )
    except pipeline.JobCancelled:
        # Результат этой проверки не сохраняется: в базе остаётся предыдущая.
        update_job(
            job_id,
            status="cancelled",
            stage="cancelled",
            message=(
                "Проверка отменена. Предыдущий результат сохранён."
                if project_key
                else "Проверка отменена."
            ),
            error=None,
            finished_at=now(),
        )
    except pipeline.PipelineError as exc:
        update_job(job_id, status="error", message=str(exc), error=str(exc), finished_at=now())
    except Exception as exc:  # noqa: BLE001 — показываем пользователю любую ошибку запуска
        update_job(
            job_id,
            status="error",
            message=f"Непредвиденная ошибка: {exc}",
            error=str(exc),
            finished_at=now(),
        )
    finally:
        with _lock:
            _cancel_events.pop(job_id, None)
            _active_job_id = None


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=50)
    password: str = Field(min_length=1, max_length=200)


def current_user(request: Request):
    user = auth.session_user(request.cookies.get(auth.COOKIE_NAME))
    if user is None:
        raise HTTPException(status_code=401, detail="Требуется вход в систему")
    return user


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/public/plans")
def public_plans():
    """Тарифы для главной страницы: названия, лимиты и цены без входа."""
    try:
        return {"plans": auth.list_plans()}
    except Exception:
        return {"plans": []}


LOGIN_MAX_FAILURES = int(os.environ.get("LOGIN_MAX_FAILURES") or 10)
LOGIN_MAX_FAILURES_PER_IP = int(os.environ.get("LOGIN_MAX_FAILURES_PER_IP") or 30)
LOGIN_WINDOW_SECONDS = int(os.environ.get("LOGIN_WINDOW_SECONDS") or 300)
_login_failures = {}
_login_lock = threading.Lock()


def _client_ip(request):
    real_ip = (request.headers.get("x-real-ip") or "").strip()
    if real_ip:
        return real_ip
    return request.client.host if request.client else "unknown"


def _login_rate_keys(request, username):
    ip = _client_ip(request)
    return (
        (f"ip:{ip}|{username.lower()}", LOGIN_MAX_FAILURES),
        (f"ip:{ip}", LOGIN_MAX_FAILURES_PER_IP),
    )


def _prune_login_failures(key, now):
    fails = [
        stamp
        for stamp in _login_failures.get(key, [])
        if now - stamp < LOGIN_WINDOW_SECONDS
    ]
    if fails:
        _login_failures[key] = fails
    else:
        _login_failures.pop(key, None)
    return fails


def check_login_rate(request, username):
    """Ограничивает перебор пароля: по паре IP+логин и по IP."""
    now = time.monotonic()
    with _login_lock:
        for key, limit in _login_rate_keys(request, username):
            fails = _prune_login_failures(key, now)
            if len(fails) >= limit:
                wait = int(LOGIN_WINDOW_SECONDS - (now - fails[0])) + 1
                raise HTTPException(
                    status_code=429,
                    detail="Слишком много попыток входа. Повторите позже.",
                    headers={"Retry-After": str(max(1, wait))},
                )


def record_login_failure(request, username):
    now = time.monotonic()
    with _login_lock:
        for key, _limit in _login_rate_keys(request, username):
            _login_failures.setdefault(key, []).append(now)
        # Не даём словарю расти без предела при переборе многих логинов.
        if len(_login_failures) > 5000:
            for key in list(_login_failures):
                _prune_login_failures(key, now)


def clear_login_failures(request, username):
    with _login_lock:
        for key, _limit in _login_rate_keys(request, username):
            _login_failures.pop(key, None)


def request_is_https(request):
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0]
    if proto.strip():
        return proto.strip().lower() == "https"
    return request.url.scheme == "https"


def logout_cookie_kwargs(request):
    return {
        "httponly": True,
        "samesite": "lax",
        "path": "/",
        "secure": COOKIE_SECURE or request_is_https(request),
    }


@app.post("/api/auth/login")
def login(payload: LoginRequest, request: Request, response: Response):
    username = payload.username.strip()
    if not auth.is_valid_username(username):
        raise HTTPException(
            status_code=400,
            detail="Логин: 2–50 символов, буквы, цифры и _ . - @",
        )
    check_login_rate(request, username)
    old_token = request.cookies.get(auth.COOKIE_NAME)
    user = auth.authenticate(username, payload.password)
    if user is None:
        record_login_failure(request, username)
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")
    clear_login_failures(request, username)
    if old_token:
        auth.delete_session(old_token)

    token = auth.create_session(user["id"])
    response.set_cookie(
        auth.COOKIE_NAME,
        token,
        max_age=auth.SESSION_TTL_HOURS * 3600,
        **logout_cookie_kwargs(request),
    )
    return user


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    auth.delete_session(request.cookies.get(auth.COOKIE_NAME))
    response.delete_cookie(auth.COOKIE_NAME, path="/")
    return {"status": "ok"}


@app.get("/api/auth/me")
def me(user=Depends(current_user)):
    return user


def current_admin(user=Depends(current_user)):
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Нужны права администратора")
    return user


# Файлы проекта, которые можно получить только с доступом к репозиторию.
PROJECT_DATA_FILES = (
    "sonar_full_data.json",
    "semgrep_full_data.json",
    "gigachat_explanations.txt",
    "roadmap.json",
    "comparison.json",
)


def require_project_access(user, project_key):
    """Доступ к репозиторию есть у администратора, владельца и тех, кому его выдали."""
    if user.get("role") == "admin":
        return
    if not auth.user_has_project_access(user["id"], project_key):
        raise HTTPException(status_code=403, detail="Нет доступа к этому репозиторию")


def require_job_access(job, user):
    """Статус и отмена проверки доступны только тому, кто её запустил, и админу."""
    if user.get("role") == "admin":
        return
    owner = job.get("user_id")
    if owner is None or owner != user["id"]:
        raise HTTPException(status_code=403, detail="Нет доступа к этой проверке")


@app.get("/api/account/company")
def account_company(user=Depends(current_user)):
    """Компания текущего пользователя и список её сотрудников."""
    company_id = (user.get("company") or {}).get("id")
    company = auth.user_company(company_id)
    if company is None:
        raise HTTPException(status_code=404, detail="Компания не найдена")
    return company


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=200)
    new_password: str = Field(min_length=6, max_length=200)


@app.post("/api/auth/password")
def change_password(
    payload: PasswordChangeRequest, request: Request, user=Depends(current_user)
):
    """Смена пароля текущего пользователя; текущая сессия сохраняется."""
    if payload.current_password == payload.new_password:
        raise HTTPException(status_code=400, detail="Новый пароль совпадает с текущим")

    changed = auth.change_password(
        user["id"],
        payload.current_password,
        payload.new_password,
        keep_token=request.cookies.get(auth.COOKIE_NAME),
    )
    if not changed:
        raise HTTPException(status_code=400, detail="Текущий пароль указан неверно")

    return {"status": "ok"}


class AdminUserCreate(BaseModel):
    username: str = Field(min_length=2, max_length=50)
    password: str = Field(min_length=6, max_length=200)
    role: str = Field(default="user", max_length=20)
    plan: str | None = Field(default=None, max_length=20)
    company_id: int | None = None
    company_name: str | None = Field(default=None, max_length=100)


class AdminPlanCreate(BaseModel):
    code: str = Field(default="", max_length=40)
    title: str = Field(min_length=1, max_length=100)
    max_repos: int = Field(ge=0)
    price_rub: int = Field(default=0, ge=0)
    target_segment: str = Field(default="", max_length=200)


class AdminPlanUpdate(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    max_repos: int = Field(ge=0)
    price_rub: int = Field(default=0, ge=0)
    target_segment: str = Field(default="", max_length=200)


class AdminUserUpdate(BaseModel):
    role: str | None = Field(default=None, max_length=20)
    plan: str | None = Field(default=None, max_length=20)
    password: str | None = Field(default=None, min_length=6, max_length=200)


@app.get("/api/admin/users")
def admin_list_users(_admin=Depends(current_admin)):
    return {
        "users": auth.list_users(),
        "roles": auth.list_roles(),
        "plans": auth.list_plans(include_admin=True),
        "companies": auth.list_companies(),
    }


class AdminCompanyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    plan: str = Field(default="free", max_length=20)


class AdminCompanyUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=100)
    plan: str | None = Field(default=None, max_length=20)


@app.post("/api/admin/companies")
def admin_create_company(payload: AdminCompanyCreate, admin=Depends(current_admin)):
    """Создаёт компанию с тарифом."""
    try:
        company = auth.create_company(
            payload.name, payload.plan, actor_id=admin["id"]
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return company


@app.patch("/api/admin/companies/{company_id}")
def admin_update_company(
    company_id: int, payload: AdminCompanyUpdate, admin=Depends(current_admin)
):
    """Переименовывает компанию или меняет её тариф."""
    if payload.name is None and payload.plan is None:
        raise HTTPException(status_code=400, detail="Нет изменений")
    try:
        company = auth.update_company(
            company_id, payload.name, payload.plan, actor_id=admin["id"]
        )
    except ValueError as exc:
        status = 404 if str(exc) == "Компания не найдена" else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    return company


@app.get("/api/admin/audit")
def admin_audit_log(limit: int = 100, _admin=Depends(current_admin)):
    """Журнал действий администраторов."""
    return {"entries": auth.list_audit_log(limit)}


@app.get("/api/admin/users/{user_id}/plan-history")
def admin_user_plan_history(user_id: int, _admin=Depends(current_admin)):
    """История смены тарифов пользователя."""
    if auth.get_user(user_id) is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    return {"history": auth.list_plan_history(user_id)}


@app.post("/api/admin/users")
def admin_create_user(payload: AdminUserCreate, _admin=Depends(current_admin)):
    username = payload.username.strip()
    if not username:
        raise HTTPException(status_code=400, detail="Укажите логин")
    if auth.user_exists(username):
        raise HTTPException(status_code=409, detail="Такой логин уже занят")
    role = (payload.role or "user").strip().lower()
    if payload.company_id is not None and payload.company_name:
        raise HTTPException(
            status_code=400, detail="Выберите компанию или создайте новую"
        )
    company_name = payload.company_name
    if payload.company_name is not None:
        company_name = payload.company_name.strip()
        if not company_name:
            raise HTTPException(status_code=400, detail="Укажите название компании")
    try:
        user = auth.create_user(
            username, payload.password, role, payload.plan,
            actor_id=_admin["id"], company_id=payload.company_id,
            company_name=company_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return user


@app.patch("/api/admin/users/{user_id}")
def admin_update_user(
    user_id: int, payload: AdminUserUpdate, admin=Depends(current_admin)
):
    target = auth.get_user(user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")

    requested_role = (
        payload.role.strip().lower() if payload.role is not None
        else target["role"]
    )
    if payload.plan is not None and requested_role == "admin":
        raise HTTPException(
            status_code=400, detail="У администратора тариф автоматический"
        )

    result = dict(target)
    new_role = target["role"]
    if payload.role is not None:
        role = payload.role.strip().lower()
        if role not in auth.ROLE_CODES:
            raise HTTPException(status_code=400, detail="Неизвестная роль")
        if target["role"] == "admin" and role != "admin":
            if target["id"] == admin["id"]:
                raise HTTPException(
                    status_code=400, detail="Нельзя снять роль с самого себя"
                )
            if auth.count_admins() <= 1:
                raise HTTPException(
                    status_code=400, detail="В системе должен остаться администратор"
                )
        updated = auth.update_user_role(user_id, role, actor_id=admin["id"])
        if updated is None:
            raise HTTPException(status_code=404, detail="Пользователь не найден")
        result.update(updated)
        new_role = role

    if payload.plan is not None:
        if new_role == "admin":
            raise HTTPException(
                status_code=400, detail="У администратора тариф автоматический"
            )
        try:
            changed_plan = auth.update_user_plan(
                user_id, payload.plan, actor_id=admin["id"]
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if changed_plan is None:
            raise HTTPException(status_code=400, detail="Тариф не изменён")

    if payload.password is not None:
        changed = auth.reset_user_password(
            user_id, payload.password, actor_id=admin["id"]
        )
        if changed is None:
            raise HTTPException(status_code=404, detail="Пользователь не найден")
        result["password_reset"] = True

    fresh = auth.get_user(user_id)
    if fresh is not None:
        fresh.update({k: v for k, v in result.items() if k == "password_reset"})
        return fresh
    return result


@app.post("/api/admin/plans")
def admin_create_plan(payload: AdminPlanCreate, admin=Depends(current_admin)):
    """Создаёт новый тариф."""
    try:
        plan = auth.create_plan(
            payload.code,
            payload.title,
            payload.max_repos,
            payload.price_rub,
            payload.target_segment,
            actor_id=admin["id"],
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return plan


@app.patch("/api/admin/plans/{code}")
def admin_update_plan(
    code: str, payload: AdminPlanUpdate, admin=Depends(current_admin)
):
    """Изменяет тариф."""
    try:
        plan = auth.update_plan(
            code,
            payload.title,
            payload.max_repos,
            payload.price_rub,
            payload.target_segment,
            actor_id=admin["id"],
        )
    except ValueError as exc:
        status = 404 if str(exc) == "Тариф не найден" else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    return plan


@app.delete("/api/admin/plans/{code}")
def admin_delete_plan(code: str, admin=Depends(current_admin)):
    """Удаляет тариф, если он не используется."""
    try:
        result = auth.delete_plan(code, actor_id=admin["id"])
    except ValueError as exc:
        status = 404 if str(exc) == "Тариф не найден" else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    return result


@app.delete("/api/admin/users/{user_id}")
def admin_delete_user(user_id: int, admin=Depends(current_admin)):
    target = auth.get_user(user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    if target["id"] == admin["id"]:
        raise HTTPException(status_code=400, detail="Нельзя удалить свою учётную запись")
    if target["role"] == "admin" and auth.count_admins() <= 1:
        raise HTTPException(
            status_code=400, detail="В системе должен остаться администратор"
        )
    auth.delete_user(user_id, actor_id=admin["id"])
    return {"status": "deleted", "id": user_id}


class RepoAccessGrant(BaseModel):
    user_id: int


@app.get("/api/admin/repos")
def admin_list_repos(_admin=Depends(current_admin)):
    """Репозитории и списки тех, у кого есть к ним доступ."""
    projects = auth.list_all_projects()
    access = auth.list_all_repo_access()
    for project in projects:
        project["access"] = access.get(project["project_key"], [])
    return {"projects": projects}


@app.post("/api/admin/repos/{project_key}/access")
def admin_grant_repo_access(
    project_key: str, payload: RepoAccessGrant, admin=Depends(current_admin)
):
    """Даёт пользователю доступ к репозиторию."""
    if auth.get_project(project_key) is None:
        raise HTTPException(status_code=404, detail="Репозиторий не найден")
    target = auth.get_user(payload.user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    if target.get("role") == "admin":
        raise HTTPException(status_code=400, detail="У администратора уже есть доступ")
    if not auth.grant_repo_access(project_key, payload.user_id, actor_id=admin["id"]):
        raise HTTPException(status_code=400, detail="У пользователя нет компании")
    return {
        "project_key": project_key,
        "access": auth.list_repo_access(project_key),
    }


@app.delete("/api/admin/repos/{project_key}/access/{user_id}")
def admin_revoke_repo_access(
    project_key: str, user_id: int, admin=Depends(current_admin)
):
    """Забирает доступ пользователя к репозиторию."""
    if auth.get_project(project_key) is None:
        raise HTTPException(status_code=404, detail="Репозиторий не найден")
    if not auth.revoke_repo_access(project_key, user_id, actor_id=admin["id"]):
        raise HTTPException(status_code=404, detail="Доступ не найден")
    return {
        "project_key": project_key,
        "access": auth.list_repo_access(project_key),
    }


@app.get("/api/projects")
def list_projects(user=Depends(current_user)):
    """Ранее проверенные проекты: пользователь видит только свои и выданные ему."""
    items = build_projects_list()
    admin = user.get("role") == "admin"
    owned = set()
    if not admin:
        allowed = auth.accessible_project_keys(user["id"])
        items = [item for item in items if item.get("project_key") in allowed]
        owned = auth.owned_project_keys(user["id"])
    for item in items:
        item["can_delete"] = admin or item.get("project_key") in owned
    return items


@app.delete("/api/projects/{project_key}")
def delete_project(project_key: str, user=Depends(current_user)):
    """Удаляет проект из истории проверок вместе с сохранёнными отчётами."""
    if "/" in project_key or "\\" in project_key or not is_known_project_key(project_key):
        raise HTTPException(status_code=404, detail="Проект не найден в истории")
    require_project_access(user, project_key)
    if user.get("role") != "admin" and not auth.user_scanned_project(
        user["id"], project_key
    ):
        raise HTTPException(
            status_code=403,
            detail="Удалить проект может только его компания или администратор",
        )

    entry = auth.get_project(project_key)
    if entry is None:
        raise HTTPException(status_code=404, detail="Проект не найден в истории")

    with _lock:
        # Скачанный код проекта тоже больше не нужен.
        workspace_dir = workspace_dir_for_project(entry, project_key)
        if workspace_dir is not None and workspace_dir.is_dir():
            shutil.rmtree(workspace_dir)

        # Файлы отчётов и места по тарифу удаляются каскадом.
        auth.delete_project_entry(project_key)

        # Полное удаление: проект убирается и из SonarQube, а не только из
        # списка. Если SonarQube недоступен, ключ временно скрывается —
        # purge_hidden_projects() дочистит его при следующем запросе списка.
        sonar_state = delete_sonar_project(project_key)
        if sonar_state == "unavailable":
            hide_project(project_key)
        else:
            unhide_project(project_key)

    # Место по тарифу освобождается: можно проверить другой репозиторий.
    auth.release_project_repos(project_key)
    return {"status": "deleted", "project_key": project_key, "sonarqube": sonar_state}


@app.post("/api/projects/{project_key}/data")
def prepare_project_data(project_key: str, user=Depends(current_user)):
    """Догружает данные SonarQube для проекта, у которого нет сохранённого отчёта."""
    require_project_access(user, project_key)
    project = auth.get_project(project_key)
    if project is None:
        raise HTTPException(status_code=404, detail="Проект не найден в истории")

    if auth.get_project_file(project_key, "sonar_full_data.json") is None:
        sonar_url = pipeline.read_setting("SONAR_URL", pipeline.DEFAULT_SONAR_URL)
        sonar_token = pipeline.read_setting("SONAR_TOKEN")
        if not sonar_token:
            raise HTTPException(status_code=503, detail="Не задан SONAR_TOKEN в .env")
        tmp_path = pipeline.DATA_DIR / f".prepare-{uuid.uuid4().hex}.json"
        try:
            pipeline.collect_sonar_data(
                project_key, sonar_url, sonar_token, output_path=tmp_path
            )
            auth.save_project_file(
                project_key, "sonar_full_data.json", tmp_path.read_text(encoding="utf-8")
            )
        except pipeline.PipelineError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        finally:
            if tmp_path.exists():
                tmp_path.unlink()

    return {
        "project_key": project_key,
        "directory": project.get("directory") or safe_dir_name(project_key),
        "has_report": auth.get_project_file(project_key, "gigachat_explanations.txt") is not None,
    }


@app.get("/api/projects/{project_key}/actions")
def project_actions(
    project_key: str, limit: int = 100, user=Depends(current_user)
):
    """История действий с репозиторием: кто, что и когда сделал."""
    require_project_access(user, project_key)
    if auth.get_project(project_key) is None:
        raise HTTPException(status_code=404, detail="Проект не найден в истории")
    return {
        "project_key": project_key,
        "actions": auth.list_project_actions(project_key, limit),
    }


@app.get("/api/projects/{project_key}/files/{filename}")
def project_file(
    project_key: str,
    filename: str,
    run: str | None = None,
    user=Depends(current_user),
):
    """Файл отчёта проекта: отдаётся только тем, у кого есть доступ к проекту."""
    require_project_access(user, project_key)
    if filename not in PROJECT_DATA_FILES:
        raise HTTPException(status_code=404, detail="Файл не найден")
    content = auth.get_project_file(project_key, filename, run)
    if content is None:
        raise HTTPException(status_code=404, detail="Файл не найден")
    media_type = "application/json" if filename.endswith(".json") else "text/plain; charset=utf-8"
    return Response(content=content, media_type=media_type)


def job_is_active():
    with _lock:
        return bool(
            _active_job_id
            and _jobs.get(_active_job_id, {}).get("status")
            in ("queued", "running", "cancelling")
        )


def enqueue_check(
    repo_url,
    branch=None,
    git_token="",
    project_key=None,
    user_id=None,
    repo_key=None,
    allow_dotnet_build=None,
):
    """Запускает проверку в фоне. Возвращает задачу или None, если API занят."""
    global _active_job_id
    repo_url = (repo_url or "").strip()
    pipeline.parse_repo_url(repo_url)
    branch = (branch or "").strip() or None
    git_token = (git_token or "").strip() or ""
    project_key = (project_key or "").strip() or None

    with _lock:
        if job_is_active():
            return None

        job_id = uuid.uuid4().hex[:12]
        cancel_event = threading.Event()
        _cancel_events[job_id] = cancel_event
        _jobs[job_id] = {
            "job_id": job_id,
            "user_id": user_id,
            "repo_url": repo_url,
            "status": "queued",
            "stage": "queued",
            "message": "Проверка поставлена в очередь",
            "error": None,
            "result": None,
            "created_at": now(),
            "started_at": None,
            "finished_at": None,
        }
        _active_job_id = job_id

    thread = threading.Thread(
        target=run_job,
        args=(
            job_id, repo_url, branch, git_token, project_key, cancel_event,
            user_id, repo_key, allow_dotnet_build,
        ),
        daemon=True,
    )
    thread.start()

    with _lock:
        return dict(_jobs[job_id])


@app.post("/api/check")
def start_check(request: CheckRequest, user=Depends(current_user)):
    project_key = (request.project_key or "").strip() or None
    if project_key and not is_known_project_key(project_key):
        raise HTTPException(
            status_code=400, detail="Неизвестный проект истории: неверный project_key"
        )

    try:
        _host, owner, repo = pipeline.parse_repo_url(request.repo_url)
    except pipeline.PipelineError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    repo_key = f"{owner}/{repo}".lower()

    # Доступ: чужой репозиторий можно проверить только после выдачи доступа.
    if user.get("role") != "admin":
        if project_key and auth.get_project(project_key) is not None:
            require_project_access(user, project_key)
        if auth.other_repo_owner_exists(user["id"], repo_key) and not auth.user_has_repo_access(
            user["id"], repo_key
        ):
            raise HTTPException(
                status_code=403,
                detail=(
                    "Этот репозиторий уже проверяет другой пользователь. "
                    "Попросите администратора выдать доступ."
                ),
            )

    # Лимит тарифа: считаем разные репозитории пользователя.
    if user.get("role") != "admin":
        blocked = auth.user_can_scan(user["id"], repo_key)
        if blocked:
            if blocked.get("reason") == "limit":
                max_repos = blocked["max_repos"]
                word = (
                    "репозитория"
                    if max_repos % 10 == 1 and max_repos % 100 != 11
                    else "репозиториев"
                )
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Лимит тарифа {blocked['plan']}: не больше {max_repos} {word}. "
                        "Удалите старый репозиторий, чтобы проверить новый."
                    ),
                )
            raise HTTPException(status_code=403, detail=blocked.get("reason"))

    try:
        job = enqueue_check(
            request.repo_url,
            branch=request.branch,
            git_token=request.git_token or "",
            project_key=project_key,
            user_id=user["id"],
            repo_key=repo_key,
            allow_dotnet_build=request.allow_dotnet_build,
        )
    except pipeline.PipelineError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if job is None:
        raise HTTPException(
            status_code=409,
            detail="Проверка уже выполняется. Дождитесь её завершения.",
        )
    return job


# ---------------------------------------------------------------------------
# Вебхуки GitHub/GitLab и проверка по расписанию (п.1 требований: SLA ≤15 мин)
# ---------------------------------------------------------------------------

def verify_webhook(provider, request, body):
    secret = (os.environ.get("WEBHOOK_SECRET") or pipeline.read_setting("WEBHOOK_SECRET")).strip()
    if not secret:
        raise HTTPException(status_code=503, detail="Не задан WEBHOOK_SECRET")
    if provider == "github":
        signature = request.headers.get("x-hub-signature-256", "")
        expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature, expected)
    if provider == "gitlab":
        return hmac.compare_digest(request.headers.get("x-gitlab-token", ""), secret)
    return False


@app.post("/api/webhooks/{provider}", status_code=202)
async def webhook(provider: str, request: Request):
    """Принимает push-событие GitHub/GitLab и запускает проверку репозитория."""
    provider = provider.lower()
    if provider not in ("github", "gitlab"):
        raise HTTPException(status_code=404, detail="Поддерживаются только github и gitlab")

    body = await request.body()
    if not verify_webhook(provider, request, body):
        raise HTTPException(status_code=401, detail="Неверная подпись вебхука")
    try:
        payload = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail="Ожидается JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Ожидается JSON-объект")

    if provider == "github":
        if request.headers.get("x-github-event") != "push":
            return {"status": "ignored", "reason": "Событие не push"}
        repo = payload.get("repository") or {}
        repo_url = repo.get("html_url") or repo.get("clone_url") or ""
    else:
        if payload.get("object_kind") != "push":
            return {"status": "ignored", "reason": "Событие не push"}
        repo = payload.get("repository") or {}
        repo_url = (
            repo.get("homepage")
            or repo.get("git_http_url")
            or (payload.get("project") or {}).get("web_url")
            or ""
        )
    ref = payload.get("ref") or ""
    branch = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else None

    try:
        job = enqueue_check(repo_url, branch=branch)
    except pipeline.PipelineError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if job is None:
        return {"status": "busy", "reason": "Проверка уже выполняется"}

    pipeline.log(f"🔔 Вебхук {provider}: {job['repo_url']} ({branch or 'ветка по умолчанию'})")
    return {
        "status": "queued",
        "job_id": job["job_id"],
        "repo_url": job["repo_url"],
        "branch": branch,
    }


class ScheduleRepo(BaseModel):
    repo_url: str = Field(min_length=8, max_length=500)
    branch: str | None = Field(default=None, max_length=200)
    git_token: str | None = Field(default=None, max_length=500)
    interval_minutes: int | None = Field(default=None, ge=1, le=10080)


class SchedulePayload(BaseModel):
    enabled: bool = True
    interval_minutes: int = Field(default=60, ge=1, le=10080)
    repos: list[ScheduleRepo] = Field(default_factory=list, max_length=100)


@app.get("/api/schedule")
def get_schedule(_admin=Depends(current_admin)):
    return auth.get_schedule()


@app.put("/api/schedule")
def put_schedule(payload: SchedulePayload, _admin=Depends(current_admin)):
    for item in payload.repos:
        try:
            pipeline.parse_repo_url(item.repo_url)
        except pipeline.PipelineError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return auth.save_schedule(payload.model_dump())


def scheduler_loop():
    last_cleanup = 0.0
    while not _scheduler_stop.is_set():
        try:
            if time.monotonic() - last_cleanup >= 3600:
                auth.delete_expired_sessions()
                last_cleanup = time.monotonic()
            schedule = auth.get_schedule(include_tokens=True)
            if schedule.get("enabled"):
                default_interval = int(schedule.get("interval_minutes") or 60) * 60
                for item in schedule.get("repos") or []:
                    if not isinstance(item, dict) or not item.get("repo_url"):
                        continue
                    interval = int(item.get("interval_minutes") or 0) * 60 or default_interval
                    last_run = pipeline.iso_to_timestamp(item.get("last_run"))
                    if last_run is not None and time.time() - last_run < interval:
                        continue
                    if job_is_active():
                        break
                    try:
                        job = enqueue_check(
                            item["repo_url"],
                            branch=item.get("branch"),
                            git_token=item.get("git_token") or "",
                        )
                    except pipeline.PipelineError as exc:
                        pipeline.log(f"⚠️  Расписание: {exc}")
                        auth.set_schedule_last_run(item["repo_url"], now())
                        continue
                    if job is None:
                        break
                    auth.set_schedule_last_run(item["repo_url"], now())
                    pipeline.log(
                        f"🕒 Плановая проверка: {item['repo_url']} (задача {job['job_id']})"
                    )
        except Exception as exc:  # noqa: BLE001 — планировщик не должен падать
            pipeline.log(f"⚠️  Ошибка планировщика: {exc}")
        _scheduler_stop.wait(30)


@app.on_event("startup")
def start_scheduler():
    global _scheduler_thread
    if _scheduler_thread is not None and _scheduler_thread.is_alive():
        return
    _scheduler_stop.clear()
    _scheduler_thread = threading.Thread(target=scheduler_loop, daemon=True)
    _scheduler_thread.start()


@app.get("/api/check/{job_id}")
def check_status(job_id: str, user=Depends(current_user)):
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        require_job_access(job, user)
        return dict(job)


@app.post("/api/check/{job_id}/cancel")
def cancel_check(job_id: str, user=Depends(current_user)):
    """Просит остановить проверку: результат не сохраняется, прошлый остаётся."""
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        require_job_access(job, user)
        if job.get("status") not in ("queued", "running", "cancelling"):
            return dict(job)
        cancel_event = _cancel_events.get(job_id)
        if cancel_event is None:
            raise HTTPException(status_code=409, detail="Проверка уже не выполняется")
        cancel_event.set()
        job["status"] = "cancelling"
        job["message"] = "Останавливаю проверку…"
        return dict(job)
