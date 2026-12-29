#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TechDebtManager — единый пайплайн анализа технического долга.

Этапы:
    1. clone   — копирует код репозитория GitHub/GitLab в workspace/<repo>;
    2.     sonar   — (опционально) поднимает SonarQube в Docker, запускает
                 sonar-scanner и собирает метрики и issues в
                 data/sonar_full_data.json;
    2.1 semgrep — запускает Semgrep CE (установлен в образе) и сохраняет
                 JSON-отчёт в data/semgrep_full_data.json;
    3. explain — отправляет найденные проблемы в GigaChat и сохраняет
                 объяснения, ранжирование и рекомендации в
                 data/gigachat_explanations.txt.

Примеры:
    python main.py all --repo https://github.com/user/project --start-sonarqube
    python main.py clone --repo https://gitlab.com/user/project
    python main.py sonar --source workspace/project
    python main.py explain

Настройки читаются из переменных окружения или из файла .env рядом с main.py.
"""

import argparse
import base64
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

try:
    import requests
except ImportError:  # библиотека проверяется в _require_requests()
    requests = None

import priority_ml

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
WORKSPACE_DIR = BASE_DIR / "workspace"
SONAR_COMPOSE_FILE = BASE_DIR / "docker-compose.yml"  # сервис sonarqube в общем compose

SONAR_DATA_PATH = DATA_DIR / "sonar_full_data.json"
SEMGREP_DATA_PATH = DATA_DIR / "semgrep_full_data.json"
GIGACHAT_REPORT_PATH = DATA_DIR / "gigachat_explanations.txt"
ROADMAP_PATH = DATA_DIR / "roadmap.json"
PRIORITY_MODEL_PATH = DATA_DIR / "ml" / "priority_model.json"

DEFAULT_SEMGREP_RULES_DIR = "/opt/semgrep-rules"
SEMGREP_EXCLUDES = (
    ".git", ".idea", ".vs", ".vscode", "node_modules", "bower_components",
    "dist", "build", "bin", "obj", "target", "out", "coverage", "TestResults",
    "vendor", "venv", ".venv", "__pycache__", ".scannerwork", ".gradle",
    ".kotlin", ".cxx", "CMakeFiles", "Pods", "Carthage", "DerivedData",
    "xcuserdata", ".dart_tool", ".pub-cache", ".next", ".nuxt", ".svelte-kit",
    ".angular", ".turbo", ".parcel-cache", ".terraform", ".serverless",
    "storybook-static", "__MACOSX", ".expo", ".eas", ".tox",
    "*.min.js", "*.min.css", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
)
SEMGREP_SEVERITY_MAP = {"ERROR": "CRITICAL", "WARNING": "MAJOR", "INFO": "MINOR"}
TRANSLATION_CACHE_PATH = DATA_DIR / "translations_ru.json"
SEVERITY_ORDER = {"BLOCKER": 0, "CRITICAL": 1, "MAJOR": 2, "MINOR": 3, "INFO": 4}

DEFAULT_PROJECT_KEY = "TechDebtManager"


CANCEL_MESSAGE = "Проверка отменена"
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S"
SONAR_WORK_DIRNAME = ".scannerwork"
REPORT_TASK_FILENAME = "report-task.txt"
UNKNOWN_TEXT = "неизвестно"
NO_LANGUAGES_TEXT = "нет языков"
CPP_LANGUAGE = "C/C++"
VBPROJ_SUFFIX = ".vbproj"
CSPROJ_SUFFIX = ".csproj"
PYPROJECT_NAME = "pyproject.toml"
REQUIREMENTS_NAME = "requirements.txt"
GODOT_PROJECT = "project.godot"


class JobCancelled(Exception):
    """Проверка отменена пользователем."""


def _check_cancel(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise JobCancelled(CANCEL_MESSAGE)


def _wait_cancel(cancel_event, seconds):
    """Пауза, которую можно прервать отменой проверки."""
    if cancel_event is None:
        time.sleep(seconds)
        return
    if cancel_event.wait(seconds):
        raise JobCancelled(CANCEL_MESSAGE)


def _call_with_cancel(func, cancel_event=None):
    """Вызывает блокирующую функцию и следит за отменой в отдельном потоке."""
    if cancel_event is None:
        return func()
    outcome = {}

    def worker():
        try:
            outcome["value"] = func()
        except Exception as exc:  # передаём ошибку в основной поток
            outcome["error"] = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    while thread.is_alive():
        if cancel_event.is_set():
            raise JobCancelled(CANCEL_MESSAGE)
        thread.join(0.3)
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


def run_process(command, cancel_event=None, timeout=None, **kwargs):
    """subprocess.run с отменой: при отмене процесс сразу завершается."""
    check = kwargs.pop("check", False)
    if cancel_event is None:
        return subprocess.run(command, timeout=timeout, check=check, **kwargs)
    process = subprocess.Popen(command, **kwargs)
    deadline = time.monotonic() + timeout if timeout else None
    while True:
        try:
            stdout, stderr = process.communicate(timeout=0.3)
            result = subprocess.CompletedProcess(
                command, process.returncode, stdout, stderr
            )
            if check and result.returncode != 0:
                raise subprocess.CalledProcessError(
                    result.returncode, command, output=stdout, stderr=stderr
                )
            return result
        except subprocess.TimeoutExpired:
            if cancel_event.is_set():
                process.kill()
                process.communicate()
                raise JobCancelled(CANCEL_MESSAGE)
            if deadline is not None and time.monotonic() >= deadline:
                process.kill()
                process.communicate()
                raise subprocess.TimeoutExpired(command, timeout)
DEFAULT_SONAR_URL = "http://localhost:9000"
DEFAULT_GIGACHAT_MODEL = "GigaChat-2-Max"
DEFAULT_TIMEOUT = 300
MAX_ISSUES = 50


class PipelineError(RuntimeError):
    """Понятная пользователю ошибка пайплайна."""


def log(message):
    print(message, flush=True)


def load_env_file(path):
    """Читает KEY=VALUE из .env, не перетирая уже заданные переменные окружения."""
    path = Path(path)
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


def read_setting(name, default=""):
    return os.environ.get(name, default).strip()


def require_requests():
    if requests is None:
        raise PipelineError(
            "Не установлена библиотека requests. Выполните: pip install -r requirements.txt"
        )


HTTP_RETRIES = 3
HTTP_RETRY_DELAY = 1.5


def request_get(url, retries=HTTP_RETRIES, cancel_event=None, **kwargs):
    """GET с повторами при сбое сети и временных ошибках сервера (429, 5xx)."""
    require_requests()
    kwargs.setdefault("timeout", 30)
    attempts = max(1, int(retries))
    last_error = None
    for attempt in range(1, attempts + 1):
        _check_cancel(cancel_event)
        try:
            response = requests.get(url, **kwargs)
            if response.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(
                    f"HTTP {response.status_code}", response=response
                )
            response.raise_for_status()
            return response
        except requests.RequestException as exc:
            last_error = exc
            if attempt >= attempts:
                break
            delay = HTTP_RETRY_DELAY * (2 ** (attempt - 1))
            log(f"⚠️  Сбой сети: {exc}. Повтор {attempt + 1}/{attempts} через {delay:.1f} с")
            _wait_cancel(cancel_event, delay)
    raise last_error


# ---------------------------------------------------------------------------
# 1. Копирование кода из GitHub/GitLab
# ---------------------------------------------------------------------------

def normalize_repo_url(repo_url):
    """Приводит ссылку к виду https://host/путь.

    Понимает ссылку без схемы (gitlab.com/group/repo) и SSH-адрес
    (git@gitlab.com:group/repo.git).
    """
    cleaned = (repo_url or "").strip()
    ssh = re.match(r"^(?:ssh://)?git@([^:/]+)[:/](.+)$", cleaned)
    if ssh:
        cleaned = f"https://{ssh.group(1)}/{ssh.group(2)}"
    elif cleaned and "://" not in cleaned:
        cleaned = f"https://{cleaned}"
    return cleaned.rstrip("/")


def _allow_private_repos():
    return read_setting("ALLOW_PRIVATE_REPOS").lower() in ("1", "true", "yes", "on")


DEFAULT_GIT_ALLOWED_HOSTS = "github.com,gitlab.com"


def _host_name(host):
    """Имя хоста без порта и скобок, в нижнем регистре."""
    name = (host or "").strip().lower()
    if ":" in name and not name.startswith("["):
        name = name.rsplit(":", 1)[0]
    return name.strip("[]")


def _git_allowed_hosts():
    """Хосты, на которые можно отправлять GIT_TOKEN (переменная GIT_ALLOWED_HOSTS)."""
    raw = read_setting("GIT_ALLOWED_HOSTS", DEFAULT_GIT_ALLOWED_HOSTS)
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def _host_allows_token(host):
    """Токен уходит только на известный хост по https (порт по умолчанию)."""
    raw = (host or "").strip().lower()
    if not raw:
        return False
    if raw.startswith("["):
        return False
    if ":" in raw and raw.rsplit(":", 1)[1] != "443":
        return False
    if "://" in raw:
        return False
    return _host_name(raw) in _git_allowed_hosts()


def _is_github_host(host):
    return _host_name(host) == "github.com"


def _host_is_private(host):
    """Внутренний ли адрес у хоста: localhost, частные и служебные IP."""
    hostname = host.split(":")[0].strip("[]").lower()
    if not hostname:
        return True
    if hostname == "localhost" or hostname.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        # Имя без точки — внутреннее имя локальной сети.
        return "." not in hostname
    return not address.is_global or address.is_multicast or address.is_reserved


def parse_repo_url(repo_url):
    cleaned = normalize_repo_url(repo_url)
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]

    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise PipelineError(
            f"Некорректная ссылка на репозиторий: {repo_url!r}. "
            "Ожидается https://github.com/owner/repo или https://gitlab.com/owner/repo"
        )
    if parsed.username or parsed.password:
        raise PipelineError(
            "Не указывайте логин и пароль в ссылке — используйте поле токена."
        )

    host = parsed.netloc.lower()
    if _host_is_private(host) and not _allow_private_repos():
        raise PipelineError(
            "Ссылки на внутренние адреса запрещены. "
            "Разрешите их переменной ALLOW_PRIVATE_REPOS=1."
        )
    parts = [part for part in parsed.path.split("/") if part]
    for part in parts:
        if part in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._-]+", part):
            raise PipelineError(
                f"Недопустимый путь в ссылке на репозиторий: {repo_url!r}"
            )
    # GitLab добавляет к ссылкам на файлы и ветки раздел /-/... — отрезаем его.
    if "-" in parts:
        parts = parts[: parts.index("-")]
    if len(parts) < 2:
        raise PipelineError(f"В ссылке нет владельца и репозитория: {repo_url!r}")

    # В GitLab (в том числе своём) репозиторий может лежать в подгруппе:
    # group/subgroup/repo. У GitHub путь всегда owner/repo.
    if "github" in host and "gitlab" not in host:
        return host, parts[0], parts[1]
    return host, "/".join(parts[:-1]), parts[-1]


def branch_candidates_from_url(repo_url):
    """Ветка из ссылки на ветку: .../tree/<ветка> (GitHub) или .../-/tree/<ветка>.

    Ветка может содержать «/», а после неё — путь к папке. Поэтому отдаём
    варианты от самого длинного к самому короткому: рабочий проверит клон.
    """
    try:
        parsed = urlparse(normalize_repo_url(repo_url))
    except ValueError:
        return []
    parts = [part for part in parsed.path.split("/") if part]
    if "tree" not in parts:
        return []
    tail = parts[parts.index("tree") + 1 :]
    if "-" in tail:
        tail = tail[: tail.index("-")]
    return ["/".join(tail[:size]) for size in range(len(tail), 0, -1)]


def _validate_branch_name(branch):
    if branch and (
        branch.startswith("-")
        or ".." in branch
        or not re.fullmatch(r"[A-Za-z0-9._/-]+", branch)
    ):
        raise PipelineError(f"Некорректное имя ветки: {branch!r}")


def cleanup_stale_dirs(name=None):
    """Удаляет копии workspace/<repo>.stale-<ts>, оставшиеся после ошибки прав.

    Без name чистит все такие копии во всём workspace (вызывается при старте).
    """
    if not WORKSPACE_DIR.is_dir():
        return
    mask = f"{name}.stale-*" if name else "*.stale-*"
    for stale in WORKSPACE_DIR.glob(mask):
        if not stale.is_dir():
            continue
        try:
            shutil.rmtree(stale)
            log(f"🧹 Удалена старая копия {stale.name}")
        except OSError:
            log(f"⚠️  Не удалось удалить старую копию {stale.name}")


def _prepare_destination(dest, force):
    cleanup_stale_dirs(dest.name)
    if dest.exists() and any(dest.iterdir()):
        inside_workspace = WORKSPACE_DIR.resolve() in dest.parents
        if not (force or inside_workspace):
            raise PipelineError(
                f"Папка {dest} уже существует. Используйте --force, чтобы перезаписать её."
            )
        log(f"♻️  Очищаю {dest}")
        try:
            shutil.rmtree(dest)
        except OSError as exc:
            # Старая папка могла остаться от запуска под другим пользователем
            # (например, root). Переименовываем её рядом и клонируем заново.
            stale = dest.with_name(f"{dest.name}.stale-{int(time.time())}")
            try:
                dest.rename(stale)
            except OSError:
                raise PipelineError(
                    f"Нет прав удалить папку {dest}: {exc}. "
                    "Удалите её вручную или смените владельца на uid 10001."
                ) from exc
            log(f"⚠️  Не удалось удалить {dest}, перенёс в {stale.name}")
    dest.mkdir(parents=True, exist_ok=True)


def _clone_first_available(host, owner, repo, dest, token, candidates, cancel_event):
    for candidate in candidates:
        if git_clone(host, owner, repo, dest, token, candidate, cancel_event=cancel_event):
            log(f"✅ Репозиторий скачан: {dest} (ветка {candidate})")
            return True
        if dest.exists():
            shutil.rmtree(dest)
            dest.mkdir(parents=True, exist_ok=True)
    return False


def clone_repository(
    repo_url, destination=None, token="", branch=None, force=False, cancel_event=None
):
    """Скачивает код репозитория GitHub/GitLab в workspace/<repo> (или в destination)."""
    _check_cancel(cancel_event)
    host, owner, repo = parse_repo_url(repo_url)
    token = token or read_setting("GIT_TOKEN") or read_setting("GITHUB_TOKEN")
    _validate_branch_name(branch)

    dest = (
        Path(destination).expanduser().resolve()
        if destination
        else (WORKSPACE_DIR / repo).resolve()
    )
    _prepare_destination(dest, force)
    log(f"📥 Копирование {owner}/{repo} ({host}) -> {dest}")

    # Ссылка вида .../tree/<ветка> задаёт ветку, если она не указана явно.
    candidates = [branch] if branch else branch_candidates_from_url(repo_url)
    if _clone_first_available(host, owner, repo, dest, token, candidates, cancel_event):
        return dest

    branch = candidates[-1] if candidates else None
    log("⚠️  git clone не удался — скачиваю архив репозитория")
    _check_cancel(cancel_event)
    download_archive(host, owner, repo, branch, token, dest, cancel_event=cancel_event)
    log(f"✅ Архив распакован: {dest}")
    return dest

def git_clone(host, owner, repo, dest, token, branch, cancel_event=None):
    git = shutil.which("git")
    if not git:
        return False

    clone_url = f"https://{host}/{owner}/{repo}.git"

    command = [git, "clone", "--depth", "1", "--quiet", "--no-tags"]
    if branch:
        command += ["--branch", branch]
    command += [clone_url, str(dest)]

    environment = os.environ.copy()
    environment["GIT_TERMINAL_PROMPT"] = "0"  # не зависать на запросе пароля
    if token and _host_allows_token(host):
        # Токен передаётся через окружение git (extraheader), а не в адресе
        # и не в аргументах: он не попадёт в лог и список процессов.
        # Чужой хост токен не получит: только белый список GIT_ALLOWED_HOSTS.
        user = "x-access-token" if _is_github_host(host) else "oauth2"
        basic = base64.b64encode(f"{user}:{token}".encode("utf-8")).decode("ascii")
        environment["GIT_CONFIG_COUNT"] = "1"
        environment["GIT_CONFIG_KEY_0"] = f"http.https://{host}/.extraheader"
        environment["GIT_CONFIG_VALUE_0"] = f"Authorization: Basic {basic}"

    try:
        result = run_process(
            command,
            cancel_event=cancel_event,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except OSError:
        return False
    if result.returncode != 0:
        message = (result.stderr or "").strip().splitlines()
        if message:
            log(f"   git: {message[-1]}")
        return False
    return True


def git_last_commit_seconds(source):
    """Время последнего коммита из скачанного кода (git log), в секундах."""
    git = shutil.which("git")
    if not git or not source:
        return None
    try:
        result = subprocess.run(
            [git, "-C", str(source), "log", "-1", "--format=%ct"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    value = result.stdout.strip()
    return int(value) if value.isdigit() else None


def git_branch_name(source):
    """Ветка скачанного кода из git, иначе None."""
    git = shutil.which("git")
    if not git or not source:
        return None
    try:
        result = subprocess.run(
            [git, "-C", str(source), "rev-parse", "--abbrev-ref", "HEAD"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    value = result.stdout.strip()
    return value if value and value != "HEAD" else None


def iso_to_timestamp(value):
    """Дата ISO 8601 из API GitHub/GitLab в секундах unix."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _commit_api_request(host, owner, repo, branch, token, headers):
    if _is_github_host(host):
        url = f"https://api.github.com/repos/{owner}/{repo}/commits"
        params = {"per_page": 1}
        if branch:
            params["sha"] = branch
        if token:
            headers["Authorization"] = f"token {token}"
        return url, params
    project = quote(f"{owner}/{repo}", safe="")
    url = f"https://{host}/api/v4/projects/{project}/repository/commits"
    params = {"per_page": 1}
    if branch:
        params["ref_name"] = branch
    if token:
        headers["PRIVATE-TOKEN"] = token
    return url, params


