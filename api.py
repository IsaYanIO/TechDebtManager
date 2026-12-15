#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HTTP API для дашборда: проверка репозитория и статус задачи.

Работает в том же образе, что и пайплайн, и переиспользует его функции:
clone -> SonarQube -> GigaChat. Задачи выполняются в фоновом потоке,
состояние хранится в памяти процесса, одновременно идёт одна проверка.
"""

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

app = FastAPI(title="TechDebtManager API", version="1.0.0")

AUTH_USERNAME = (os.environ.get("AUTH_USERNAME") or "Admin").strip() or "Admin"
# Пароль не хранится в коде: если AUTH_PASSWORD не задан, он генерируется при
# создании учётной записи и пишется в data/auth_initial_password.txt.
AUTH_PASSWORD = (os.environ.get("AUTH_PASSWORD") or "").strip()
AUTH_PASSWORD_FILE = pipeline.DATA_DIR / "auth_initial_password.txt"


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
        AUTH_PASSWORD_FILE.parent.mkdir(parents=True, exist_ok=True)
        AUTH_PASSWORD_FILE.write_text(
            f"{AUTH_USERNAME}: {password}\n",
            encoding="utf-8",
        )

    auth.set_credentials(AUTH_USERNAME, password)
    print(f"[auth] Учётная запись {AUTH_USERNAME} готова", flush=True)
    if not AUTH_PASSWORD:
        print(f"[auth] Пароль записан в {AUTH_PASSWORD_FILE}", flush=True)


bootstrap_auth()

_jobs = {}
_lock = threading.Lock()
_active_job_id = None

# История проверок: data/projects/<проект>/ и общий индекс для дашборда
PROJECTS_DIR = pipeline.DATA_DIR / "projects"
PROJECTS_INDEX_PATH = PROJECTS_DIR / "index.json"
# Проекты, удалённые из истории, но ещё присутствующие в SonarQube: показывать их
# в списке нельзя. Запись живёт только до успешного удаления из SonarQube.
PROJECTS_HIDDEN_PATH = PROJECTS_DIR / "hidden.json"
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


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def update_job(job_id, **fields):
    with _lock:
        if job_id in _jobs:
            _jobs[job_id].update(fields)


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
    try:
        entries = json.loads(PROJECTS_INDEX_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return entries if isinstance(entries, list) else []


def read_hidden_projects():
    try:
        entries = json.loads(PROJECTS_HIDDEN_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [key for key in entries if isinstance(key, str)] if isinstance(entries, list) else []


def write_hidden_projects(keys):
    PROJECTS_HIDDEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    PROJECTS_HIDDEN_PATH.write_text(
        json.dumps(sorted(set(keys)), indent=2, ensure_ascii=False), encoding="utf-8"
    )


def hide_project(project_key):
    keys = read_hidden_projects()
    if project_key not in keys:
        keys.append(project_key)
    write_hidden_projects(keys)


def unhide_project(project_key):
    keys = read_hidden_projects()
    if project_key in keys:
        write_hidden_projects([key for key in keys if key != project_key])


def read_project_runs(directory):
    try:
        entries = json.loads((directory / "index.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return entries if isinstance(entries, list) else []


def new_run_id(directory):
    """Имя папки проверки: время в UTC, без двоеточий (Windows-совместимо)."""
    base = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
    run_id = base
    attempt = 2
    while (directory / "runs" / run_id).exists():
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
    try:
        payload = json.loads(
            (Path(directory) / pipeline.SONAR_DATA_PATH.name).read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        payload = {}
    return snapshot_from_sonar_payload(payload, issues_count, captured_at)


def snapshot_for_run(directory, run_entry):
    """Снимок метрик прошлой проверки: из индекса или из её sonar_full_data.json."""
    if not isinstance(run_entry, dict):
        return None
    snapshot = run_entry.get("snapshot")
    if isinstance(snapshot, dict) and isinstance(snapshot.get("metrics"), dict):
        return snapshot

    run_id = run_entry.get("run")
    if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id:
        return None
    sonar_file = directory / "runs" / run_id / pipeline.SONAR_DATA_PATH.name
    try:
        payload = json.loads(sonar_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return snapshot_from_sonar_payload(
        payload, run_entry.get("issues"), run_entry.get("scanned_at")
    )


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


def save_project_result(project_key, repo, duration_seconds, issues, repo_url=None, branch=None):
    """Сохраняет проверку в data/projects/<проект>/runs/<время> и обновляет индексы."""
    directory = PROJECTS_DIR / safe_dir_name(project_key)
    directory.mkdir(parents=True, exist_ok=True)

    existing_runs = read_project_runs(directory)
    run_id = new_run_id(directory)
    run_dir = directory / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    for source in (
        pipeline.SONAR_DATA_PATH,
        pipeline.SEMGREP_DATA_PATH,
        pipeline.GIGACHAT_REPORT_PATH,
        pipeline.ROADMAP_PATH,
    ):
        if source.exists():
            # Самый свежий результат — рядом с папками проверок, история — в runs/.
            shutil.copy2(source, directory / source.name)
            shutil.copy2(source, run_dir / source.name)

    # Если Semgrep в этой проверке не сработал, не показываем отчёт прошлой проверки.
    if not pipeline.SEMGREP_DATA_PATH.exists():
        for stale in (directory / pipeline.SEMGREP_DATA_PATH.name, run_dir / pipeline.SEMGREP_DATA_PATH.name):
            if stale.exists():
                stale.unlink()

    scanned_at = now()

    entry = {
        "project_key": project_key,
        "directory": directory.name,
        "run": run_id,
        "repo": repo,
        "repo_url": repo_url or f"https://github.com/{repo}",
        "branch": branch,
        "scanned_at": scanned_at,
        "duration_seconds": duration_seconds,
        "issues": issues,
    }

    # Снимок метрик этой проверки и сравнение с предыдущей («до/после»).
    snapshot = snapshot_from_directory(directory, issues, scanned_at)
    (run_dir / SNAPSHOT_FILENAME).write_text(
        json.dumps(snapshot, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    previous_entry = existing_runs[0] if existing_runs else None
    previous_snapshot = snapshot_for_run(directory, previous_entry)
    if previous_entry is not None and previous_snapshot is not None:
        comparison = build_comparison(snapshot, previous_snapshot, previous_entry, entry)
    else:
        comparison = {
            "available": False,
            "reason": "Это первая проверка проекта — сравнивать не с чем.",
        }
    for target in (run_dir / COMPARISON_FILENAME, directory / COMPARISON_FILENAME):
        target.write_text(
            json.dumps(comparison, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    runs = [item for item in existing_runs if item.get("run") != run_id]
    runs.insert(
        0,
        {
            "run": run_id,
            "scanned_at": scanned_at,
            "duration_seconds": duration_seconds,
            "issues": issues,
            "snapshot": snapshot,
        },
    )
    (directory / "index.json").write_text(
        json.dumps(runs[:PROJECTS_HISTORY_LIMIT], indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    # Новая проверка возвращает проект в историю, даже если его удаляли.
    unhide_project(project_key)

    entries = [item for item in read_projects_index() if item.get("project_key") != project_key]
    entries.insert(0, entry)
    PROJECTS_INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    PROJECTS_INDEX_PATH.write_text(
        json.dumps(entries[:PROJECTS_HISTORY_LIMIT], indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return entry


def sync_latest_result():
    """Корневые data/sonar_full_data.json и gigachat_explanations.txt — копия
    последней проверки. После удаления проекта обновляет их или удаляет."""
    entries = read_projects_index()
    directory = None
    if entries:
        first = entries[0]
        name = first.get("directory") or safe_dir_name(first.get("project_key") or "")
        directory = PROJECTS_DIR / name

    for filename in (
        pipeline.SONAR_DATA_PATH.name,
        pipeline.SEMGREP_DATA_PATH.name,
        pipeline.GIGACHAT_REPORT_PATH.name,
        pipeline.ROADMAP_PATH.name,
    ):
        target = pipeline.DATA_DIR / filename
        source = (directory / filename) if directory is not None else None
        if source is not None and source.is_file():
            shutil.copy2(source, target)
        elif target.is_file():
            target.unlink()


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
    из hidden.json. Если в истории или в data/projects проект ещё есть, запись
    остаётся, чтобы он не появился в списке раньше времени."""
    hidden = read_hidden_projects()
    if not hidden:
        return
    saved = {item.get("project_key") for item in read_projects_index()}
    remaining = []
    for key in hidden:
        if key in saved or (PROJECTS_DIR / safe_dir_name(key)).is_dir():
            remaining.append(key)
        elif delete_sonar_project(key) == "unavailable":
            remaining.append(key)
    if set(remaining) != set(hidden):
        write_hidden_projects(remaining)