def _commit_timestamp(commit):
    first = commit or {}
    inner = first.get("commit") or {}
    return iso_to_timestamp(
        (inner.get("committer") or {}).get("date")
        or (inner.get("author") or {}).get("date")
        or first.get("committed_date")
        or first.get("created_at")
    )


def api_last_commit_seconds(repo_url, branch=None, token=""):
    """Время последнего коммита из API GitHub/GitLab (если git недоступен)."""
    if requests is None:
        return None
    try:
        host, owner, repo = parse_repo_url(repo_url)
    except PipelineError:
        return None

    token = token or read_setting("GIT_TOKEN") or read_setting("GITHUB_TOKEN")
    send_token = bool(token) and _host_allows_token(host)
    headers = {"User-Agent": "TechDebtManager", "Accept": "application/json"}
    url, params = _commit_api_request(
        host, owner, repo, branch, token if send_token else "", headers
    )
    try:
        commits = request_get(url, params=params, headers=headers, timeout=30).json()
    except (requests.RequestException, ValueError):
        return None
    if not isinstance(commits, list) or not commits:
        return None
    return _commit_timestamp(commits[0])

def last_commit_seconds(source=None, repo_url="", branch=None, token=""):
    """Время последнего коммита репозитория: git в скачанном коде, иначе API."""
    seconds = git_last_commit_seconds(source)
    if seconds is None and repo_url:
        seconds = api_last_commit_seconds(repo_url, branch, token)
    return seconds


def apply_last_commit_date(metrics, source=None, repo_url="", branch=None, token=""):
    """Ставит в метрику last_commit_date дату коммита вместо даты анализа.

    SonarQube запускается с sonar.scm.disabled=true и без истории git кладёт в
    эту метрику дату анализа. Поэтому дату берём из клона репозитория.
    """
    seconds = last_commit_seconds(source, repo_url, branch, token)
    if seconds is None:
        return False

    value = str(seconds * 1000)
    for metric in metrics:
        if metric.get("key") == "last_commit_date":
            metric["value"] = value
            break
    else:
        metrics.append(
            {
                "key": "last_commit_date",
                "name": "Date of Last Commit",
                "description": None,
                "domain": "SCM",
                "type": "MILLISEC",
                "direction": 0,
                "value": value,
            }
        )

    log(
        "🗓️  Последний коммит репозитория: "
        + time.strftime("%d.%m.%Y %H:%M", time.localtime(seconds))
    )
    return True


# ---------------------------------------------------------------------------
# 1.1 Метрики репозитория через GitHub/GitLab API
# ---------------------------------------------------------------------------

def _average_merge_hours(requests_list):
    """Среднее время от создания запроса на слияние до merge, в часах."""
    durations = []
    for item in requests_list or []:
        created = iso_to_timestamp(item.get("created_at"))
        merged = iso_to_timestamp(item.get("merged_at") or item.get("merged_date"))
        if created is not None and merged is not None and merged >= created:
            durations.append((merged - created) / 3600)
    if not durations:
        return None
    return round(sum(durations) / len(durations), 1)


def _api_get_json(url, headers, params=None):
    try:
        response = request_get(url, headers=headers, params=params, timeout=30)
        return response.json()
    except (requests.RequestException, ValueError):
        return None


def _api_get_parallel(tasks, headers):
    """Запрашивает несколько адресов API одновременно."""
    if not tasks:
        return {}
    results = {}
    with ThreadPoolExecutor(max_workers=min(8, len(tasks))) as pool:
        futures = {
            name: pool.submit(_api_get_json, url, headers, params)
            for name, (url, params) in tasks.items()
        }
        for name, future in futures.items():
            try:
                results[name] = future.result()
            except Exception:  # noqa: BLE001 — одна ошибка не ломает сбор метрик
                results[name] = None
    return results


def _github_authors(commits):
    return {
        (
            (item.get("author") or {}).get("login")
            or (item.get("commit") or {}).get("author", {}).get("email")
            or item.get("sha")
        )
        for item in commits
        if isinstance(item, dict)
    }


def _collect_github_metrics(owner, repo, headers, branch, since_iso):
    api = "https://api.github.com"
    commit_params = {"since": since_iso, "per_page": 100}
    if branch:
        commit_params["sha"] = branch
    fetched = _api_get_parallel(
        {
            "info": (f"{api}/repos/{owner}/{repo}", None),
            "commits": (f"{api}/repos/{owner}/{repo}/commits", commit_params),
            "contributors": (f"{api}/repos/{owner}/{repo}/contributors", {"per_page": 100}),
            "pulls": (
                f"{api}/repos/{owner}/{repo}/pulls",
                {"state": "all", "per_page": 100, "sort": "updated", "direction": "desc"},
            ),
        },
        headers,
    )
    info = fetched.get("info")
    if not isinstance(info, dict):
        log(f"⚠️  GitHub API не отдал метрики для {owner}/{repo}")
        return None
    commits = fetched.get("commits") or []
    contributors = fetched.get("contributors") or []
    pulls = fetched.get("pulls") or []
    return {
        "provider": "github",
        "repo": f"{owner}/{repo}",
        "default_branch": info.get("default_branch"),
        "stars": info.get("stargazers_count"),
        "forks": info.get("forks_count"),
        "open_issues": info.get("open_issues_count"),
        "language": info.get("language"),
        "created_at": info.get("created_at"),
        "pushed_at": info.get("pushed_at"),
        "commits_last_90_days": len(commits),
        "active_authors_last_90_days": len(_github_authors(commits)),
        "contributors": len(contributors),
        "pull_requests_recent": len(pulls),
        "open_pull_requests_recent": sum(
            1 for item in pulls if isinstance(item, dict) and item.get("state") == "open"
        ),
        "avg_merge_hours": _average_merge_hours(pulls),
    }


def _gitlab_open_issues(issue_stats, info):
    if isinstance(issue_stats, dict):
        opened = ((issue_stats.get("statistics") or {}).get("counts") or {}).get("opened")
        if opened:
            return opened
    return info.get("open_issues_count")


def _collect_gitlab_metrics(host, owner, repo, headers, branch, since_iso):
    api = f"https://{host}/api/v4"
    project = quote(f"{owner}/{repo}", safe="")
    commit_params = {"since": since_iso, "per_page": 100}
    if branch:
        commit_params["ref_name"] = branch
    fetched = _api_get_parallel(
        {
            "info": (f"{api}/projects/{project}", None),
            "commits": (f"{api}/projects/{project}/repository/commits", commit_params),
            "contributors": (
                f"{api}/projects/{project}/repository/contributors",
                {"per_page": 100},
            ),
            "merges": (
                f"{api}/projects/{project}/merge_requests",
                {"state": "merged", "per_page": 100, "order_by": "updated_at"},
            ),
            "opened": (
                f"{api}/projects/{project}/merge_requests",
                {"state": "opened", "per_page": 100},
            ),
            "issue_stats": (f"{api}/projects/{project}/issues_statistics", None),
        },
        headers,
    )
    info = fetched.get("info")
    if not isinstance(info, dict):
        log(f"⚠️  GitLab API не отдал метрики для {owner}/{repo}")
        return None
    commits = fetched.get("commits") or []
    contributors = fetched.get("contributors") or []
    merges = fetched.get("merges") or []
    opened = fetched.get("opened") or []
    authors = {
        item.get("author_name") or item.get("author_email") or item.get("id")
        for item in commits
        if isinstance(item, dict)
    }
    return {
        "provider": "gitlab",
        "repo": f"{owner}/{repo}",
        "default_branch": info.get("default_branch"),
        "stars": info.get("star_count"),
        "forks": info.get("forks_count"),
        "open_issues": _gitlab_open_issues(fetched.get("issue_stats") or {}, info),
        "language": None,
        "created_at": info.get("created_at"),
        "pushed_at": info.get("last_activity_at"),
        "commits_last_90_days": len(commits),
        "active_authors_last_90_days": len(authors),
        "contributors": len(contributors),
        "merge_requests_recent": len(merges),
        "open_merge_requests_recent": len(opened),
        "avg_merge_hours": _average_merge_hours(merges),
    }


def collect_repo_metrics(repo_url, branch=None, token=""):
    """Собирает метрики активности репозитория из GitHub/GitLab API.

    Ошибки сети и API не прерывают проверку: возвращается то, что удалось
    получить, или пустой словарь.
    """
    if requests is None:
        return {}
    try:
        host, owner, repo = parse_repo_url(repo_url)
    except PipelineError:
        return {}

    token = token or read_setting("GIT_TOKEN") or read_setting("GITHUB_TOKEN")
    send_token = bool(token) and _host_allows_token(host)
    headers = {"User-Agent": "TechDebtManager", "Accept": "application/json"}
    since_iso = (datetime.now(timezone.utc) - timedelta(days=90)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )

    if _is_github_host(host):
        if send_token:
            headers["Authorization"] = f"token {token}"
        metrics = _collect_github_metrics(owner, repo, headers, branch, since_iso)
    else:
        if send_token:
            headers["PRIVATE-TOKEN"] = token
        metrics = _collect_gitlab_metrics(host, owner, repo, headers, branch, since_iso)
    if metrics is None:
        return {}

    metrics["fetched_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    log(
        f"📊 Метрики {metrics['provider']} API: коммитов за 90 дней — "
        f"{metrics.get('commits_last_90_days')}, авторов — "
        f"{metrics.get('active_authors_last_90_days')}, участников — "
        f"{metrics.get('contributors')}"
    )
    return metrics

def _archive_request(host, owner, repo, branch, token, headers):
    if _is_github_host(host):
        url = f"https://api.github.com/repos/{owner}/{repo}/tarball"
        if branch:
            url += f"/{quote(branch)}"
        if token and _host_allows_token(host):
            headers["Authorization"] = f"token {token}"
        return "tar", url, None
    project = quote(f"{owner}/{repo}", safe="")
    url = f"https://{host}/api/v4/projects/{project}/repository/archive.zip"
    params = {"sha": branch} if branch else None
    if token and _host_allows_token(host):
        headers["PRIVATE-TOKEN"] = token
    return "zip", url, params


def _fetch_archive(url, headers, params, archive_path, cancel_event):
    last_error = None
    for attempt in range(1, HTTP_RETRIES + 1):
        _check_cancel(cancel_event)
        try:
            with requests.get(
                url,
                headers=headers,
                params=params,
                stream=True,
                timeout=180,
                allow_redirects=True,
            ) as response:
                response.raise_for_status()
                with archive_path.open("wb") as handle:
                    for chunk in response.iter_content(chunk_size=262144):
                        _check_cancel(cancel_event)
                        handle.write(chunk)
            return
        except requests.RequestException as exc:
            last_error = exc
            if attempt >= HTTP_RETRIES:
                break
            delay = HTTP_RETRY_DELAY * (2 ** (attempt - 1))
            log(
                f"⚠️  Сбой загрузки: {exc}. Повтор {attempt + 1}/{HTTP_RETRIES} через {delay:.1f} с"
            )
            _wait_cancel(cancel_event, delay)
    raise PipelineError(f"Не удалось скачать архив репозитория: {last_error}") from last_error


def download_archive(host, owner, repo, branch, token, dest, cancel_event=None):
    _check_cancel(cancel_event)
    require_requests()
    headers = {"User-Agent": "TechDebtManager"}
    kind, url, params = _archive_request(host, owner, repo, branch, token, headers)
    suffix = ".tar.gz" if kind == "tar" else ".zip"
    with tempfile.TemporaryDirectory() as tmp_dir:
        archive_path = Path(tmp_dir) / f"repository{suffix}"
        _fetch_archive(url, headers, params, archive_path, cancel_event)
        if kind == "tar":
            extract_tar(archive_path, dest)
        else:
            extract_zip(archive_path, dest)

def drop_archive_root(names):
    """Определяет единственную корневую папку архива GitHub/GitLab."""
    roots = {name.split("/", 1)[0] for name in names if name}
    return roots.pop() if len(roots) == 1 else None


def _archive_member_name(name, root):
    if root:
        if name == root or not name.startswith(f"{root}/"):
            return None
        name = name[len(root) + 1:]
    if not name or name.startswith("/") or ".." in Path(name).parts:
        return None
    return name


def _safe_tar_members(archive):
    members = archive.getmembers()
    root = drop_archive_root([member.name for member in members])
    prepared = []
    for member in members:
        name = _archive_member_name(member.name, root)
        if not name or member.issym() or member.islnk():
            # Ссылки в архиве не создаём: они могут вывести за пределы папки.
            continue
        member.name = name
        prepared.append(member)
    return prepared


def extract_tar(archive_path, dest):
    with tarfile.open(archive_path) as archive:
        prepared = _safe_tar_members(archive)
        try:
            archive.extractall(dest, members=prepared, filter="data")
        except TypeError:  # Python < 3.12
            archive.extractall(dest, members=prepared)

def extract_zip(archive_path, dest):
    dest_root = Path(dest).resolve()
    with zipfile.ZipFile(archive_path) as archive:
        root = drop_archive_root(archive.namelist())
        for info in archive.infolist():
            name = info.filename
            if root:
                if name == root:
                    continue
                if not name.startswith(f"{root}/"):
                    continue
                name = name[len(root) + 1:]
            if not name or name.endswith("/"):
                continue
            target = (dest_root / name).resolve()
            if target != dest_root and dest_root not in target.parents:
                # Запись за пределы папки назначения запрещена.
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, target.open("wb") as handle:
                shutil.copyfileobj(source, handle)


# ---------------------------------------------------------------------------
# 2. SonarQube: запуск анализа и сбор результатов
# ---------------------------------------------------------------------------

def sonar_get(path, sonar_url, sonar_token, params=None):
    require_requests()
    url = f"{sonar_url.rstrip('/')}{path}"
    auth = (sonar_token, "") if sonar_token else None
    try:
        response = request_get(url, params=params, auth=auth, timeout=60)
        return response.json()
    except requests.RequestException as exc:
        raise PipelineError(f"Запрос к SonarQube {path} не удался: {exc}") from exc


def get_all_metrics_definitions(sonar_url, sonar_token):
    metrics = []
    page = 1
    while True:
        data = sonar_get("/api/metrics/search", sonar_url, sonar_token, {"p": page, "ps": 500})
        batch = data.get("metrics", [])
        metrics.extend(batch)
        if not batch or len(metrics) >= data.get("total", 0):
            return metrics
        page += 1
        time.sleep(0.1)


def get_project_measures(project_key, metric_keys, sonar_url, sonar_token):
    measures = {}
    for start in range(0, len(metric_keys), 100):
        chunk = metric_keys[start:start + 100]
        data = sonar_get(
            "/api/measures/component",
            sonar_url,
            sonar_token,
            {"component": project_key, "metricKeys": ",".join(chunk)},
        )
        for measure in data.get("component", {}).get("measures", []):
            measures[measure["metric"]] = measure.get("value")
        time.sleep(0.1)
    return measures


def get_project_issues(project_key, sonar_url, sonar_token):
    issues = []
    page = 1
    while True:
        data = sonar_get(
            "/api/issues/search",
            sonar_url,
            sonar_token,
            {
                "componentKeys": project_key,
                "p": page,
                "ps": 500,
                "resolved": "false",
            },
        )
        batch = data.get("issues", [])
        issues.extend(batch)
        if not batch or len(issues) >= data.get("total", 0):
            break
        page += 1
        time.sleep(0.1)
    return issues


def collect_sonar_data(
    project_key,
    sonar_url,
    sonar_token,
    output_path=SONAR_DATA_PATH,
    source=None,
    repo_url="",
    branch=None,
    token="",
    repo_metrics=None,
):
    """Собирает все метрики и открытые issues проекта в один JSON-файл."""
    log("🔎 Сбор метрик SonarQube...")
    definitions = get_all_metrics_definitions(sonar_url, sonar_token)
    measures = get_project_measures(
        project_key, [item["key"] for item in definitions], sonar_url, sonar_token
    )

    metrics = [
        {
            "key": definition.get("key"),
            "name": definition.get("name"),
            "description": definition.get("description"),
            "domain": definition.get("domain"),
            "type": definition.get("type"),
            "direction": definition.get("direction"),
            "value": measures.get(definition.get("key")),
        }
        for definition in definitions
    ]

    # Дату последнего коммита SonarQube не может дать без SCM — берём из репозитория.
    apply_last_commit_date(metrics, source, repo_url, branch, token)

    # Метрики активности репозитория из GitHub/GitLab API (необязательные).
    if repo_metrics is None and repo_url:
        repo_metrics = collect_repo_metrics(repo_url, branch, token)

    issues = get_project_issues(project_key, sonar_url, sonar_token)
    localize_sonar_issues(issues)

    payload = {
        "project_key": project_key,
        "sonar_url": sonar_url,
        "generated_at": time.strftime(TIMESTAMP_FORMAT),
        "metrics": metrics,
        "issues": issues,
        "repo_metrics": repo_metrics or {},
    }

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, indent=4, ensure_ascii=False), encoding="utf-8"
    )

    values = {metric["key"]: metric["value"] for metric in metrics}
    log(
        f"🐞 Issues: {len(issues)} | багов: {values.get('bugs', 0)} | "
        f"код-смеллов: {values.get('code_smells', 0)} | "
        f"покрытие: {values.get('coverage', 0)}%"
    )
    log(f"💾 Данные SonarQube сохранены: {output_path}")
    return payload


def write_empty_sonar_data(
    project_key,
    sonar_url,
    error,
    output_path=SONAR_DATA_PATH,
    source=None,
    repo_url="",
    branch=None,
    token="",
    repo_metrics=None,
    profile=None,
):
    """Сохраняет пустой отчёт SonarQube, если он не смог разобрать стек.

    Нужен, чтобы проверка не останавливалась: Semgrep добавит находки в этот
    же файл, а причина пропуска SonarQube сохранится в поле sonar_error.
    """
    if repo_metrics is None and repo_url:
        repo_metrics = collect_repo_metrics(repo_url, branch, token)
    if profile is None:
        profile = detect_project_profile(source) if source else {}
    payload = {
        "project_key": project_key,
        "sonar_url": sonar_url,
        "generated_at": time.strftime(TIMESTAMP_FORMAT),
        "metrics": [],
        "issues": [],
        "repo_metrics": repo_metrics or {},
        "sonar_error": str(error),
        "profile": {
            "kinds": profile.get("kinds", []),
            "languages": profile.get("languages", {}),
            "sonar_supported": profile.get("supported", []),
            "semgrep_supported": profile.get("semgrep_supported", []),
        },
    }
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, indent=4, ensure_ascii=False), encoding="utf-8"
    )
    log(f"⚠️  Отчёт SonarQube пустой ({error}). Данные сохранены: {output_path}")
    return payload


def wait_for_sonarqube(sonar_url, timeout=DEFAULT_TIMEOUT, cancel_event=None):
    """Ждёт, пока SonarQube поднимется и отдаст статус UP."""
    require_requests()
    url = f"{sonar_url.rstrip('/')}/api/system/status"
    deadline = time.time() + timeout
    while time.time() < deadline:
        _check_cancel(cancel_event)
        try:
            response = requests.get(url, timeout=10)
            if response.ok and response.json().get("status") == "UP":
                log("✅ SonarQube готов к работе")
                return True
        except requests.RequestException:
            pass
        log("   ... SonarQube ещё запускается")
        _wait_cancel(cancel_event, 5)
    return False


def sonar_working_directory(project_key):
    """Рабочая папка sonar-scanner в /tmp контейнера, а не в папке проекта.

    Анализатор JavaScript/TypeScript раскладывает в рабочую папку около
    10 000 файлов eslint-bridge. На диске Windows через bind-mount это
    занимает минуты, в /tmp контейнера — секунды.
    """
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", str(project_key or "project"))
    return Path(tempfile.gettempdir()) / "sonar-work" / safe


def read_ce_task_id(source, work_dir=None):
    """Возвращает ceTaskId из отчёта sonar-scanner или Scanner for MSBuild."""
    source = Path(source)
    reports = []
    if work_dir:
        reports.append(Path(work_dir) / REPORT_TASK_FILENAME)
    reports.append(source / SONAR_WORK_DIRNAME / REPORT_TASK_FILENAME)
    try:
        # Scanner for MSBuild кладёт отчёт в .sonarqube/out/...
        reports.extend((source / ".sonarqube").rglob(REPORT_TASK_FILENAME))
    except OSError:
        pass

    for report in reports:
        try:
            for line in report.read_text(encoding="utf-8").splitlines():
                key, separator, value = line.partition("=")
                if separator and key.strip() == "ceTaskId" and value.strip():
                    return value.strip()
        except OSError:
            continue
    return None


def _ce_task_error(task):
    error = task.get("error") or {}
    detail = task.get("errorMsg") or error.get("message") or ""
    message = "SonarQube не смог обработать отчёт"
    if detail:
        return PipelineError(f"{message}: {detail}")
    return PipelineError(f"{message} — смотрите логи задачи в интерфейсе.")


def _wait_ce_task(task_id, sonar_url, auth, deadline, cancel_event):
    url = f"{sonar_url.rstrip('/')}/api/ce/task"
    while time.time() < deadline:
        _check_cancel(cancel_event)
        try:
            response = requests.get(
                url, params={"id": task_id}, auth=auth, timeout=15
            )
            if response.ok:
                task = response.json().get("task") or {}
                status = task.get("status")
                if status == "SUCCESS":
                    log("✅ SonarQube обработал отчёт")
                    return True
                if status in ("FAILED", "CANCELED"):
                    raise _ce_task_error(task)
        except requests.RequestException:
            pass
        log("   ... SonarQube обрабатывает отчёт")
        _wait_cancel(cancel_event, 2)
    return False


def _ce_component_finished(data):
    """Готова ли обработка отчёта по ответу /api/ce/component."""
    current = data.get("current") or {}
    queue = data.get("queue") or []
    status = current.get("status")
    if status in ("FAILED", "CANCELED"):
        raise PipelineError(
            "SonarQube не смог обработать отчёт — смотрите логи задачи в интерфейсе."
        )
    if status == "SUCCESS" and not queue:
        return True
    return not current and not queue


def _wait_ce_component(project_key, sonar_url, auth, deadline, cancel_event):
    url = f"{sonar_url.rstrip('/')}/api/ce/component"
    _wait_cancel(cancel_event, 2)  # даём SonarQube поставить задачу в очередь
    while time.time() < deadline:
        _check_cancel(cancel_event)
        try:
            response = requests.get(
                url, params={"component": project_key}, auth=auth, timeout=15
            )
            if response.ok and _ce_component_finished(response.json()):
                return True
        except requests.RequestException:
            pass
        log("   ... SonarQube обрабатывает отчёт")
        _wait_cancel(cancel_event, 3)
    return False


def wait_for_computation(
    project_key,
    sonar_url,
    sonar_token,
    timeout=DEFAULT_TIMEOUT,
    task_id=None,
    cancel_event=None,
):
    """Ждёт завершения фоновой обработки отчёта (Compute Engine).

    Если известен ceTaskId, следит за конкретной задачей: это точнее, чем
    /api/ce/component, где последняя успешная задача остаётся в current.
    """
    require_requests()
    auth = (sonar_token, "") if sonar_token else None
    deadline = time.time() + timeout
    if task_id:
        done = _wait_ce_task(task_id, sonar_url, auth, deadline, cancel_event)
    else:
        done = _wait_ce_component(project_key, sonar_url, auth, deadline, cancel_event)
    if not done:
        log("⚠️  SonarQube всё ещё обрабатывает отчёт — собираю то, что уже доступно")
    return done