def sonar_components():
    """Все проекты, которые уже есть в SonarQube. Без доступного SonarQube — пусто."""
    sonar_url = pipeline.read_setting("SONAR_URL", pipeline.DEFAULT_SONAR_URL)
    sonar_token = pipeline.read_setting("SONAR_TOKEN")
    if not sonar_token:
        return []
    try:
        data = pipeline.sonar_get("/api/projects/search", sonar_url, sonar_token, {"ps": 500})
    except pipeline.PipelineError:
        return []
    return data.get("components") or []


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

    for component in sonar_components():
        key = component.get("key")
        if not key or not key.startswith(prefix) or key in hidden:
            continue
        seen.add(key)
        entry = saved.get(key) or {}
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
                "issues": entry.get("issues"),
                "has_data": (PROJECTS_DIR / directory / "sonar_full_data.json").is_file(),
                "has_report": (PROJECTS_DIR / directory / "gigachat_explanations.txt").is_file(),
            }
        )

    for key, entry in saved.items():
        if key in seen or key in hidden:
            continue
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
                "issues": entry.get("issues"),
                "has_data": (PROJECTS_DIR / directory / "sonar_full_data.json").is_file(),
                "has_report": (PROJECTS_DIR / directory / "gigachat_explanations.txt").is_file(),
            }
        )

    items.sort(key=lambda item: item.get("scanned_at") or "", reverse=True)
    return items