def find_compose_command():
    if shutil.which("docker"):
        try:
            subprocess.run(
                ["docker", "compose", "version"],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return ["docker", "compose"]
        except subprocess.CalledProcessError:
            pass
    if shutil.which("docker-compose"):
        return ["docker-compose"]
    raise PipelineError(
        "Не найден Docker Compose. Установите Docker Desktop и повторите запуск."
    )


def start_sonarqube(compose_file=SONAR_COMPOSE_FILE):
    compose_file = Path(compose_file)
    if not compose_file.is_file():
        raise PipelineError(f"Не найден файл {compose_file}")

    command = find_compose_command()
    log(f"🐳 Запуск SonarQube ({compose_file.name})...")
    result = subprocess.run(
        command + ["-f", str(compose_file), "up", "-d", "sonarqube"],
        cwd=str(BASE_DIR),
        check=False,
    )
    if result.returncode != 0:
        raise PipelineError("docker compose up завершился с ошибкой — смотрите вывод выше.")


SKIP_SCAN_DIRS = {
    ".git", ".idea", ".vs", ".vscode", "node_modules", "bower_components",
    "dist", "build", "bin", "obj", "target", "out", "coverage", "TestResults",
    ".gradle", ".kotlin", ".cxx", "CMakeFiles", ".venv", "venv", "vendor",
    "Pods", "Carthage", "DerivedData", "xcuserdata", ".dart_tool", ".pub-cache",
    ".next", ".nuxt", ".svelte-kit", ".angular", ".turbo", ".parcel-cache",
    ".tox", "__pycache__", ".terraform", ".serverless", "storybook-static",
    "__MACOSX", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".expo", ".eas",
    ".maestro",
}

# Расширения исходников -> язык в терминах SonarQube.
LANGUAGE_BY_SUFFIX = {
    ".java": "Java",
    ".kt": "Kotlin",
    ".kts": "Kotlin",
    ".cs": "C#",
    ".vb": "VB.NET",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".vue": "Vue",
    ".svelte": "Svelte",
    ".html": "HTML",
    ".htm": "HTML",
    ".cshtml": "HTML",
    ".razor": "HTML",
    ".css": "CSS",
    ".scss": "CSS",
    ".less": "CSS",
    ".py": "Python",
    ".php": "PHP",
    ".go": "Go",
    ".rb": "Ruby",
    ".scala": "Scala",
    ".groovy": "Groovy",
    ".sql": "SQL",
    ".xml": "XML",
    ".swift": "Swift",
    ".dart": "Dart",
    ".c": CPP_LANGUAGE,
    ".cc": CPP_LANGUAGE,
    ".cpp": CPP_LANGUAGE,
    ".h": CPP_LANGUAGE,
    ".hpp": CPP_LANGUAGE,
    ".rs": "Rust",
    ".m": "Objective-C",
    ".mm": "Objective-C",
    ".tf": "Terraform",
    ".tfvars": "Terraform",
}

# Языки, которые разбирает открытая SonarQube Community Edition (то, что у нас запущено).
COMMUNITY_LANGUAGES = {
    "Java", "Kotlin", "C#", "VB.NET", "JavaScript", "TypeScript", "Vue", "Svelte",
    "HTML", "CSS", "Python", "PHP", "Go", "Ruby", "Scala", "Groovy", "XML", "SQL",
    "Terraform", "Docker",
}

# Языки, которые разбирает Semgrep CE: он закрывает Swift, Objective-C, Dart,
# C/C++, Rust и другие стеки, которых нет в открытой SonarQube.
SEMGREP_LANGUAGES = {
    "Java", "Kotlin", "C#", "JavaScript", "TypeScript", "Vue", "HTML",
    "Python", "PHP", "Go", "Ruby", "Scala", "XML", "Swift", "Dart",
    CPP_LANGUAGE, "Rust", "Objective-C", "Terraform", "Docker",
}

SCAN_EXCLUSIONS = [
    "**/.git/**", "**/.idea/**", "**/.vs/**", "**/.vscode/**",
    "**/node_modules/**", "**/bower_components/**", "**/dist/**", "**/build/**",
    "**/bin/**", "**/obj/**", "**/target/**", "**/out/**", "**/coverage/**",
    "**/TestResults/**", "**/.gradle/**", "**/.kotlin/**", "**/.cxx/**",
    "**/CMakeFiles/**", "**/cmake-build-*/**", "**/.venv/**", "**/venv/**",
    "**/vendor/**", "**/Pods/**", "**/Carthage/**", "**/DerivedData/**",
    "**/xcuserdata/**", "**/.dart_tool/**", "**/.pub-cache/**", "**/.next/**",
    "**/.nuxt/**", "**/.svelte-kit/**", "**/.angular/**", "**/.turbo/**",
    "**/.parcel-cache/**", "**/.terraform/**", "**/.serverless/**",
    "**/storybook-static/**", "**/__MACOSX/**", "**/.expo/**", "**/.eas/**",
    "**/.tox/**", "**/*.min.js", "**/*.min.css", "**/*.designer.cs",
    "**/package-lock.json", "**/yarn.lock", "**/pnpm-lock.yaml",
]

DOTNET_SUFFIXES = {".sln", CSPROJ_SUFFIX, VBPROJ_SUFFIX, ".fsproj"}

MARKER_NAMES = {
    "package.json", "pom.xml", "build.gradle", "build.gradle.kts",
    "settings.gradle", "settings.gradle.kts", "gradle.properties",
    "AndroidManifest.xml", "pubspec.yaml", "Package.swift", "go.mod",
    "Gemfile", "composer.json", REQUIREMENTS_NAME, PYPROJECT_NAME, "Pipfile",
    "CMakeLists.txt", "meson.build", "Makefile", "makefile",
    "Info.plist", "project.pbxproj", "contents.xcworkspacedata",
    "electron-builder.yml", "electron-builder.yaml", "tauri.conf.json",
    GODOT_PROJECT, "Chart.yaml", "kustomization.yaml",
}


def iter_source_files(source, limit=50000):
    """Файлы проекта без служебных каталогов (node_modules, bin, build и т.п.)."""
    source = Path(source)
    seen = 0
    for root, dirnames, filenames in os.walk(source):
        dirnames[:] = [
            name
            for name in dirnames
            if name not in SKIP_SCAN_DIRS and not name.startswith("cmake-build-")
        ]
        for name in filenames:
            yield Path(root) / name
            seen += 1
            if seen >= limit:
                return


def _read_text(path, limit=200000):
    try:
        return Path(path).read_text(encoding="utf-8", errors="ignore")[:limit]
    except OSError:
        return ""


def _marker_text(marker_paths, names, limit_files=12):
    parts = []
    for name in names:
        for path in marker_paths.get(name, [])[:limit_files]:
            parts.append(_read_text(path))
    return "\n".join(parts).lower()


def _scan_profile_files(source):
    counts = {}
    markers = set()
    marker_paths = {}

    for path in iter_source_files(source):
        suffix = path.suffix.lower()
        name = path.name
        if suffix in DOTNET_SUFFIXES:
            markers.add(suffix)
            marker_paths.setdefault(suffix, []).append(path)
        if name in MARKER_NAMES:
            markers.add(name)
            marker_paths.setdefault(name, []).append(path)
        if name == "Dockerfile" or name.startswith("Dockerfile."):
            markers.add("Dockerfile")
            marker_paths.setdefault("Dockerfile", []).append(path)
            counts["Docker"] = counts.get("Docker", 0) + 1
        if name == "ProjectVersion.txt" and path.parent.name == "ProjectSettings":
            markers.add("Unity")
        language = LANGUAGE_BY_SUFFIX.get(suffix)
        if language:
            counts[language] = counts.get(language, 0) + 1
    return counts, markers, marker_paths


def _project_detect_flags(language_set, markers, marker_paths):
    package_text = _marker_text(marker_paths, ["package.json"])
    gradle_text = _marker_text(
        marker_paths, ["build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"]
    )
    dotnet_text = _marker_text(marker_paths, [CSPROJ_SUFFIX, VBPROJ_SUFFIX, ".sln", ".fsproj"])
    python_text = _marker_text(marker_paths, [REQUIREMENTS_NAME, PYPROJECT_NAME, "Pipfile"])

    react_native = any(
        token in package_text
        for token in (
            '"react-native"', '"expo"', '"@capacitor/core"', '"cordova"',
            '"@ionic/react"', '"@ionic/angular"',
        )
    )
    electron = (
        any(token in package_text for token in ('"electron"', '"electron-builder"', '"electron-forge"'))
        or "electron-builder.yml" in markers
        or "electron-builder.yaml" in markers
    )
    tauri = "tauri.conf.json" in markers or '"@tauri-apps/api"' in package_text
    web_framework = any(
        token in package_text
        for token in (
            '"react-dom"', '"next"', '"vue"', '"@angular/core"', '"svelte"',
            '"vite"', '"webpack"', '"parcel"', '"astro"', '"nuxt"',
        )
    )
    android = (
        "AndroidManifest.xml" in markers
        or "com.android.application" in gradle_text
        or "com.android.library" in gradle_text
        or "android {" in gradle_text
    )
    flutter = "pubspec.yaml" in markers and "Dart" in language_set
    apple = bool(language_set & {"Swift", "Objective-C"}) or bool(
        markers & {"Package.swift", "project.pbxproj", "contents.xcworkspacedata"}
    )
    dotnet_mobile = any(token in dotnet_text for token in ("maui", "xamarin")) or bool(
        re.search(r"net\d+(?:\.\d+)?-(?:android|ios|maccatalyst|tvos)", dotnet_text)
    )
    dotnet_desktop = any(
        token in dotnet_text
        for token in (
            "<usewpf>true", "<usewindowsforms>true", "<outputtype>winexe",
            "microsoft.net.sdk.windowsdesktop", "microsoft.net.sdk.windowsforms",
            "avalonia", "winui", "uwp", "uno",
        )
    ) or bool(re.search(r"net\d+(?:\.\d+)?-windows", dotnet_text))
    desktop_python = any(
        token in python_text
        for token in ("pyqt", "pyside", "tkinter", "kivy", "wxpython", "pygobject", "toga")
    )
    has_dotnet = bool(markers & DOTNET_SUFFIXES)
    has_iac = "Dockerfile" in markers or "Terraform" in language_set or bool(
        markers & {"Chart.yaml", "kustomization.yaml"}
    )
    return {
        "react_native": react_native,
        "electron": electron,
        "tauri": tauri,
        "web_framework": web_framework,
        "android": android,
        "flutter": flutter,
        "apple": apple,
        "dotnet_mobile": dotnet_mobile,
        "dotnet_desktop": dotnet_desktop,
        "desktop_python": desktop_python,
        "has_dotnet": has_dotnet,
        "has_iac": has_iac,
    }


def _detect_kinds(language_set, markers, flags):
    kinds = []

    def add_if(condition, kind):
        if condition and kind not in kinds:
            kinds.append(kind)

    add_if(flags["flutter"], "мобильное/кроссплатформенное (Flutter)")
    add_if(flags["android"], "мобильное (Android)")
    add_if(flags["dotnet_mobile"], "мобильное/кроссплатформенное (.NET MAUI/Xamarin)")
    add_if(flags["react_native"], "мобильное (React Native / Expo, Capacitor, Cordova)")
    add_if(flags["apple"], "мобильное/десктоп (Apple: iOS/macOS)")
    add_if("Unity" in markers, "игра/десктоп (Unity)")
    add_if(GODOT_PROJECT in markers, "игра/десктоп (Godot)")
    add_if(flags["electron"], "десктоп (Electron)")
    add_if(flags["tauri"], "десктоп (Tauri)")
    add_if(flags["dotnet_desktop"], "десктоп (.NET: WPF/WinForms/Avalonia)")
    add_if(
        flags["has_dotnet"] and not flags["dotnet_mobile"] and not flags["dotnet_desktop"],
        "десктоп/сервер (.NET)",
    )
    add_if(flags["desktop_python"], "десктоп (Python: Qt/Tkinter)")
    add_if(CPP_LANGUAGE in language_set, "десктоп/системное (C/C++)")
    add_if("Rust" in language_set and not flags["tauri"], "системное/серверное (Rust)")

    is_web = (
        "HTML" in language_set
        or "CSS" in language_set
        or flags["web_framework"]
        or (
            language_set & {"JavaScript", "TypeScript", "Vue", "Svelte"}
            and not flags["react_native"]
            and not flags["electron"]
            and not flags["tauri"]
        )
    )
    add_if(is_web, "сайт (веб)")

    is_server = (
        ("Python" in language_set and not flags["desktop_python"])
        or language_set & {"PHP", "Go", "Ruby"}
        or markers
        & {"go.mod", "Gemfile", "composer.json", REQUIREMENTS_NAME, PYPROJECT_NAME}
    )
    add_if(is_server, "серверное приложение")
    add_if(
        language_set & {"Java", "Kotlin"} and not flags["android"],
        "JVM (сервер/десктоп)",
    )
    add_if(flags["has_iac"], "инфраструктура (IaC)")
    add_if(not kinds and bool(language_set), "конфигурации и данные")
    return kinds


def detect_project_profile(source):
    """Определяет стек и тип приложения: мобильное, сайт, десктоп, сервер, игра.

    Возвращает не только языки, но и то, какие из них проверит SonarQube,
    какие — Semgrep, и какие останутся вне обоих инструментов.
    """
    counts, markers, marker_paths = _scan_profile_files(source)
    languages = sorted(counts, key=lambda item: counts[item], reverse=True)
    language_set = set(languages)
    flags = _project_detect_flags(language_set, markers, marker_paths)
    kinds = _detect_kinds(language_set, markers, flags)
    android = flags["android"]
    return {
        "languages": counts,
        "kinds": kinds,
        "supported": [language for language in languages if language in COMMUNITY_LANGUAGES],
        "unsupported": [
            language for language in languages if language not in COMMUNITY_LANGUAGES
        ],
        "semgrep_supported": [
            language for language in languages if language in SEMGREP_LANGUAGES
        ],
        "semgrep_unsupported": [
            language for language in languages if language not in SEMGREP_LANGUAGES
        ],
        "not_covered": [
            language
            for language in languages
            if language not in COMMUNITY_LANGUAGES and language not in SEMGREP_LANGUAGES
        ],
        "dotnet": flags["has_dotnet"],
        "java_like": bool(language_set & {"Java", "Kotlin"}),
        "android": android,
        "apple": flags["apple"],
        "mobile": bool(
            flags["flutter"] or android or flags["dotnet_mobile"] or flags["react_native"] or flags["apple"]
        ),
        "desktop": bool(
            flags["electron"] or flags["tauri"] or flags["dotnet_desktop"]
            or flags["desktop_python"] or CPP_LANGUAGE in language_set
            or "Rust" in language_set or "Unity" in markers or GODOT_PROJECT in markers
        ),
    }

def _profile_kinds(profile):
    return " + ".join(profile.get("kinds") or []) or "тип не определён"


def sonar_profile_summary(profile):
    """Описание проекта для этапа SonarQube: только про SonarQube."""
    sonar = ", ".join(profile.get("supported", [])[:8]) or NO_LANGUAGES_TEXT
    summary = f"{_profile_kinds(profile)}; SonarQube проверит: {sonar}"
    if profile.get("unsupported"):
        summary += (
            "; SonarQube Community Edition не разбирает: "
            + ", ".join(profile["unsupported"])
            + " (эти языки проверит следующий этап)"
        )
    return summary


def semgrep_profile_summary(profile):
    """Описание проекта для этапа Semgrep: только про Semgrep."""
    semgrep = ", ".join(profile.get("semgrep_supported", [])[:10]) or NO_LANGUAGES_TEXT
    summary = f"{_profile_kinds(profile)}; Semgrep проверит: {semgrep}"
    if profile.get("not_covered"):
        summary += "; вне проверки обоих инструментов: " + ", ".join(profile["not_covered"])
    return summary


def profile_summary(profile):
    """Короткое описание проекта для логов и прогресса проверки."""
    kinds = " + ".join(profile.get("kinds") or []) or "тип не определён"
    sonar = ", ".join(profile.get("supported", [])[:8]) or NO_LANGUAGES_TEXT
    semgrep = ", ".join(profile.get("semgrep_supported", [])[:10]) or NO_LANGUAGES_TEXT
    summary = f"{kinds}; SonarQube проверит: {sonar}; Semgrep проверит: {semgrep}"

    if profile.get("unsupported"):
        summary += (
            "; SonarQube Community Edition не разбирает: "
            + ", ".join(profile["unsupported"])
            + " (эти языки проверяет Semgrep)"
        )
    if profile.get("not_covered"):
        summary += "; вне проверки обоих инструментов: " + ", ".join(profile["not_covered"])
    return summary


def has_java_sources(source):
    """Есть ли в проекте .java файлы вне служебных каталогов."""
    source = Path(source)
    for path in source.rglob("*.java"):
        if SKIP_SCAN_DIRS.isdisjoint(path.relative_to(source).parts[:-1]):
            return True
    return False


def scanner_error_details(log_text):
    """Короткая причина падения sonar-scanner для интерфейса."""
    lines = [line.strip() for line in (log_text or "").splitlines() if line.strip()]
    errors = [line for line in lines if "ERROR" in line and "Re-run SonarScanner" not in line]
    tail = errors[-2:] or lines[-3:]
    return " | ".join(tail)[:600]


def find_dotnet_targets(source):
    """Цели .NET для сборки: решение, затем отдельные проекты C#/VB."""
    source = Path(source)
    targets = [
        path
        for path in source.rglob("*")
        if path.suffix.lower() in DOTNET_SUFFIXES
        and SKIP_SCAN_DIRS.isdisjoint(path.relative_to(source).parts[:-1])
    ]
    solutions = sorted(
        (path for path in targets if path.suffix.lower() == ".sln"),
        key=lambda path: len(path.parts),
    )
    projects = sorted(
        (path for path in targets if path.suffix.lower() in {CSPROJ_SUFFIX, VBPROJ_SUFFIX}),
        key=lambda path: len(path.parts),
    )
    ordered = []
    if solutions:
        ordered.append(solutions[0])
    for path in projects:
        if path not in ordered:
            ordered.append(path)
    return ordered


def find_dotnet_target(source):
    """Решение/проект .NET для сборки перед анализом C# и VB.NET."""
    targets = find_dotnet_targets(source)
    return targets[0] if targets else None


def _dotnet_scanner_args(project_key, sonar_url, exclusions, work_dir):
    common = [
        f"/k:{project_key}",
        f"/n:{project_key}",
        f"/d:sonar.host.url={sonar_url}",
        "/d:sonar.scm.disabled=true",
        "/d:sonar.sourceEncoding=UTF-8",
        # Предупреждения компилятора (CS8618, CA1822 и т.п.) — не технический долг:
        # в дашборд должны попадать правила SonarQube, а не сообщения Roslyn.
        "/d:sonar.cs.roslyn.ignoreIssues=true",
        f"/d:sonar.exclusions={exclusions}",
    ]
    if work_dir:
        common.append(f"/d:sonar.working.directory={work_dir}")
    return common


def _run_dotnet_target(target, source, common, environment, output, cancel_event):
    try:
        relative = target.relative_to(source)
    except ValueError:
        relative = target
    log(f"🧪 .NET-проект: {relative} — сборка и анализ через Scanner for MSBuild")
    build_command = [
        "dotnet",
        "build",
        str(target),
        "--nologo",
        "-p:EnableWindowsTargeting=true",
    ]
    commands = [
        ("begin", ["dotnet", "sonarscanner", "begin", *common]),
        ("build", build_command),
        ("end", ["dotnet", "sonarscanner", "end"]),
    ]

    begun = False
    build_result = None
    last_result = None
    for stage, command in commands:
        _check_cancel(cancel_event)
        log("   " + " ".join(command))
        result = run_process(
            command,
            cancel_event=cancel_event,
            cwd=str(source),
            check=False,
            env=environment,
            stdout=output,
            stderr=subprocess.STDOUT,
            text=True,
        )
        last_result = result
        if stage == "begin":
            if result.returncode != 0:
                break
            begun = True
        elif stage == "build":
            build_result = result
        elif stage == "end" and (build_result is None or build_result.returncode != 0):
            log(f"⚠️  Сборка {relative} не удалась — пробую следующий проект .NET")

    succeeded = (
        begun
        and build_result is not None
        and build_result.returncode == 0
        and last_result is not None
        and last_result.returncode == 0
    )
    return succeeded, last_result


def run_dotnet_scanner(
    source,
    project_key,
    sonar_url,
    sonar_token,
    exclusions,
    output,
    cancel_event=None,
    work_dir=None,
):
    """Сборка .NET и анализ C#/VB через Scanner for MSBuild.

    Пробует решение, затем отдельные проекты: мобильные MAUI/Xamarin и
    десктопные WPF/WinForms часто не собираются целиком на Linux, но их
    библиотечные проекты собираются и проверяются. EnableWindowsTargeting
    разрешает сборку Windows-целей без Windows SDK.
    """
    source = Path(source)
    targets = find_dotnet_targets(source)
    if not targets:
        return None

    dotnet_env = os.environ.copy()
    dotnet_env["SONAR_TOKEN"] = sonar_token
    common = _dotnet_scanner_args(project_key, sonar_url, exclusions, work_dir)

    last_result = None
    for target in targets[:8]:
        succeeded, last_result = _run_dotnet_target(
            target, source, common, dotnet_env, output, cancel_event
        )
        if succeeded:
            return last_result

    log("⚠️  Ни один .NET-проект не собрался — C#/VB проверит Semgrep, остальные файлы — sonar-scanner")
    return last_result

def _try_dotnet_scan(
    source, project_key, sonar_url, sonar_token, exclusions, output, work_dir,
    profile, allow_dotnet_build, cancel_event,
):
    """Пробует .NET-анализ через сборку. Возвращает (выполнен, task_id)."""
    if profile["dotnet"] and not allow_dotnet_build:
        # Сборка dotnet build выполняет команды из файлов проекта
        # (.csproj, .targets), то есть чужой код. Поэтому она разрешена
        # только при проверке администратором. Остальным — анализ по файлам.
        log(
            "ℹ️ .NET: сборка не запускается (нужна роль администратора), "
            "анализ только по файлам"
        )
    can_build = (
        allow_dotnet_build
        and profile["dotnet"]
        and shutil.which("dotnet")
        and shutil.which("sonar-scanner")
    )
    if not can_build:
        return False, None
    dotnet_result = run_dotnet_scanner(
        source,
        project_key,
        sonar_url,
        sonar_token,
        ",".join(exclusions),
        output,
        cancel_event=cancel_event,
        work_dir=work_dir,
    )
    if dotnet_result is None or dotnet_result.returncode != 0:
        return False, None
    # Scanner for MSBuild сам запускает полный анализ (C#/VB + веб).
    # Второй проход обычного сканера исключил бы .cs из проекта и
    # закрыл бы уже найденные проблемы C#.
    log("✅ .NET-анализ завершён — C#/VB и остальные файлы проверены")
    output.seek(0)
    sys.stdout.write(output.read())
    sys.stdout.flush()
    task_id = read_ce_task_id(source, work_dir)
    if task_id:
        log(f"   Задача SonarQube: {task_id}")
    return True, task_id


def _sonar_scanner_parameters(project_key, sonar_url, exclusions, work_dir, profile):
    parameters = [
        f"-Dsonar.host.url={sonar_url}",
        f"-Dsonar.projectKey={project_key}",
        f"-Dsonar.projectName={project_key}",
        "-Dsonar.sources=.",
        "-Dsonar.sourceEncoding=UTF-8",
        "-Dsonar.scm.disabled=true",
        f"-Dsonar.exclusions={','.join(exclusions)}",
        f"-Dsonar.working.directory={work_dir}",
    ]
    if profile["java_like"]:
        # Без собранных классов Java-анализатор падает с AnalysisException
        # ("please provide compiled classes with sonar.java.binaries"). Собирать
        # Android/Gradle/Maven проект внутри контейнера нельзя, поэтому отключаем
        # проверку classpath: правила, которым нужен байткод, будут недоступны.
        parameters.append("-Dsonar.java.binaries=.")
        log("ℹ️ Java/Kotlin без собранных классов — анализ по исходникам")
    return parameters


def _run_scanner_process(parameters, source, sonar_url, sonar_token, cancel_event, output):
    scanner = shutil.which("sonar-scanner")
    if scanner:
        log("🧪 Запуск sonar-scanner...")
        scanner_env = os.environ.copy()
        scanner_env["SONAR_TOKEN"] = sonar_token
        return run_process(
            [scanner, *parameters],
            cancel_event=cancel_event,
            cwd=str(source),
            check=False,
            env=scanner_env,
            stdout=output,
            stderr=subprocess.STDOUT,
            text=True,
        )
    docker = shutil.which("docker")
    if not docker:
        raise PipelineError(
            "Не найден sonar-scanner. Установите его локально или запустите "
            "анализ в контейнере: docker compose run --rm pipeline sonar"
        )
    mount_path = str(source).replace("\\", "/")
    command = [
        docker,
        "run",
        "--rm",
        "-e",
        f"SONAR_HOST_URL={sonar_url}",
        "-e",
        f"SONAR_TOKEN={sonar_token}",
        "-v",
        f"{mount_path}:/usr/src",
        "sonarsource/sonar-scanner-cli",
        *parameters,
    ]
    log("🧪 Запуск sonar-scanner через Docker...")
    return run_process(
        command,
        cancel_event=cancel_event,
        check=False,
        stdout=output,
        stderr=subprocess.STDOUT,
        text=True,
    )


def run_sonar_scanner(
    source,
    project_key,
    sonar_url,
    sonar_token,
    cancel_event=None,
    profile=None,
    allow_dotnet_build=False,
):
    """Анализирует проект: .NET — через сборку и Scanner for MSBuild, если сборка
    разрешена (только для администратора), остальное — sonar-scanner по файлам."""
    _check_cancel(cancel_event)
    source = Path(source).resolve()
    # Хвосты прерванного скана (.scannerwork/.sonartmp) ломают следующий запуск.
    shutil.rmtree(source / SONAR_WORK_DIRNAME, ignore_errors=True)
    work_dir = sonar_working_directory(project_key)
    shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    if profile is None:
        profile = detect_project_profile(source)
    log(f"🧩 Тип проекта: {sonar_profile_summary(profile)}")

    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as output:
        exclusions = list(SCAN_EXCLUSIONS)
        used_dotnet, task_id = _try_dotnet_scan(
            source, project_key, sonar_url, sonar_token, exclusions, output,
            work_dir, profile, allow_dotnet_build, cancel_event,
        )
        if used_dotnet:
            return task_id

        parameters = _sonar_scanner_parameters(
            project_key, sonar_url, exclusions, work_dir, profile
        )
        result = _run_scanner_process(
            parameters, source, sonar_url, sonar_token, cancel_event, output
        )
        output.seek(0)
        log_text = output.read()

    if log_text:
        sys.stdout.write(log_text)
        sys.stdout.flush()

    if result.returncode != 0:
        details = scanner_error_details(log_text)
        if details:
            raise PipelineError(f"sonar-scanner завершился с ошибкой: {details}")
        raise PipelineError("sonar-scanner завершился с ошибкой — смотрите вывод выше.")

    task_id = read_ce_task_id(source, work_dir)
    if task_id:
        log(f"   Задача SonarQube: {task_id}")
    return task_id

def _semgrep_worker(source, project_key, timeout, cancel_event, profile, state):
    try:
        run_semgrep(
            source,
            project_key=project_key,
            timeout=timeout,
            cancel_event=cancel_event,
            profile=profile,
        )
    except JobCancelled as exc:
        state["cancelled"] = exc
    except PipelineError as exc:
        state["error"] = str(exc)
    except Exception as exc:  # noqa: BLE001 — Semgrep не должен валить проверку
        state["error"] = f"{type(exc).__name__}: {exc}"


def _scan_with_sonar(
    source, project_key, sonar_url, sonar_token, cancel_event, profile,
    allow_dotnet_build, sonar_timeout, stage,
):
    """Запускает sonar-scanner и ждёт Compute Engine. Возвращает текст ошибки."""
    try:
        task_id = run_sonar_scanner(
            source,
            project_key,
            sonar_url,
            sonar_token,
            cancel_event=cancel_event,
            profile=profile,
            allow_dotnet_build=allow_dotnet_build,
        )
        stage("collecting", "Собираю метрики SonarQube")
        wait_for_computation(
            project_key,
            sonar_url,
            sonar_token,
            sonar_timeout,
            task_id,
            cancel_event=cancel_event,
        )
    except JobCancelled:
        raise
    except PipelineError as exc:
        # Открытая SonarQube не разбирает часть стеков (Swift, Dart, C/C++ и др.).
        # Не прерываем проверку: Semgrep проверит проект сам.
        log(f"⚠️  SonarQube не выполнил анализ: {exc}. Продолжаю с Semgrep")
        return str(exc)
    return None


def _collect_sonar_or_empty(project_key, sonar_url, sonar_token, sonar_error, profile, common):
    if sonar_error is None:
        try:
            payload = collect_sonar_data(project_key, sonar_url, sonar_token, **common)
            return payload, None
        except JobCancelled:
            raise
        except PipelineError as exc:
            sonar_error = str(exc)
            log(f"⚠️  Не удалось собрать данные SonarQube: {sonar_error}. Продолжаю с Semgrep")
    payload = write_empty_sonar_data(
        project_key,
        sonar_url,
        sonar_error or "данные недоступны",
        profile=profile,
        **common,
    )
    return payload, sonar_error


def _merge_semgrep_after_run(project_key, profile, payload, semgrep_error, stage):
    if semgrep_error:
        log(f"⚠️  Semgrep не выполнен: {semgrep_error}")
        _remove_file(SEMGREP_DATA_PATH)
        return payload, semgrep_error
    stage(
        "semgrep",
        f"Тип проекта: {semgrep_profile_summary(profile)}. "
        "Semgrep проверил безопасность кода",
    )
    try:
        merged = merge_semgrep_into_sonar_data(project_key)
        if merged is not None:
            payload = merged
    except PipelineError as exc:
        semgrep_error = str(exc)
        log(f"⚠️  Semgrep не выполнен: {semgrep_error}")
        _remove_file(SEMGREP_DATA_PATH)
    return payload, semgrep_error


def analyze_source(
    source,
    project_key,
    sonar_url,
    sonar_token,
    cancel_event=None,
    profile=None,
    notify=None,
    options=None,
):
    """SonarQube и Semgrep за один проход: Semgrep идёт, пока SonarQube считает отчёт.

    options — словарь необязательных параметров: repo_url, branch, token,
    sonar_timeout, semgrep_timeout, skip_scan, allow_dotnet_build.
    allow_dotnet_build=True разрешает сборку .NET (dotnet build). Его ставит
    только API и только для пользователя с ролью «admin».

    Возвращает словарь: payload (общий отчёт), sonar_error, semgrep_error, profile.
    Ошибка одного инструмента не прерывает проверку — её берёт на себя другой.
    """
    options = dict(options or {})
    source = Path(source)
    if profile is None:
        profile = detect_project_profile(source)

    def stage(code, message):
        if notify is not None:
            notify(code, message)

    stage(
        "scanning",
        f"Тип проекта: {sonar_profile_summary(profile)}. "
        "SonarQube проверяет код: запускаю sonar-scanner и Semgrep",
    )

    semgrep_state = {}
    semgrep_thread = threading.Thread(
        target=_semgrep_worker,
        args=(
            source,
            project_key,
            options.get("semgrep_timeout", DEFAULT_TIMEOUT),
            cancel_event,
            profile,
            semgrep_state,
        ),
        daemon=True,
    )
    semgrep_thread.start()

    sonar_error = None
    if not options.get("skip_scan", False):
        sonar_error = _scan_with_sonar(
            source,
            project_key,
            sonar_url,
            sonar_token,
            cancel_event,
            profile,
            options.get("allow_dotnet_build", False),
            options.get("sonar_timeout", DEFAULT_TIMEOUT),
            stage,
        )

    common = {
        "source": source,
        "repo_url": options.get("repo_url") or "",
        "branch": options.get("branch"),
        "token": options.get("token") or "",
    }
    payload, sonar_error = _collect_sonar_or_empty(
        project_key, sonar_url, sonar_token, sonar_error, profile, common
    )

    semgrep_thread.join()
    if cancel_event is not None and cancel_event.is_set():
        raise JobCancelled(CANCEL_MESSAGE)
    if "cancelled" in semgrep_state:
        raise semgrep_state["cancelled"]

    payload, semgrep_error = _merge_semgrep_after_run(
        project_key, profile, payload, semgrep_state.get("error"), stage
    )
    return {
        "payload": payload,
        "sonar_error": sonar_error,
        "semgrep_error": semgrep_error,
        "profile": profile,
    }

def cleanup_stage_files():
    """Удаляет рабочие файлы этапов после сохранения отчёта в базу."""
    for path in (SONAR_DATA_PATH, SEMGREP_DATA_PATH, GIGACHAT_REPORT_PATH, ROADMAP_PATH):
        _remove_file(path)


def process_with_sonar(args, source):
    """Полный цикл SonarQube и Semgrep: (запуск сервера) -> скан -> сбор данных."""
    sonar_url = args.sonar_url.rstrip("/")

    if args.start_sonarqube:
        start_sonarqube()

    if not wait_for_sonarqube(sonar_url, args.scan_timeout):
        raise PipelineError(
            f"SonarQube недоступен по адресу {sonar_url}. "
            "Запустите: docker compose up -d sonarqube"
        )

    result = analyze_source(
        source,
        args.project_key,
        sonar_url,
        args.sonar_token,
        options={
            "repo_url": getattr(args, "repo", "") or "",
            "branch": getattr(args, "branch", None),
            "token": getattr(args, "git_token", "") or "",
            "sonar_timeout": args.scan_timeout,
            "skip_scan": args.skip_scan,
        },
    )
    return result["payload"]


# ---------------------------------------------------------------------------
# 2.1 Semgrep: статический анализ безопасности кода
# ---------------------------------------------------------------------------

def _remove_file(path):
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def semgrep_config_path():
    """Локальные правила Semgrep: из образа Docker или переопределённые в .env."""
    for name in ("SEMGREP_CONFIG", "SEMGREP_RULES_DIR"):
        value = read_setting(name)
        if value:
            return value
    return DEFAULT_SEMGREP_RULES_DIR


def _as_text_list(value):
    if isinstance(value, list):
        return [str(item) for item in value if item is not None]
    return [str(value)] if value else []


def _dict_or_empty(value):
    return value if isinstance(value, dict) else {}


def _semgrep_issue_type(category):
    category_lower = str(category or "").lower()
    if "correctness" in category_lower or "bug" in category_lower:
        return "BUG"
    if "maintain" in category_lower or "best-practice" in category_lower:
        return "CODE_SMELL"
    return "VULNERABILITY"


def normalize_semgrep_finding(result):
    """Приводит одну находку Semgrep к единому виду для JSON-отчёта."""
    if not isinstance(result, dict):
        return None
    extra = _dict_or_empty(result.get("extra"))
    meta = _dict_or_empty(extra.get("metadata"))
    start = _dict_or_empty(result.get("start"))
    end = _dict_or_empty(result.get("end"))

    raw_severity = str(extra.get("severity") or "WARNING").upper()
    severity = SEMGREP_SEVERITY_MAP.get(raw_severity, "MAJOR")
    category = str(meta.get("category") or "security")
    rule = str(result.get("check_id") or "semgrep")
    file_path = str(result.get("path") or "").replace("\\", "/")
    line = start.get("line")
    column = start.get("col")
    return {
        "id": f"{rule}:{file_path}:{line}:{column}",
        "check_id": rule,
        "rule": rule,
        "message": str(extra.get("message") or "").strip(),
        "category": category,
        "type": _semgrep_issue_type(category),
        "semgrep_severity": raw_severity,
        "severity": severity,
        "file": file_path,
        "line": line,
        "end_line": end.get("line"),
        "column": column,
        "end_column": end.get("col"),
        "cwe": _as_text_list(meta.get("cwe")),
        "owasp": _as_text_list(meta.get("owasp")),
        "confidence": meta.get("confidence"),
        "impact": meta.get("impact"),
        "likelihood": meta.get("likelihood"),
        "references": _as_text_list(meta.get("references")),
        "fix": extra.get("fix") if isinstance(extra.get("fix"), str) else None,
        "fingerprint": result.get("fingerprint") or extra.get("fingerprint"),
    }

def _semgrep_issue_key(issue):
    severity = str((issue or {}).get("severity") or "").upper()
    return (
        SEVERITY_ORDER.get(severity, 5),
        0 if (issue or {}).get("source") == "semgrep" else 1,
        str((issue or {}).get("component") or ""),
        (issue or {}).get("line") or 0,
    )


def sorted_issues(data):
    """Issues SonarQube и Semgrep в одном списке: сначала самые серьёзные."""
    return sorted(list((data or {}).get("issues") or []), key=_semgrep_issue_key)


def _semgrep_local_command(semgrep, config):
    return [
        semgrep,
        "scan",
        "--json",
        "--config",
        config,
        "--metrics",
        "off",
        "--disable-version-check",
        "--timeout",
        "30",
    ]


def _semgrep_docker_command(docker, source, local_config, config):
    mount_path = str(source).replace("\\", "/")
    container_config = config
    command = [
        docker,
        "run",
        "--rm",
        "--entrypoint",
        "semgrep",
        "-v",
        f"{mount_path}:/src:ro",
        "-w",
        "/src",
    ]
    if local_config.exists():
        local_config = local_config.resolve()
        mount_config = str(local_config).replace("\\", "/")
        if local_config.is_file():
            command += ["-v", f"{mount_config}:/semgrep-config.yml:ro"]
            container_config = "/semgrep-config.yml"
        else:
            command += ["-v", f"{mount_config}:/semgrep-rules:ro"]
            container_config = "/semgrep-rules"
    command += [
        "techdebtmanager-pipeline:latest",
        "scan",
        "--json",
        "--config",
        container_config,
        "--metrics",
        "off",
        "--disable-version-check",
        "--timeout",
        "30",
    ]
    return command


def _semgrep_run_command(command, run_cwd, cancel_event, timeout):
    try:
        return run_process(
            command,
            cancel_event=cancel_event,
            cwd=run_cwd,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except JobCancelled:
        raise
    except subprocess.TimeoutExpired as exc:
        raise PipelineError(f"Semgrep не завершился за {timeout} с") from exc
    except OSError as exc:
        raise PipelineError(f"Не удалось запустить Semgrep: {exc}") from exc


def _semgrep_raw_report(result):
    if result.stdout and result.stdout.strip():
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError:
            return None
    return None


def _semgrep_error_text(result):
    details = (result.stderr or result.stdout or "").strip().splitlines()
    tail = " | ".join(line.strip() for line in details[-3:] if line.strip())
    return f"Semgrep завершился с ошибкой (код {result.returncode}): {tail or 'нет вывода'}"


def _semgrep_run_summary(findings, raw):
    by_severity = {level: 0 for level in ("BLOCKER", "CRITICAL", "MAJOR", "MINOR", "INFO")}
    by_semgrep_severity = {level: 0 for level in ("ERROR", "WARNING", "INFO")}
    for finding in findings:
        by_severity[finding["severity"]] = by_severity.get(finding["severity"], 0) + 1
        raw_level = finding["semgrep_severity"]
        by_semgrep_severity[raw_level] = by_semgrep_severity.get(raw_level, 0) + 1
    errors = [
        {
            "type": error.get("type"),
            "message": error.get("message") or error.get("code"),
            "path": error.get("path"),
        }
        for error in raw.get("errors") or []
        if isinstance(error, dict)
    ]
    return by_severity, by_semgrep_severity, errors


def _semgrep_command_for(source, config):
    """Команда Semgrep: локальный бинарник или контейнер с правилами из образа."""
    config = str(config or semgrep_config_path())
    semgrep = shutil.which("semgrep")
    local_config = Path(config).expanduser()
    config_is_path = (
        local_config.is_absolute() or config.startswith((".", "~")) or "\\" in config
    )
    # Локальный semgrep используем, только если его правила доступны на хосте;
    # иначе запускаем semgrep из образа, где правила уже лежат в /opt/semgrep-rules.
    if semgrep and (not config_is_path or local_config.exists()):
        return _semgrep_local_command(semgrep, config), config
    docker = shutil.which("docker")
    if not docker:
        raise PipelineError(
            "Не найден semgrep. Запустите анализ в контейнере: docker compose run --rm pipeline semgrep"
        )
    return _semgrep_docker_command(docker, source, local_config, config), config


def run_semgrep(
    source,
    output_path=SEMGREP_DATA_PATH,
    project_key=None,
    config=None,
    timeout=DEFAULT_TIMEOUT,
    cancel_event=None,
    profile=None,
):
    """Запускает Semgrep CE и сохраняет нормализованный JSON-отчёт.

    В контейнере semgrep и правила уже лежат в образе, поэтому при проверке
    инструмент и правила не скачиваются из сети.
    """
    _check_cancel(cancel_event)
    source = Path(source).resolve()
    if not source.is_dir():
        raise PipelineError(f"Папка с кодом не найдена: {source}")
    if profile is None:
        profile = detect_project_profile(source)
    log(f"🧩 Тип проекта: {semgrep_profile_summary(profile)}")

    command, config = _semgrep_command_for(source, config)
    for pattern in SEMGREP_EXCLUDES:
        command += ["--exclude", pattern]

    log(f"🛡️  Запуск Semgrep (правила: {config})...")
    result = _semgrep_run_command(command, str(source), cancel_event, timeout)
    raw = _semgrep_raw_report(result)
    if not isinstance(raw, dict) or not isinstance(raw.get("results"), list):
        raise PipelineError(_semgrep_error_text(result))

    findings = []
    for item in raw.get("results") or []:
        finding = normalize_semgrep_finding(item)
        if finding:
            findings.append(finding)
    findings.sort(
        key=lambda item: (
            SEVERITY_ORDER.get(str(item.get("severity")).upper(), 5),
            item.get("file") or "",
            item.get("line") or 0,
        )
    )
    localize_semgrep_findings(findings)
    _check_cancel(cancel_event)

    by_severity, by_semgrep_severity, errors = _semgrep_run_summary(findings, raw)
    paths = _dict_or_empty(raw.get("paths"))
    scanned = paths.get("scanned") if isinstance(paths.get("scanned"), list) else []
    payload = {
        "tool": "semgrep",
        "version": raw.get("version"),
        "generated_at": time.strftime(TIMESTAMP_FORMAT),
        "project_key": project_key,
        "config": config,
        "summary": {
            "total": len(findings),
            "by_severity": by_severity,
            "by_semgrep_severity": by_semgrep_severity,
            "files_scanned": len(scanned),
            "errors": len(errors),
        },
        "findings": findings,
        "errors": errors,
        "scanned_files": scanned,
    }

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    log(
        f"🛡️  Semgrep: находок {len(findings)} (ERROR: {by_semgrep_severity.get('ERROR', 0)}, "
        f"WARNING: {by_semgrep_severity.get('WARNING', 0)}, INFO: {by_semgrep_severity.get('INFO', 0)}), "
        f"файлов: {len(scanned)}"
    )
    log(f"💾 Данные Semgrep сохранены: {output_path}")
    return payload

def _semgrep_issue(project_key, finding):
    file_path = finding.get("file") or "?"
    identifier = finding.get("fingerprint") or (
        f"{finding.get('rule')}:{file_path}:{finding.get('line')}:{finding.get('column')}"
    )
    return {
        "key": f"semgrep:{identifier}",
        "rule": finding.get("rule") or "semgrep",
        "severity": finding.get("severity") or "MAJOR",
        "type": finding.get("type") or "VULNERABILITY",
        "component": f"{project_key}:{file_path}",
        "project": project_key,
        "line": finding.get("line"),
        "message": finding.get("message") or "Находка Semgrep",
        "effort": "",
        "source": "semgrep",
        "semgrep_severity": finding.get("semgrep_severity"),
        "cwe": finding.get("cwe") or [],
        "owasp": finding.get("owasp") or [],
        "category": finding.get("category"),
    }


def merge_semgrep_into_sonar_data(project_key, sonar_path=SONAR_DATA_PATH, semgrep_path=SEMGREP_DATA_PATH):
    """Добавляет находки Semgrep в общий список проблем для GigaChat и дашборда."""
    sonar_path = Path(sonar_path)
    semgrep_path = Path(semgrep_path)
    if not sonar_path.is_file() or not semgrep_path.is_file():
        return None
    try:
        payload = json.loads(sonar_path.read_text(encoding="utf-8"))
        report = json.loads(semgrep_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PipelineError(f"Не удалось объединить данные Semgrep: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(report, dict):
        raise PipelineError("Данные Semgrep или SonarQube имеют неверный формат")

    base_issues = [
        issue
        for issue in (payload.get("issues") or [])
        if not (isinstance(issue, dict) and issue.get("source") == "semgrep")
    ]
    semgrep_issues = [
        _semgrep_issue(project_key, finding)
        for finding in report.get("findings") or []
        if isinstance(finding, dict)
    ]

    payload["issues"] = sorted(base_issues + semgrep_issues, key=_semgrep_issue_key)
    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    payload["semgrep"] = {
        "generated_at": report.get("generated_at"),
        "version": report.get("version"),
        "total": len(semgrep_issues),
        "by_severity": summary.get("by_severity") or {},
        "by_semgrep_severity": summary.get("by_semgrep_severity") or {},
    }
    sonar_path.write_text(json.dumps(payload, indent=4, ensure_ascii=False), encoding="utf-8")
    log(f"🔗 Находки Semgrep добавлены в общий отчёт: +{len(semgrep_issues)}")
    return payload

# ---------------------------------------------------------------------------
# 3. GigaChat: объяснение и ранжирование проблем
# ---------------------------------------------------------------------------

def load_sonar_data(path=SONAR_DATA_PATH):
    path = Path(path)
    if not path.is_file():
        raise PipelineError(
            f"Файл {path} не найден. Сначала соберите данные: python main.py sonar"
        )
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PipelineError(f"Не удалось прочитать {path}: {exc}") from exc


def _priority_by_key(prioritization):
    priority_by_key = {}
    for item in prioritization or []:
        if not isinstance(item, dict):
            continue
        key = (str(item.get("file") or ""), item.get("line"))
        priority_by_key.setdefault(key, item)
    return priority_by_key


def _issue_component(issue):
    return str(issue.get("component", "?")).split(":")[-1]


def _sorted_by_priority(issues, priority_by_key):
    if not priority_by_key:
        return issues

    def priority_order(issue):
        item = priority_by_key.get((_issue_component(issue), issue.get("line")))
        return item.get("rank") if item and item.get("rank") else 10**6

    return sorted(issues, key=priority_order)


def _prompt_issue_line(issue, priority):
    source = issue.get("source")
    source_note = f", источник: {source}" if source else ""
    priority_note = ""
    if priority:
        priority_note = (
            f", приоритет ML: {priority.get('level', '—')} "
            f"{priority.get('score', '—')}/100"
        )
    return (
        f"- [{issue.get('severity', 'UNKNOWN')}] {issue.get('type', 'ISSUE')} "
        f"в {_issue_component(issue)}:{issue.get('line', '?')}: {issue.get('message', 'Без описания')} "
        f"(правило: {issue.get('rule', '?')}, трудозатраты: {issue.get('effort') or UNKNOWN_TEXT}"
        f"{priority_note}{source_note})"
    )


def build_analysis_prompt(data, prioritization=None):
    """Формирует промпт, ответ на который разбирает дашборд."""
    metrics = {metric.get("key"): metric.get("value") for metric in data.get("metrics", [])}

    def metric(key, fallback="нет данных"):
        value = metrics.get(key)
        return fallback if value in (None, "") else value

    priority_by_key = _priority_by_key(prioritization)
    issues = _sorted_by_priority(sorted_issues(data), priority_by_key)
    lines = [
        _prompt_issue_line(
            issue, priority_by_key.get((_issue_component(issue), issue.get("line")))
        )
        for issue in issues[:MAX_ISSUES]
    ]
    if not lines:
        raise PipelineError("В данных SonarQube и Semgrep нет проблем — объяснять нечего.")

    truncated = ""
    if len(issues) > MAX_ISSUES:
        truncated = f"\n(показаны первые {MAX_ISSUES} из {len(issues)} проблем)"

    project_key = data.get("project_key", DEFAULT_PROJECT_KEY)
    semgrep_summary = data.get("semgrep") if isinstance(data.get("semgrep"), dict) else {}
    semgrep_count = semgrep_summary.get("total")
    semgrep_line = f"\n- находок Semgrep: {semgrep_count}" if semgrep_count is not None else ""

    return f"""Ты — опытный техлид и наставник. Ниже — проблемы, найденные SonarQube и Semgrep в проекте «{project_key}».

Статистика проекта:
- строк кода (ncloc): {metric("ncloc")}
- багов: {metric("bugs")}
- уязвимостей: {metric("vulnerabilities")}
- код-смеллов: {metric("code_smells")}
- покрытие тестами: {metric("coverage")} %
- технический долг: {metric("sqale_index")} минут
- дублирование: {metric("duplicated_lines_density")} %{semgrep_line}

Проблемы:
{chr(10).join(lines)}{truncated}

Задачи:
1. Объясни каждый пункт техдолга простым человеческим языком: что не так, чем это грозит и почему это важно.
2. Расположи проблемы по важности — от самых критичных к менее важным. Учитывай приоритет ML из списка, severity, тип и влияние на бизнес.
3. Для каждой проблемы предложи конкретный рефакторинг: что изменить в коде, на что заменить или как переписать, как проверить результат.

Ответ оформи строго по шаблону, без вступлений и выводов:

### 1. Подробное объяснение каждой проблемы:
- **<ТИП> в <файл>:<строка>**
  *Что не так:* ...
  *Почему это важно:* ...

### 2. Проблемы по степени важности (от наиболее важных):
1. **<ТИП> в <файл>:<строка>** *(критичная / средняя / низкая важность)*
   Причина: ...

### 3. Рекомендации по рефакторингу каждой проблемы:
- **Для <ТИП> в <файл>:<строка>:** ...

Значения ТИП, файл и строку бери ровно такими, как в списке проблем."""
_gigachat_lock = threading.Lock()


def ask_gigachat(prompt, credentials, model, attempts=3, timeout=None, cancel_event=None):
    """Запрос к GigaChat с длинным таймаутом и повторами.

    GigaChat не разрешает несколько одновременных запросов с одним ключом
    (отвечает 429), поэтому запросы идут строго по очереди.
    """
    with _gigachat_lock:
        return _ask_gigachat(prompt, credentials, model, attempts, timeout, cancel_event)


def _ask_gigachat(prompt, credentials, model, attempts=3, timeout=None, cancel_event=None):
    """Один запрос к GigaChat с повторами (вызывается под _gigachat_lock).

    SDK по умолчанию ждёт ответ 30 секунд, а разбор большого отчёта GigaChat
    генерирует дольше — httpx падал с "The read operation timed out".
    Таймаут настраивается через GIGACHAT_TIMEOUT (в секундах).
    """
    from gigachat import GigaChat
    from gigachat.models import Chat, Messages, MessagesRole

    if timeout is None:
        timeout = float(read_setting("GIGACHAT_TIMEOUT", "300") or 300)
    timeout = float(timeout)
    last_error = None

    for attempt in range(1, attempts + 1):
        _check_cancel(cancel_event)

        def request():
            with GigaChat(
                credentials=credentials,
                model=model,
                verify_ssl_certs=False,
                timeout=timeout,
                max_retries=1,
            ) as client:
                chat = Chat(
                    model=model,
                    messages=[Messages(role=MessagesRole.USER, content=prompt)],
                )
                return client.chat(chat).choices[0].message.content

        try:
            return _call_with_cancel(request, cancel_event)
        except JobCancelled:
            raise
        except Exception as exc:  # сеть, таймауты, авторизация, лимиты GigaChat
            last_error = exc
            if attempt < attempts:
                pause = 5 * attempt
                log(
                    f"⚠️  GigaChat не ответил (попытка {attempt} из {attempts}): {exc}. "
                    f"Повтор через {pause} с"
                )
                _wait_cancel(cancel_event, pause)

    raise PipelineError(
        f"GigaChat не ответил за {int(timeout)} с (попыток: {attempts}): {last_error}"
    )


CWE_TITLES_RU = {
    "CWE-16": "Ошибки конфигурации",
    "CWE-22": "Обход пути",
    "CWE-78": "Внедрение команд операционной системы",
    "CWE-79": "Межсайтовый скриптинг (XSS)",
    "CWE-89": "Внедрение SQL-кода",
    "CWE-90": "Внедрение LDAP",
    "CWE-94": "Внедрение кода",
    "CWE-95": "Внедрение через eval",
    "CWE-113": "Разделение HTTP-ответа",
    "CWE-120": "Копирование в буфер без проверки размера",
    "CWE-200": "Раскрытие конфиденциальной информации",
    "CWE-203": "Наблюдаемая разница в ответах",
    "CWE-208": "Атака по времени",
    "CWE-209": "Раскрытие информации в сообщениях об ошибках",
    "CWE-285": "Некорректная авторизация",
    "CWE-287": "Некорректная аутентификация",
    "CWE-295": "Некорректная проверка сертификата",
    "CWE-306": "Отсутствие аутентификации",
    "CWE-307": "Отсутствие защиты от перебора",
    "CWE-311": "Отсутствие шифрования конфиденциальных данных",
    "CWE-312": "Хранение конфиденциальных данных в открытом виде",
    "CWE-319": "Передача данных в открытом виде",
    "CWE-327": "Использование сломанного или рискованного криптоалгоритма",
    "CWE-328": "Использование слабого хеша",
    "CWE-330": "Недостаточная случайность значений",
    "CWE-338": "Слабый генератор псевдослучайных чисел",
    "CWE-346": "Ошибка проверки источника (origin)",
    "CWE-352": "Подделка межсайтовых запросов (CSRF)",
    "CWE-362": "Состояние гонки",
    "CWE-384": "Фиксация сессии",
    "CWE-400": "Неограниченное потребление ресурсов",
    "CWE-434": "Неограниченная загрузка файлов",
    "CWE-444": "Контрабанда HTTP-запросов",
    "CWE-477": "Использование устаревшей функции",
    "CWE-489": "Активный отладочный код",
    "CWE-502": "Десериализация недоверенных данных",
    "CWE-521": "Слабые требования к паролям",
    "CWE-522": "Недостаточная защита учётных данных",
    "CWE-532": "Попадание конфиденциальных данных в журналы",
    "CWE-601": "Открытый редирект",
    "CWE-611": "Обработка внешних сущностей XML (XXE)",
    "CWE-614": "Cookie без флага Secure",
    "CWE-643": "Внедрение XPath",
    "CWE-676": "Использование потенциально опасной функции",
    "CWE-732": "Неверное назначение прав доступа",
    "CWE-749": "Опасный доступный метод или функция",
    "CWE-759": "Хеширование пароля без соли",
    "CWE-760": "Предсказуемая соль при хешировании пароля",
    "CWE-770": "Выделение ресурсов без ограничений",
    "CWE-798": "Жёстко заданные учётные данные",
    "CWE-863": "Неверная авторизация",
    "CWE-915": "Неконтролируемое изменение свойств объекта (mass assignment)",
    "CWE-918": "Подделка запросов на стороне сервера (SSRF)",
    "CWE-926": "Некорректный экспорт компонентов Android-приложения",
    "CWE-942": "Разрешающая политика CORS",
    "CWE-1004": "Cookie без флага HttpOnly",
    "CWE-1236": "Внедрение формул в CSV",
    "CWE-1275": "Cookie с небезопасным SameSite",
    "CWE-1333": "Неэффективная сложность регулярного выражения (ReDoS)",
}

OWASP_TITLES_RU = {
    "A01:2021": "Нарушение контроля доступа",
    "A02:2021": "Ошибки криптографии",
    "A03:2021": "Внедрение (инъекции)",
    "A04:2021": "Небезопасный дизайн",
    "A05:2021": "Ошибки конфигурации безопасности",
    "A06:2021": "Уязвимые и устаревшие компоненты",
    "A07:2021": "Ошибки идентификации и аутентификации",
    "A08:2021": "Нарушения целостности программного обеспечения и данных",
    "A09:2021": "Ошибки журналирования и мониторинга",
    "A10:2021": "Подделка запросов на стороне сервера (SSRF)",
}

SEMGREP_RULE_MESSAGE_FALLBACKS = {
    "exported_activity": (
        "Приложение экспортирует activity. Любое приложение на устройстве может "
        "запустить её и получить доступ к данным или действиям приложения. "
        "Убедитесь, что у экспортированных компонентов нет лишних прав доступа."
    ),
    "mass-assignment": (
        "В коде возможна массовая подмена свойств (mass assignment). "
        "Злоумышленник может добавить лишние поля в запрос и изменить объект "
        "приложения. Разрешайте только ожидаемые поля явно."
    ),
    "detect-non-literal-regexp": (
        "RegExp() создаётся из аргумента функции. Злоумышленник может вызвать "
        "отказ в обслуживании (ReDoS): регулярное выражение заблокирует основной "
        "поток. Используйте проверенный шаблон или экранируйте ввод."
    ),
}

CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")
CWE_LINE_RE = re.compile(r"^(CWE-\d+)\s*:?\s*(.*)$", re.I)
OWASP_LINE_RE = re.compile(r"^(A\d{2}:\d{4})\s*[-—:]?\s*(.*)$", re.I)


def has_russian(text):
    return bool(CYRILLIC_RE.search(str(text or "")))


def localize_known_text(text):
    """Локальный перевод известных CWE, OWASP и строк без обращения к сети."""
    value = str(text or "").strip()
    if not value or has_russian(value):
        return value
    cwe = CWE_LINE_RE.match(value)
    if cwe:
        title = CWE_TITLES_RU.get(cwe.group(1).upper())
        if title:
            return f"{cwe.group(1).upper()}: {title}"
    owasp = OWASP_LINE_RE.match(value)
    if owasp:
        title = OWASP_TITLES_RU.get(owasp.group(1).upper())
        if title:
            return f"{owasp.group(1).upper()} — {title}"
    return None


def fallback_semgrep_rule_message(rule, message):
    """Русская формулировка для известных правил, если GigaChat недоступен."""
    if has_russian(message):
        return message
    rule_text = str(rule or "").lower()
    for needle, text in SEMGREP_RULE_MESSAGE_FALLBACKS.items():
        if needle in rule_text:
            return text
    return None


def _load_translation_cache(path=TRANSLATION_CACHE_PATH):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_translation_cache(cache, path=TRANSLATION_CACHE_PATH):
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    except OSError:
        pass


def extract_json_array(text):
    """Достаёт JSON-массив из ответа GigaChat."""
    if not text:
        return None
    cleaned = str(text).strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("[")
    end = cleaned.rfind("]")
    if start == -1 or end <= start:
        return None
    try:
        value = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, list) else None


def _translate_chunk_via_gigachat(texts, credentials, model, timeout=45):
    numbered = "\n".join(f"{index + 1}. {text}" for index, text in enumerate(texts))
    prompt = f"""Переведи на русский язык текст анализа кода.

Требования:
- пиши по-русски, кратко и понятно;
- сохраняй технические имена, названия файлов, правил, CWE, OWASP и числа без изменений;
- не добавляй пояснений и markdown.

Строки для перевода:
{numbered}

Верни строго JSON-массив строк в том же порядке, например: ["перевод 1", "перевод 2"]."""
    answer = ask_gigachat(prompt, credentials, model, attempts=1, timeout=timeout)
    values = extract_json_array(answer)
    if not isinstance(values, list) or len(values) != len(texts):
        return None
    translated = []
    for value in values:
        text = str(value or "").strip()
        translated.append(text)
    return translated if all(translated) else None


_translate_lock = threading.Lock()


def _unique_texts(texts):
    unique = []
    for raw in texts or []:
        text = str(raw or "").strip()
        if text and text not in unique:
            unique.append(text)
    return unique


def _lookup_translation(text, cache):
    """Возвращает (перевод или None, нужно ли записать его в кэш)."""
    if has_russian(text):
        return text, False
    if text in cache and has_russian(cache[text]):
        return cache[text], False
    known = localize_known_text(text)
    if known:
        return known, True
    return None, False


def _translate_pending(pending, credentials, model):
    translated_map = {}
    if not (pending and credentials):
        return translated_map
    chunk_size = 20
    for start in range(0, len(pending), chunk_size):
        chunk = pending[start : start + chunk_size]
        try:
            translated = _translate_chunk_via_gigachat(chunk, credentials, model)
        except Exception as exc:  # перевод не должен останавливать анализ
            log(f"⚠️  Не удалось перевести тексты через GigaChat: {exc}")
            translated = None
        if not translated:
            continue
        for source, value in zip(chunk, translated):
            if has_russian(value):
                translated_map[source] = value
    return translated_map


def translate_texts_to_russian(texts, credentials=None, model=None):
    """Переводит тексты анализа на русский. Ошибки перевода не валят пайплайн.

    Запросы к GigaChat идут по очереди (см. ask_gigachat). Кэш на диске
    несколько потоков пишут под блокировкой и с повторным чтением.
    """
    credentials = (
        credentials
        if credentials is not None
        else read_setting("GIGACHAT_CREDENTIALS")
    )
    model = model or read_setting("GIGACHAT_MODEL", DEFAULT_GIGACHAT_MODEL)
    unique = _unique_texts(texts)

    cache = _load_translation_cache()
    result = {}
    pending = []
    cache_changed = False
    for text in unique:
        translated, should_cache = _lookup_translation(text, cache)
        if translated is None:
            pending.append(text)
            continue
        result[text] = translated
        if should_cache:
            cache[text] = translated
            cache_changed = True

    for source, value in _translate_pending(pending, credentials, model).items():
        result[source] = value
        cache[source] = value
        cache_changed = True

    if cache_changed:
        with _translate_lock:
            merged_cache = _load_translation_cache()
            merged_cache.update(cache)
            _save_translation_cache(merged_cache)

    for text in unique:
        result.setdefault(text, text)
    return result

def _finding_texts(findings):
    texts = []
    for finding in findings:
        texts.append(finding.get("message"))
        texts.extend(finding.get("cwe") or [])
        texts.extend(finding.get("owasp") or [])
    return texts


def _localize_finding_message(finding, mapping):
    original = str(finding.get("message") or "").strip()
    translated = mapping.get(original) or localize_known_text(original)
    if not translated or not has_russian(translated):
        translated = fallback_semgrep_rule_message(finding.get("rule"), original)
    if translated and has_russian(translated) and translated != original:
        finding.setdefault("message_original", original)
        finding["message"] = translated


def _localize_finding_list(finding, field, mapping):
    values = finding.get(field)
    if not isinstance(values, list):
        return
    localized = []
    changed = False
    for item in values:
        source = str(item)
        translated = mapping.get(source) or localize_known_text(source)
        if translated and has_russian(translated) and translated != source:
            changed = True
            localized.append(translated)
        else:
            localized.append(source)
    if changed:
        finding.setdefault(f"{field}_original", list(values))
        finding[field] = localized


def localize_semgrep_findings(findings, credentials=None, model=None):
    """Переводит сообщения, CWE и OWASP в находках Semgrep."""
    findings = [item for item in (findings or []) if isinstance(item, dict)]
    mapping = translate_texts_to_russian(_finding_texts(findings), credentials, model)
    for finding in findings:
        _localize_finding_message(finding, mapping)
        _localize_finding_list(finding, "cwe", mapping)
        _localize_finding_list(finding, "owasp", mapping)
    return findings

def localize_semgrep_payload(payload, credentials=None, model=None):
    if isinstance(payload, dict):
        localize_semgrep_findings(payload.get("findings") or [], credentials, model)
    return payload


def localize_sonar_issues(issues, credentials=None, model=None):
    """Переводит сообщения проблем SonarQube на русский."""
    issues = [item for item in (issues or []) if isinstance(item, dict)]
    targets = [item for item in issues if item.get("source") != "semgrep"]
    mapping = translate_texts_to_russian(
        [item.get("message") for item in targets], credentials, model
    )
    for issue in targets:
        original = str(issue.get("message") or "").strip()
        translated = mapping.get(original)
        if translated and has_russian(translated) and translated != original:
            issue.setdefault("message_original", original)
            issue["message"] = translated
    return issues


def localize_sonar_payload(payload, credentials=None, model=None):
    if isinstance(payload, dict):
        issues = payload.get("issues") or []
        localize_sonar_issues(issues, credentials, model)
        semgrep_issues = [
            item
            for item in issues
            if isinstance(item, dict) and item.get("source") == "semgrep"
        ]
        localize_semgrep_findings(semgrep_issues, credentials, model)
    return payload


def explain_and_rank_with_gigachat(
    sonar_data_path=SONAR_DATA_PATH,
    output_path=GIGACHAT_REPORT_PATH,
    credentials="",
    model=DEFAULT_GIGACHAT_MODEL,
    cancel_event=None,
):
    """Отправляет проблемы в GigaChat и сохраняет объяснения, ранжирование и рекомендации."""
    _check_cancel(cancel_event)
    data = load_sonar_data(sonar_data_path)
    prioritization = None
    roadmap_path = Path(ROADMAP_PATH)
    if roadmap_path.is_file():
        try:
            saved_roadmap = json.loads(roadmap_path.read_text(encoding="utf-8"))
            if isinstance(saved_roadmap, dict):
                prioritization = saved_roadmap.get("prioritization")
        except (OSError, json.JSONDecodeError):
            prioritization = None
    prompt = build_analysis_prompt(data, prioritization)

    if not credentials:
        raise PipelineError(
            "Не задан ключ GigaChat. Добавьте GIGACHAT_CREDENTIALS в .env (см. .env.example)."
        )

    try:
        import gigachat  # noqa: F401  — проверяем установку до запроса
    except ImportError as exc:
        raise PipelineError(
            "Не установлена библиотека gigachat. Выполните: pip install -r requirements.txt"
        ) from exc

    log(f"🤖 Отправка {min(len(data.get('issues') or []), MAX_ISSUES)} проблем в GigaChat ({model})...")
    result = ask_gigachat(prompt, credentials, model, cancel_event=cancel_event)
    _check_cancel(cancel_event)

    if not result:
        raise PipelineError("GigaChat вернул пустой ответ.")

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(result, encoding="utf-8")
    log(f"✅ Объяснения и ранжирование сохранены: {output_path}")
    return result


# ---------------------------------------------------------------------------
# 3.1 Приоритизация (риск × бизнес-критичность) и roadmap через GigaChat API
# ---------------------------------------------------------------------------

SEVERITY_RISK = {
    "BLOCKER": 10,
    "CRITICAL": 9,
    "MAJOR": 7,
    "MINOR": 4,
    "INFO": 2,
}
TYPE_RISK_BONUS = {"VULNERABILITY": 1, "BUG": 1}


def issue_rows(data):
    """Проблемы из данных SonarQube в едином виде для промптов и разбора."""
    rows = []
    for index, issue in enumerate(sorted_issues(data)[:MAX_ISSUES], start=1):
        component = str(issue.get("component", "?")).split(":")[-1]
        rows.append(
            {
                "n": index,
                "type": str(issue.get("type", "ISSUE")),
                "file": component,
                "line": issue.get("line"),
                "severity": str(issue.get("severity", "UNKNOWN")),
                "message": issue.get("message", "Без описания"),
                "rule": issue.get("rule", "?"),
                "effort": issue.get("effort") or UNKNOWN_TEXT,
                "source": issue.get("source") or "sonarqube",
            }
        )
    return rows


def repo_metrics_lines(repo_metrics):
    """Строки с метриками GitHub/GitLab API для промпта."""
    metrics = repo_metrics or {}
    if not metrics:
        return "- метрики репозитория недоступны"
    pairs = [
        ("провайдер", metrics.get("provider")),
        ("звёзд", metrics.get("stars")),
        ("форков", metrics.get("forks")),
        ("открытых issues", metrics.get("open_issues")),
        ("коммитов за 90 дней", metrics.get("commits_last_90_days")),
        ("активных авторов за 90 дней", metrics.get("active_authors_last_90_days")),
        ("участников", metrics.get("contributors")),
        ("недавних pull/merge requests", metrics.get("pull_requests_recent") or metrics.get("merge_requests_recent")),
        ("открытых pull/merge requests", metrics.get("open_pull_requests_recent") or metrics.get("open_merge_requests_recent")),
        ("среднее время до merge, ч", metrics.get("avg_merge_hours")),
        ("последняя активность", metrics.get("pushed_at")),
    ]
    lines = [f"- {name}: {value}" for name, value in pairs if value is not None]
    return "\n".join(lines) if lines else "- метрики репозитория недоступны"


def build_prioritization_prompt(data):
    """Промпт для GigaChat: приоритет проблем и roadmap модернизации в JSON."""
    metrics = {metric.get("key"): metric.get("value") for metric in data.get("metrics", [])}

    def metric(key, fallback="нет данных"):
        value = metrics.get(key)
        return fallback if value in (None, "") else value

    rows = issue_rows(data)
    if not rows:
        raise PipelineError("В данных SonarQube и Semgrep нет проблем — приоритизировать нечего.")

    issue_lines = []
    for row in rows:
        line = f"{row['line']}" if row["line"] is not None else "?"
        issue_lines.append(
            f"#{row['n']} [{row['severity']}] {row['type']} в {row['file']}:{line} — "
            f"{row['message']} (правило: {row['rule']}, трудозатраты: {row['effort']}, "
            f"источник: {row['source']})"
        )
    truncated = ""
    issues = sorted_issues(data)
    if len(issues) > MAX_ISSUES:
        truncated = f"\n(показаны первые {MAX_ISSUES} из {len(issues)} проблем)"

    project_key = data.get("project_key", DEFAULT_PROJECT_KEY)
    repo_lines = repo_metrics_lines(data.get("repo_metrics"))
    semgrep_summary = data.get("semgrep") if isinstance(data.get("semgrep"), dict) else {}
    semgrep_count = semgrep_summary.get("total")
    semgrep_line = f"\n- находок Semgrep: {semgrep_count}" if semgrep_count is not None else ""

    return f"""Ты — техлид, который строит план модернизации по техническому долгу.
Проект «{project_key}».

Метрики SonarQube:
- строк кода (ncloc): {metric("ncloc")}
- багов: {metric("bugs")}
- уязвимостей: {metric("vulnerabilities")}
- код-смеллов: {metric("code_smells")}
- покрытие тестами: {metric("coverage")} %
- технический долг: {metric("sqale_index")} минут
- дублирование: {metric("duplicated_lines_density")} %{semgrep_line}

Метрики репозитория из GitHub/GitLab API:
{repo_lines}

Проблемы:
{chr(10).join(issue_lines)}{truncated}

Задачи:
1. Оцени каждую проблему по двум шкалам от 1 до 10:
   - technical_risk — технический риск: severity, тип, влияние на надёжность и безопасность, трудозатраты;
   - business_criticality — бизнес-критичность: важность файла, активность проекта (частота
     коммитов, число участников, число открытых issues и запросов на слияние), риск для пользователей.
2. Посчитай приоритет по формуле: score = technical_risk * business_criticality (от 1 до 100).
   Уровень: score >= 70 — critical, 45–69 — high, 25–44 — medium, меньше 25 — low.
3. Отсортируй проблемы по score от большего к меньшему.
4. Составь roadmap модернизации из 3–5 фаз: сначала критичные и быстрые победы, потом крупный рефакторинг.
   Для каждого пункта фазы укажи конкретное действие, файл, строку, трудозатраты и ожидаемый эффект.

Ответ строго в виде JSON без пояснений и без markdown:
{{
  "prioritization": [
    {{"n": <номер проблемы>, "type": "<ТИП>", "file": "<файл>", "line": <строка>,
      "title": "<краткое название>", "technical_risk": <1-10>, "business_criticality": <1-10>,
      "score": <number>, "level": "critical|high|medium|low", "reason": "<почему такой приоритет>"}}
  ],
  "roadmap": {{
    "summary": "<короткий итог плана>",
    "phases": [
      {{"name": "<название фазы>", "period": "<срок>", "goal": "<цель фазы>",
        "items": [{{"action": "<что сделать>", "file": "<файл>", "line": <строка>,
                   "priority": "critical|high|medium|low", "effort": "<часы или дни>", "effect": "<эффект>"}}]}}
    ]
  }}
}}
Значения ТИП, файл и строку бери ровно такими, как в списке проблем."""


def extract_json_object(text):
    """Достаёт JSON-объект из ответа GigaChat (может быть в ```json)."""
    if not text:
        return None
    cleaned = str(text).strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        value = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def clamp_int(value, low=1, high=10, default=5):
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def level_from_score(score):
    if score >= 70:
        return "critical"
    if score >= 45:
        return "high"
    if score >= 25:
        return "medium"
    return "low"


def normalize_level(value, score):
    text = str(value or "").strip().lower()
    mapping = {
        "critical": "critical", "критично": "critical", "критическая": "critical", "критичный": "critical",
        "high": "high", "высоко": "high", "высокая": "high", "высокий": "high",
        "medium": "medium", "средне": "medium", "средняя": "medium", "средний": "medium",
        "low": "low", "низко": "low", "низкая": "low", "низкий": "low",
    }
    return mapping.get(text) or level_from_score(score)


def fallback_prioritization(data):
    """Правила на случай, если GigaChat не вернул корректный JSON."""
    repo = data.get("repo_metrics") or {}
    commits = repo.get("commits_last_90_days") or 0
    authors = repo.get("active_authors_last_90_days") or 0
    open_issues = repo.get("open_issues") or 0

    business = 5
    if commits >= 50:
        business += 2
    elif commits >= 10:
        business += 1
    if authors >= 10:
        business += 1
    if open_issues >= 100:
        business += 2
    elif open_issues >= 20:
        business += 1
    business = clamp_int(business)

    rows = []
    for row in issue_rows(data):
        risk = SEVERITY_RISK.get(row["severity"].upper(), 5) + TYPE_RISK_BONUS.get(row["type"].upper(), 0)
        risk = clamp_int(risk)
        score = risk * business
        rows.append(
            {
                "type": row["type"],
                "file": row["file"],
                "line": row["line"],
                "title": f"{row['type']} в {row['file']}:{row['line'] or '?'}",
                "severity": row["severity"],
                "message": row["message"],
                "effort": row["effort"],
                "source": row.get("source") or "sonarqube",
                "technical_risk": risk,
                "business_criticality": business,
                "score": score,
                "level": level_from_score(score),
                "reason": f"Severity {row['severity']}, тип {row['type']}; активность проекта за 90 дней: "
                          f"{commits} коммитов, {authors} авторов, {open_issues} открытых issues.",
            }
        )
    rows.sort(key=lambda item: item["score"], reverse=True)
    for index, item in enumerate(rows, start=1):
        item["rank"] = index
    return rows


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _priority_item(raw, source_rows):
    origin = source_rows.get(_int_or_none(raw.get("n"))) or {}
    risk = clamp_int(raw.get("technical_risk"))
    business = clamp_int(raw.get("business_criticality"))
    score = risk * business
    item_type = origin.get("type") or raw.get("type") or "ISSUE"
    file_name = origin.get("file") or raw.get("file") or ""
    line = raw.get("line") if raw.get("line") is not None else origin.get("line")
    title = raw.get("title") or (
        f"{origin.get('type', 'Проблема')} в {origin.get('file', '')}:{origin.get('line') or '?'}"
    )
    return {
        "type": item_type,
        "file": file_name,
        "line": line,
        "title": str(title),
        "severity": origin.get("severity", "UNKNOWN"),
        "message": origin.get("message", ""),
        "effort": origin.get("effort", UNKNOWN_TEXT),
        "technical_risk": risk,
        "business_criticality": business,
        "score": score,
        "level": normalize_level(raw.get("level"), score),
        "reason": str(raw.get("reason") or ""),
        "source": origin.get("source") or "sonarqube",
    }


def _rank_items(items):
    items.sort(key=lambda item: item["score"], reverse=True)
    for index, item in enumerate(items, start=1):
        item["rank"] = index
    return items


def normalize_prioritization(payload, data):
    """Приводит ответ GigaChat к единому списку проблем с оценками."""
    source_rows = {row["n"]: row for row in issue_rows(data)}
    raw_items = (payload or {}).get("prioritization")
    items = [
        _priority_item(raw, source_rows)
        for raw in (raw_items if isinstance(raw_items, list) else [])
        if isinstance(raw, dict)
    ]
    if not items:
        return fallback_prioritization(data)
    return _rank_items(items)

def fallback_roadmap(prioritization):
    """План по умолчанию: разбивает приоритетные проблемы на три фазы."""
    if not prioritization:
        return {"summary": "Проблем не найдено — roadmap не нужен.", "phases": []}

    total = len(prioritization)
    first = max(1, round(total * 0.3))
    second = max(first + 1, round(total * 0.7))
    cuts = [
        ("Ближайшие 2 недели", "0–2 недели", "Снять самые критичные риски и быстрые победы", prioritization[:first]),
        ("Следующий месяц", "2–6 недель", "Исправить оставшиеся высокие и средние риски", prioritization[first:second]),
        ("Следующий квартал", "1–3 месяца", "Плановый рефакторинг и профилактика долга", prioritization[second:]),
    ]
    phases = []
    for name, period, goal, items in cuts:
        if not items:
            continue
        phases.append(
            {
                "name": name,
                "period": period,
                "goal": goal,
                "items": [
                    {
                        "action": f"Исправить: {item.get('title')}",
                        "file": item.get("file", ""),
                        "line": item.get("line"),
                        "priority": item.get("level", "medium"),
                        "effort": item.get("effort") or UNKNOWN_TEXT,
                        "effect": item.get("reason") or "Снижение технического риска",
                    }
                    for item in items
                ],
            }
        )
    return {
        "summary": "План составлен по оценке риск × бизнес-критичность.",
        "phases": phases,
    }


def _roadmap_item(item):
    if not isinstance(item, dict):
        return None
    action = str(item.get("action") or item.get("title") or "").strip()
    if not action:
        return None
    return {
        "action": action,
        "file": str(item.get("file") or ""),
        "line": item.get("line"),
        "priority": normalize_level(item.get("priority"), 50),
        "effort": str(item.get("effort") or UNKNOWN_TEXT),
        "effect": str(item.get("effect") or ""),
    }


def _roadmap_phase(phase, index):
    items = []
    for item in phase.get("items") or []:
        built = _roadmap_item(item)
        if built is not None:
            items.append(built)
    name = str(phase.get("name") or "").strip()
    if not name and not items:
        return None
    return {
        "name": name or f"Фаза {index}",
        "period": str(phase.get("period") or ""),
        "goal": str(phase.get("goal") or ""),
        "items": items,
    }


def normalize_roadmap(payload, prioritization):
    """Приводит roadmap из ответа GigaChat к единому виду."""
    raw = (payload or {}).get("roadmap")
    if not isinstance(raw, dict):
        return fallback_roadmap(prioritization)

    phases = []
    for phase in raw.get("phases") or []:
        if not isinstance(phase, dict):
            continue
        built = _roadmap_phase(phase, len(phases) + 1)
        if built is not None:
            phases.append(built)
    if not phases:
        return fallback_roadmap(prioritization)
    return {"summary": str(raw.get("summary") or ""), "phases": phases}

def persist_roadmap(prioritization, roadmap, model="", source="gigachat", output_path=ROADMAP_PATH, ml_info=None):
    payload = {
        "generated_at": time.strftime(TIMESTAMP_FORMAT),
        "model": model,
        "source": source,
        "prioritization": prioritization,
        "roadmap": roadmap,
    }
    if ml_info:
        payload["ml"] = ml_info
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return payload


def merge_ml_prioritization(ml_items, gigachat_items, issue_list):
    """Берёт оценки ML-модели, а название и пояснение — из ответа GigaChat."""
    gigachat_by_key = {}
    for item in gigachat_items or []:
        key = (str(item.get("file") or ""), item.get("line"), str(item.get("type") or ""))
        gigachat_by_key.setdefault(key, item)

    merged = []
    for index, ml_item in enumerate(ml_items):
        origin = issue_list[index] if index < len(issue_list) else {}
        key = (ml_item["file"], ml_item["line"], ml_item["type"])
        giga = gigachat_by_key.get(key) or {}
        reason = ml_item["reason"]
        if giga.get("reason"):
            reason = f"{reason} GigaChat: {giga['reason']}"
        merged.append(
            {
                "type": ml_item["type"],
                "file": ml_item["file"],
                "line": ml_item["line"],
                "title": giga.get("title") or ml_item["title"],
                "severity": origin.get("severity", ml_item["severity"]),
                "message": origin.get("message", ml_item["message"]),
                "effort": origin.get("effort", ml_item["effort"]),
                "technical_risk": ml_item["technical_risk"],
                "business_criticality": ml_item["business_criticality"],
                "score": ml_item["score"],
                "level": ml_item["level"],
                "reason": reason,
                "source": origin.get("source") or ml_item.get("source") or "sonarqube",
                "model": ml_item.get("model"),
                "confidence": ml_item.get("confidence"),
            }
        )
    merged.sort(key=lambda item: item["score"], reverse=True)
    for rank, item in enumerate(merged, start=1):
        item["rank"] = rank
    return merged


def _gigachat_prioritization(data, credentials, model, cancel_event, ml_items):
    """Возвращает (разобранный JSON или None, источник приоритетов)."""
    prompt = build_prioritization_prompt(data)
    fallback_source = "ml" if ml_items else "rules"
    fallback_note = (
        "приоритеты считает ML-модель, roadmap по правилам"
        if ml_items
        else "приоритеты и roadmap считаются по правилам"
    )
    try:
        log(f"🧭 GigaChat объясняет приоритеты и строит roadmap ({model})...")
        answer = ask_gigachat(prompt, credentials, model, cancel_event=cancel_event)
        parsed = extract_json_object(answer)
        if parsed is None:
            log(f"⚠️  GigaChat вернул не JSON — {fallback_note}")
            return None, fallback_source
        return parsed, "gigachat"
    except JobCancelled:
        raise
    except PipelineError as exc:
        log(f"⚠️  {exc} — {fallback_note}")
        return None, fallback_source


def _combined_prioritization(parsed, data, ml_items, issue_list):
    if not ml_items:
        prioritization = normalize_prioritization(parsed, data)
        return prioritization, normalize_roadmap(parsed, prioritization)
    gigachat_items = None
    raw_items = (parsed or {}).get("prioritization")
    if isinstance(raw_items, list) and raw_items:
        gigachat_items = normalize_prioritization(parsed, data)
    prioritization = merge_ml_prioritization(ml_items, gigachat_items, issue_list)
    if parsed is not None:
        roadmap = normalize_roadmap(parsed, prioritization)
    else:
        roadmap = fallback_roadmap(prioritization)
    return prioritization, roadmap


def prioritize_and_build_roadmap(
    sonar_data_path=SONAR_DATA_PATH,
    output_path=ROADMAP_PATH,
    credentials="",
    model=DEFAULT_GIGACHAT_MODEL,
    cancel_event=None,
    model_path=None,
):
    """ML-модель оценивает риск × бизнес-критичность, GigaChat объясняет и строит roadmap."""
    _check_cancel(cancel_event)
    data = load_sonar_data(sonar_data_path)
    if not (data.get("issues") or []):
        return persist_roadmap(
            [],
            {"summary": "Проблем не найдено.", "phases": []},
            model,
            "empty",
            output_path,
        )

    issue_list = issue_rows(data)
    ml_model = priority_ml.load_model(model_path or PRIORITY_MODEL_PATH)
    ml_items = priority_ml.predict_rows(ml_model, data, issue_list) if ml_model else []
    ml_info = priority_ml.model_summary(ml_model) if ml_items else None
    if ml_items:
        log(
            f"🤖 ML-модель оценила {len(ml_items)} проблем "
            f"(расхождение с экспертом на проверке: {ml_info.get('disagreement_percent')}%)"
        )

    parsed = None
    if credentials:
        parsed, source = _gigachat_prioritization(
            data, credentials, model, cancel_event, ml_items
        )
    elif ml_items:
        log("⚠️  Нет GIGACHAT_CREDENTIALS — приоритеты считает ML-модель, roadmap по правилам")
        source = "ml"
    else:
        log("⚠️  Нет GIGACHAT_CREDENTIALS — приоритеты и roadmap считаются по правилам")
        source = "rules"

    _check_cancel(cancel_event)
    prioritization, roadmap = _combined_prioritization(parsed, data, ml_items, issue_list)
    if ml_items and parsed is not None:
        source = "ml+gigachat"
    payload = persist_roadmap(
        prioritization, roadmap, model, source, output_path, ml_info=ml_info
    )
    log(
        f"✅ Приоритизация и roadmap сохранены: {output_path} "
        f"(проблем: {len(prioritization)}, фаз: {len(roadmap.get('phases') or [])}, источник: {source})"
    )
    return payload

# ---------------------------------------------------------------------------
# 4. CLI
# ---------------------------------------------------------------------------

def add_repo_arguments(parser):
    parser.add_argument("--repo", default=read_setting("REPO_URL"), help="Ссылка на репозиторий GitHub или GitLab")
    parser.add_argument("--dest", help="Куда скачать код (по умолчанию workspace/<repo>)")
    parser.add_argument("--branch", help="Ветка репозитория (по умолчанию основная)")
    parser.add_argument(
        "--git-token",
        default=read_setting("GIT_TOKEN") or read_setting("GITHUB_TOKEN"),
        help="Токен GitHub/GitLab для приватных репозиториев",
    )
    parser.add_argument("--force", action="store_true", help="Перезаписать существующую папку с кодом")


def add_sonar_arguments(parser):
    parser.add_argument("--source", help="Папка с кодом для анализа (по умолчанию последний клон из workspace)")
    parser.add_argument("--project-key", default=read_setting("PROJECT_KEY", DEFAULT_PROJECT_KEY), help="Ключ проекта в SonarQube")
    parser.add_argument("--sonar-url", default=read_setting("SONAR_URL", DEFAULT_SONAR_URL), help="Адрес SonarQube")
    parser.add_argument("--sonar-token", default=read_setting("SONAR_TOKEN"), help="Токен SonarQube")
    parser.add_argument("--start-sonarqube", action="store_true", help="Поднять SonarQube через docker compose")
    parser.add_argument("--skip-scan", action="store_true", help="Не запускать sonar-scanner, только собрать данные")
    parser.add_argument("--scan-timeout", type=int, default=DEFAULT_TIMEOUT, help="Таймаут ожидания SonarQube, сек")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="TechDebtManager: GitHub/GitLab -> SonarQube + Semgrep -> GigaChat -> React-дашборд",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Примеры:\n"
            "  python main.py all --repo https://github.com/owner/repo --start-sonarqube\n"
            "  python main.py sonar --source workspace/repo\n"
            "  python main.py semgrep --source workspace/repo\n"
            "  python main.py explain"
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    clone = subparsers.add_parser("clone", help="Скачать код репозитория GitHub/GitLab")
    add_repo_arguments(clone)
    clone.set_defaults(handler=cmd_clone)

    sonar = subparsers.add_parser("sonar", help="Проанализировать код: SonarQube + Semgrep")
    add_sonar_arguments(sonar)
    sonar.set_defaults(handler=cmd_sonar)

    semgrep = subparsers.add_parser("semgrep", help="Проверить безопасность кода через Semgrep и сохранить JSON")
    semgrep.add_argument("--source", help="Папка с кодом для анализа (по умолчанию последний клон из workspace)")
    semgrep.add_argument("--project-key", default=read_setting("PROJECT_KEY", DEFAULT_PROJECT_KEY), help="Ключ проекта")
    semgrep.add_argument(
        "--semgrep-config",
        default=read_setting("SEMGREP_CONFIG") or read_setting("SEMGREP_RULES_DIR", DEFAULT_SEMGREP_RULES_DIR),
        help="Файл или папка локальных правил Semgrep",
    )
    semgrep.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="Таймаут Semgrep, сек")
    semgrep.set_defaults(handler=cmd_semgrep)

    explain = subparsers.add_parser("explain", help="Объяснить и ранжировать проблемы через GigaChat")
    explain.add_argument("--input", default=str(SONAR_DATA_PATH), help="JSON с данными SonarQube")
    explain.add_argument("--output", default=str(GIGACHAT_REPORT_PATH), help="Куда сохранить ответ GigaChat")
    explain.add_argument("--model", default=read_setting("GIGACHAT_MODEL", DEFAULT_GIGACHAT_MODEL), help="Модель GigaChat")
    explain.set_defaults(handler=cmd_explain)

    train = subparsers.add_parser(
        "train-priority",
        help="Обучить ML-модель приоритизации (логистическая регрессия) на размеченных проверках",
    )
    train.add_argument("--data-dir", default=str(DATA_DIR), help="Папка с проектами и проверками")
    train.add_argument("--model-out", default=str(PRIORITY_MODEL_PATH), help="Куда сохранить модель")
    train.add_argument("--test-size", type=float, default=0.25, help="Доля проверочной выборки")
    train.add_argument("--github-user", default=priority_ml.DEFAULT_GITHUB_USER, help="Пользователь GitHub для журнала открытых репозиториев")
    train.set_defaults(handler=cmd_train_priority)

    pipeline = subparsers.add_parser("all", help="Полный пайплайн: clone -> SonarQube + Semgrep -> GigaChat")
    add_repo_arguments(pipeline)
    add_sonar_arguments(pipeline)
    pipeline.add_argument("--model", default=read_setting("GIGACHAT_MODEL", DEFAULT_GIGACHAT_MODEL), help="Модель GigaChat")
    pipeline.add_argument("--skip-gigachat", action="store_true", help="Остановиться после сбора данных SonarQube и Semgrep")
    pipeline.set_defaults(handler=cmd_all)

    return parser


def default_source_dir():
    if not WORKSPACE_DIR.is_dir():
        raise PipelineError(
            "Нет скачанного кода. Сначала выполните: python main.py clone --repo <ссылка>"
        )
    candidates = [path for path in WORKSPACE_DIR.iterdir() if path.is_dir()]
    if not candidates:
        raise PipelineError(
            "Папка workspace пуста. Сначала выполните: python main.py clone --repo <ссылка>"
        )
    return max(candidates, key=lambda path: path.stat().st_mtime)


def cmd_clone(args):
    if not args.repo:
        raise PipelineError("Укажите ссылку на репозиторий: --repo https://github.com/owner/repo")
    destination = clone_repository(args.repo, args.dest, args.git_token, args.branch, args.force)
    log(f"✅ Код готов: {destination}")


def cmd_sonar(args):
    source = Path(args.source).expanduser() if args.source else default_source_dir()
    if not source.is_dir():
        raise PipelineError(f"Папка с кодом не найдена: {source}")
    process_with_sonar(args, source)
    log("✅ Этапы SonarQube и Semgrep завершены")


def cmd_semgrep(args):
    source = Path(args.source).expanduser() if args.source else default_source_dir()
    if not source.is_dir():
        raise PipelineError(f"Папка с кодом не найдена: {source}")
    run_semgrep(
        source,
        project_key=args.project_key,
        config=args.semgrep_config,
        timeout=args.timeout,
    )
    if SONAR_DATA_PATH.is_file():
        merge_semgrep_into_sonar_data(args.project_key)
    log("✅ Этап Semgrep завершён")


def cmd_explain(args):
    credentials = read_setting("GIGACHAT_CREDENTIALS")
    if not credentials:
        raise PipelineError(
            "Не задан GIGACHAT_CREDENTIALS. Добавьте ключ в .env (см. .env.example)."
        )
    try:
        prioritize_and_build_roadmap(args.input, ROADMAP_PATH, credentials, args.model)
    except PipelineError as exc:
        log(f"⚠️  Roadmap не построен: {exc}")
    explain_and_rank_with_gigachat(args.input, args.output, credentials, args.model)


def cmd_train_priority(args):
    projects_dir = Path(args.data_dir) / "projects"
    try:
        payload = priority_ml.train_from_projects(
            projects_dir=projects_dir,
            output_path=Path(args.model_out),
            test_size=args.test_size,
            github_user=args.github_user,
        )
    except RuntimeError as exc:
        raise PipelineError(str(exc)) from exc
    metrics = payload.get("metrics") or {}
    log(
        f"✅ ML-модель обучена: {args.model_out} "
        f"(примеров: {metrics.get('samples')}, "
        f"расхождение с экспертом на проверке: {metrics.get('disagreement_percent')}%, "
        f"источники: {', '.join(item.get('repo') for item in payload.get('sources') or [])})"
    )


def cmd_all(args):
    if not args.repo:
        raise PipelineError("Укажите ссылку на репозиторий: --repo https://github.com/owner/repo")

    destination = clone_repository(args.repo, args.dest, args.git_token, args.branch, args.force)
    process_with_sonar(args, destination)

    if args.skip_gigachat:
        log("⏭  GigaChat пропущен (--skip-gigachat)")
        return

    credentials = read_setting("GIGACHAT_CREDENTIALS")
    if not credentials:
        raise PipelineError(
            "Данные SonarQube и Semgrep собраны, но GIGACHAT_CREDENTIALS не задан — добавьте ключ в .env."
        )
    try:
        prioritize_and_build_roadmap(SONAR_DATA_PATH, ROADMAP_PATH, credentials, args.model)
    except PipelineError as exc:
        log(f"⚠️  Roadmap не построен: {exc}")
    explain_and_rank_with_gigachat(SONAR_DATA_PATH, GIGACHAT_REPORT_PATH, credentials, args.model)
    log("🎉 Пайплайн завершён. Обновите дашборд: cd dashboard && npm run dev")


def main(argv=None):
    load_env_file(BASE_DIR / ".env")
    cleanup_stale_dirs()
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        args.handler(args)
    except PipelineError as exc:
        log(f"❌ {exc}")
        return 1
    except KeyboardInterrupt:
        log("\n⏹  Остановлено пользователем")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