def run_job(job_id, repo_url, branch, git_token, project_key=None):
    global _active_job_id
    started = time.monotonic()
    try:
        _host, owner, repo = pipeline.parse_repo_url(repo_url)

        update_job(
            job_id,
            status="running",
            stage="cloning",
            message=f"Клонирую {owner}/{repo} в workspace/",
        )
        destination = pipeline.clone_repository(
            repo_url, token=git_token or "", branch=branch, force=True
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
                f"Тип проекта: {pipeline.profile_summary(profile)}. "
                "Жду SonarQube и запускаю sonar-scanner"
            ),
        )
        if not pipeline.wait_for_sonarqube(sonar_url, timeout=600):
            raise pipeline.PipelineError(
                f"SonarQube недоступен по адресу {sonar_url}. Проверьте сервис sonarqube."
            )

        # Ключ проекта содержит ветку: проверки разных веток ложатся в разные
        # проекты SonarQube и в разные папки data/projects/<проект>-<ветка>/.
        branch_name = pipeline.git_branch_name(destination) or branch
        project_key = project_key_for(owner, repo, branch_name)
        task_id = pipeline.run_sonar_scanner(destination, project_key, sonar_url, sonar_token)
        pipeline.wait_for_computation(
            project_key, sonar_url, sonar_token, timeout=600, task_id=task_id
        )

        update_job(job_id, stage="collecting", message="Собираю метрики SonarQube и запускаю Semgrep")
        payload = pipeline.collect_sonar_data(
            project_key,
            sonar_url,
            sonar_token,
            source=destination,
            repo_url=repo_url,
            branch=branch,
            token=git_token or "",
        )
        try:
            update_job(job_id, stage="semgrep", message="Semgrep проверяет безопасность кода")
            pipeline.run_semgrep(destination, project_key=project_key)
            merged = pipeline.merge_semgrep_into_sonar_data(project_key)
            if merged is not None:
                payload = merged
        except pipeline.PipelineError as exc:
            pipeline.log(f"⚠️  Semgrep не выполнен: {exc}")
            pipeline._remove_file(pipeline.SEMGREP_DATA_PATH)
        issues = payload.get("issues") or []
        semgrep_issues = len(
            [item for item in issues if isinstance(item, dict) and item.get("source") == "semgrep"]
        )

        if issues:
            update_job(job_id, stage="analyzing", message="GigaChat объясняет и ранжирует проблемы")
            model = pipeline.read_setting("GIGACHAT_MODEL", pipeline.DEFAULT_GIGACHAT_MODEL)
            pipeline.explain_and_rank_with_gigachat(
                pipeline.SONAR_DATA_PATH, pipeline.GIGACHAT_REPORT_PATH, credentials, model
            )
            update_job(
                job_id,
                stage="planning",
                message="GigaChat оценивает риски и строит roadmap",
            )
            pipeline.prioritize_and_build_roadmap(
                pipeline.SONAR_DATA_PATH, pipeline.ROADMAP_PATH, credentials, model
            )
        else:
            pipeline.GIGACHAT_REPORT_PATH.write_text(
                "SonarQube и Semgrep не нашли проблем в проекте.\n", encoding="utf-8"
            )
            pipeline.persist_roadmap(
                [],
                {"summary": "Проблем не найдено.", "phases": []},
                pipeline.read_setting("GIGACHAT_MODEL", pipeline.DEFAULT_GIGACHAT_MODEL),
                "empty",
            )

        duration_seconds = int(round(time.monotonic() - started))
        entry = save_project_result(
            project_key=project_key,
            repo=f"{owner}/{repo}",
            duration_seconds=duration_seconds,
            issues=len(issues),
            repo_url=repo_url,
            branch=branch_name,
        )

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
                "scanned_at": entry["scanned_at"],
                "branch": branch_name,
                "profile": pipeline.profile_summary(profile),
            },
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
            _active_job_id = None


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=200)


def current_user(request: Request):
    user = auth.session_user(request.cookies.get(auth.COOKIE_NAME))
    if user is None:
        raise HTTPException(status_code=401, detail="Требуется вход в систему")
    return user


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.post("/api/auth/login")
def login(payload: LoginRequest, response: Response):
    user = auth.authenticate(payload.username.strip(), payload.password)
    if user is None:
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")

    token = auth.create_session(user["id"])
    response.set_cookie(
        auth.COOKIE_NAME,
        token,
        max_age=auth.SESSION_TTL_HOURS * 3600,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return {"username": user["username"]}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    auth.delete_session(request.cookies.get(auth.COOKIE_NAME))
    response.delete_cookie(auth.COOKIE_NAME, path="/")
    return {"status": "ok"}


@app.get("/api/auth/me")
def me(user=Depends(current_user)):
    return user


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


@app.get("/api/projects")
def list_projects(_user=Depends(current_user)):
    """Все ранее проверенные проекты, а не только последний."""
    return build_projects_list()


@app.delete("/api/projects/{project_key}")
def delete_project(project_key: str, _user=Depends(current_user)):
    """Удаляет проект из истории проверок вместе с сохранёнными отчётами."""
    if "/" in project_key or "\\" in project_key or not is_known_project_key(project_key):
        raise HTTPException(status_code=404, detail="Проект не найден в истории")

    with _lock:
        entries = read_projects_index()
        entry = next((item for item in entries if item.get("project_key") == project_key), None)
        directory_name = (entry or {}).get("directory") or safe_dir_name(project_key)
        directory = (PROJECTS_DIR / directory_name).resolve()

        # Ничего не удаляем за пределами data/projects.
        if directory.parent != PROJECTS_DIR.resolve() or directory_name in ("", ".", ".."):
            raise HTTPException(status_code=400, detail="Некорректная папка проекта")

        if entry is None and not directory.is_dir():
            raise HTTPException(status_code=404, detail="Проект не найден в истории")

        if directory.is_dir():
            shutil.rmtree(directory)

        # Скачанный код проекта тоже больше не нужен.
        workspace_dir = workspace_dir_for_project(entry, project_key)
        if workspace_dir is not None and workspace_dir.is_dir():
            shutil.rmtree(workspace_dir)

        if entry is not None:
            PROJECTS_INDEX_PATH.write_text(
                json.dumps(
                    [item for item in entries if item.get("project_key") != project_key],
                    indent=2,
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

        # Полное удаление: проект убирается и из SonarQube, а не только из
        # списка. Если SonarQube недоступен, ключ временно скрывается —
        # purge_hidden_projects() дочистит его при следующем запросе списка.
        sonar_state = delete_sonar_project(project_key)
        if sonar_state == "unavailable":
            hide_project(project_key)
        else:
            unhide_project(project_key)

        # Убираем последнюю проверку из корня data/, иначе дашборд продолжает
        # показывать удалённый проект, когда история пуста.
        sync_latest_result()

    return {"status": "deleted", "project_key": project_key, "sonarqube": sonar_state}


@app.post("/api/projects/{project_key}/data")
def prepare_project_data(project_key: str, _user=Depends(current_user)):
    """Догружает данные SonarQube для проекта, у которого нет сохранённого отчёта."""
    directory = PROJECTS_DIR / safe_dir_name(project_key)
    sonar_file = directory / "sonar_full_data.json"

    if not sonar_file.is_file():
        sonar_url = pipeline.read_setting("SONAR_URL", pipeline.DEFAULT_SONAR_URL)
        sonar_token = pipeline.read_setting("SONAR_TOKEN")
        if not sonar_token:
            raise HTTPException(status_code=503, detail="Не задан SONAR_TOKEN в .env")
        try:
            pipeline.collect_sonar_data(project_key, sonar_url, sonar_token, output_path=sonar_file)
        except pipeline.PipelineError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    return {
        "project_key": project_key,
        "directory": directory.name,
        "has_report": (directory / "gigachat_explanations.txt").is_file(),
    }


@app.post("/api/check")
def start_check(request: CheckRequest, _user=Depends(current_user)):
    global _active_job_id
    repo_url = request.repo_url.strip()

    try:
        pipeline.parse_repo_url(repo_url)
    except pipeline.PipelineError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    project_key = (request.project_key or "").strip() or None
    if project_key and not is_known_project_key(project_key):
        raise HTTPException(
            status_code=400, detail="Неизвестный проект истории: неверный project_key"
        )

    with _lock:
        if _active_job_id and _jobs.get(_active_job_id, {}).get("status") in ("queued", "running"):
            raise HTTPException(
                status_code=409,
                detail="Проверка уже выполняется. Дождитесь её завершения.",
            )

        job_id = uuid.uuid4().hex[:12]
        _jobs[job_id] = {
            "job_id": job_id,
            "repo_url": repo_url,
            "status": "queued",
            "stage": "queued",
            "message": "Проверка поставлена в очередь",
            "error": None,
            "result": None,
            "created_at": now(),
            "finished_at": None,
        }
        _active_job_id = job_id

        branch = (request.branch or "").strip() or None
        git_token = (request.git_token or "").strip() or ""

    thread = threading.Thread(
        target=run_job,
        args=(job_id, repo_url, branch, git_token, project_key),
        daemon=True,
    )
    thread.start()

    with _lock:
        return dict(_jobs[job_id])


@app.get("/api/check/{job_id}")
def check_status(job_id: str, _user=Depends(current_user)):
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        return dict(job)
