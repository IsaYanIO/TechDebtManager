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
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

try:
    import requests
except ImportError:  # библиотека проверяется в _require_requests()
    requests = None

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
WORKSPACE_DIR = BASE_DIR / "workspace"
SONAR_COMPOSE_FILE = BASE_DIR / "docker-compose.yml"  # сервис sonarqube в общем compose

SONAR_DATA_PATH = DATA_DIR / "sonar_full_data.json"
SEMGREP_DATA_PATH = DATA_DIR / "semgrep_full_data.json"
GIGACHAT_REPORT_PATH = DATA_DIR / "gigachat_explanations.txt"
ROADMAP_PATH = DATA_DIR / "roadmap.json"

DEFAULT_SEMGREP_RULES_DIR = "/opt/semgrep-rules"
SEMGREP_EXCLUDES = (
    ".git",
    "node_modules",
    "dist",
    "build",
    "coverage",
    "vendor",
    "venv",
    ".venv",
    "__pycache__",
    ".scannerwork",
)
SEMGREP_SEVERITY_MAP = {"ERROR": "CRITICAL", "WARNING": "MAJOR", "INFO": "MINOR"}
SEVERITY_ORDER = {"BLOCKER": 0, "CRITICAL": 1, "MAJOR": 2, "MINOR": 3, "INFO": 4}

DEFAULT_PROJECT_KEY = "TechDebtManager"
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

    host = parsed.netloc.lower()
    parts = [part for part in parsed.path.split("/") if part]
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


def clone_repository(repo_url, destination=None, token="", branch=None, force=False):
    """Скачивает код репозитория GitHub/GitLab в workspace/<repo> (или в destination)."""
    host, owner, repo = parse_repo_url(repo_url)
    token = token or read_setting("GIT_TOKEN") or read_setting("GITHUB_TOKEN")

    dest = (
        Path(destination).expanduser().resolve()
        if destination
        else (WORKSPACE_DIR / repo).resolve()
    )

    if dest.exists() and any(dest.iterdir()):
        inside_workspace = WORKSPACE_DIR.resolve() in dest.parents
        if not (force or inside_workspace):
            raise PipelineError(
                f"Папка {dest} уже существует. Используйте --force, чтобы перезаписать её."
            )
        log(f"♻️  Очищаю {dest}")
        shutil.rmtree(dest)

    dest.mkdir(parents=True, exist_ok=True)
    log(f"📥 Копирование {owner}/{repo} ({host}) -> {dest}")

    # Ссылка вида .../tree/<ветка> задаёт ветку, если она не указана явно.
    candidates = [branch] if branch else branch_candidates_from_url(repo_url)
    for candidate in candidates:
        if git_clone(host, owner, repo, dest, token, candidate):
            log(f"✅ Репозиторий скачан: {dest} (ветка {candidate})")
            return dest
        if dest.exists():
            shutil.rmtree(dest)
            dest.mkdir(parents=True, exist_ok=True)

    branch = candidates[-1] if candidates else None
    log("⚠️  git clone не удался — скачиваю архив репозитория")
    download_archive(host, owner, repo, branch, token, dest)
    log(f"✅ Архив распакован: {dest}")
    return dest


def git_clone(host, owner, repo, dest, token, branch):
    git = shutil.which("git")
    if not git:
        return False

    if token:
        user = "oauth2" if "gitlab" in host else "x-access-token"
        clone_url = f"https://{user}:{quote(token, safe='')}@{host}/{owner}/{repo}.git"
    else:
        clone_url = f"https://{host}/{owner}/{repo}.git"

    command = [git, "clone", "--depth", "1", "--quiet"]
    if branch:
        command += ["--branch", branch]
    command += [clone_url, str(dest)]

    environment = os.environ.copy()
    environment["GIT_TERMINAL_PROMPT"] = "0"  # не зависать на запросе пароля

    try:
        subprocess.run(
            command,
            check=True,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        return True
    except subprocess.CalledProcessError as exc:
        message = (exc.stderr or "").strip().splitlines()
        if message:
            log(f"   git: {message[-1]}")
        return False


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


def api_last_commit_seconds(repo_url, branch=None, token=""):
    """Время последнего коммита из API GitHub/GitLab (если git недоступен)."""
    if requests is None:
        return None
    try:
        host, owner, repo = parse_repo_url(repo_url)
    except PipelineError:
        return None

    token = token or read_setting("GIT_TOKEN") or read_setting("GITHUB_TOKEN")
    headers = {"User-Agent": "TechDebtManager", "Accept": "application/json"}

    if "github" in host:
        url = f"https://api.github.com/repos/{owner}/{repo}/commits"
        params = {"per_page": 1}
        if branch:
            params["sha"] = branch
        if token:
            headers["Authorization"] = f"token {token}"
    else:
        project = quote(f"{owner}/{repo}", safe="")
        url = f"https://{host}/api/v4/projects/{project}/repository/commits"
        params = {"per_page": 1}
        if branch:
            params["ref_name"] = branch
        if token:
            headers["PRIVATE-TOKEN"] = token

    try:
        response = requests.get(url, params=params, headers=headers, timeout=30)
        response.raise_for_status()
        commits = response.json()
    except (requests.RequestException, ValueError):
        return None

    if not isinstance(commits, list) or not commits:
        return None

    first = commits[0] or {}
    commit = first.get("commit") or {}
    return iso_to_timestamp(
        (commit.get("committer") or {}).get("date")
        or (commit.get("author") or {}).get("date")
        or first.get("committed_date")
        or first.get("created_at")
    )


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
    headers = {"User-Agent": "TechDebtManager", "Accept": "application/json"}
    is_github = "github" in host and "gitlab" not in host
    since_iso = (datetime.now(timezone.utc) - timedelta(days=90)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )

    def get_json(url, params=None):
        try:
            response = requests.get(url, headers=headers, params=params, timeout=30)
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError):
            return None

    if is_github:
        api = "https://api.github.com"
        if token:
            headers["Authorization"] = f"token {token}"
        info = get_json(f"{api}/repos/{owner}/{repo}")
        if not isinstance(info, dict):
            log(f"⚠️  GitHub API не отдал метрики для {owner}/{repo}")
            return {}

        commit_params = {"since": since_iso, "per_page": 100}
        if branch:
            commit_params["sha"] = branch
        commits = get_json(f"{api}/repos/{owner}/{repo}/commits", commit_params) or []
        contributors = get_json(
            f"{api}/repos/{owner}/{repo}/contributors", {"per_page": 100}
        ) or []
        pulls = get_json(
            f"{api}/repos/{owner}/{repo}/pulls",
            {"state": "all", "per_page": 100, "sort": "updated", "direction": "desc"},
        ) or []

        authors = {
            ((item.get("author") or {}).get("login") or (item.get("commit") or {}).get("author", {}).get("email") or item.get("sha"))
            for item in commits
            if isinstance(item, dict)
        }
        metrics = {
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
            "active_authors_last_90_days": len(authors),
            "contributors": len(contributors),
            "pull_requests_recent": len(pulls),
            "open_pull_requests_recent": sum(1 for item in pulls if isinstance(item, dict) and item.get("state") == "open"),
            "avg_merge_hours": _average_merge_hours(pulls),
        }
    else:
        api = f"https://{host}/api/v4"
        if token:
            headers["PRIVATE-TOKEN"] = token
        project = quote(f"{owner}/{repo}", safe="")
        info = get_json(f"{api}/projects/{project}")
        if not isinstance(info, dict):
            log(f"⚠️  GitLab API не отдал метрики для {owner}/{repo}")
            return {}

        commit_params = {"since": since_iso, "per_page": 100}
        if branch:
            commit_params["ref_name"] = branch
        commits = get_json(f"{api}/projects/{project}/repository/commits", commit_params) or []
        contributors = get_json(
            f"{api}/projects/{project}/repository/contributors", {"per_page": 100}
        ) or []
        merges = get_json(
            f"{api}/projects/{project}/merge_requests",
            {"state": "merged", "per_page": 100, "order_by": "updated_at"},
        ) or []
        opened = get_json(
            f"{api}/projects/{project}/merge_requests",
            {"state": "opened", "per_page": 100},
        ) or []
        issue_stats = get_json(f"{api}/projects/{project}/issues_statistics") or {}
        open_issues = (
            ((issue_stats.get("statistics") or {}).get("counts") or {}).get("opened")
            if isinstance(issue_stats, dict)
            else None
        ) or info.get("open_issues_count")

        authors = {
            item.get("author_name") or item.get("author_email") or item.get("id")
            for item in commits
            if isinstance(item, dict)
        }
        metrics = {
            "provider": "gitlab",
            "repo": f"{owner}/{repo}",
            "default_branch": info.get("default_branch"),
            "stars": info.get("star_count"),
            "forks": info.get("forks_count"),
            "open_issues": open_issues,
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

    metrics["fetched_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    log(
        f"📊 Метрики {metrics['provider']} API: коммитов за 90 дней — "
        f"{metrics.get('commits_last_90_days')}, авторов — "
        f"{metrics.get('active_authors_last_90_days')}, участников — "
        f"{metrics.get('contributors')}"
    )
    return metrics


def download_archive(host, owner, repo, branch, token, dest):
    require_requests()
    headers = {"User-Agent": "TechDebtManager"}

    if "github" in host:
        kind = "tar"
        url = f"https://api.github.com/repos/{owner}/{repo}/tarball"
        if branch:
            url += f"/{quote(branch)}"
        params = None
        if token:
            headers["Authorization"] = f"token {token}"
    else:
        kind = "zip"
        project = quote(f"{owner}/{repo}", safe="")
        url = f"https://{host}/api/v4/projects/{project}/repository/archive.zip"
        params = {"sha": branch} if branch else None
        if token:
            headers["PRIVATE-TOKEN"] = token

    suffix = ".tar.gz" if kind == "tar" else ".zip"
    with tempfile.TemporaryDirectory() as tmp_dir:
        archive_path = Path(tmp_dir) / f"repository{suffix}"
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
                        handle.write(chunk)
        except requests.RequestException as exc:
            raise PipelineError(f"Не удалось скачать архив репозитория: {exc}") from exc

        if kind == "tar":
            extract_tar(archive_path, dest)
        else:
            extract_zip(archive_path, dest)


def drop_archive_root(names):
    """Определяет единственную корневую папку архива GitHub/GitLab."""
    roots = {name.split("/", 1)[0] for name in names if name}
    return roots.pop() if len(roots) == 1 else None


def extract_tar(archive_path, dest):
    with tarfile.open(archive_path) as archive:
        members = archive.getmembers()
        root = drop_archive_root([member.name for member in members])
        prepared = []
        for member in members:
            name = member.name
            if root:
                if name == root:
                    continue
                if not name.startswith(f"{root}/"):
                    continue
                name = name[len(root) + 1:]
            if name:
                member.name = name
                prepared.append(member)
        try:
            archive.extractall(dest, members=prepared, filter="data")
        except TypeError:  # Python < 3.12
            archive.extractall(dest, members=prepared)


def extract_zip(archive_path, dest):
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
            target = dest / name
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
        response = requests.get(url, params=params, auth=auth, timeout=60)
        response.raise_for_status()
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

    payload = {
        "project_key": project_key,
        "sonar_url": sonar_url,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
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


def wait_for_sonarqube(sonar_url, timeout=DEFAULT_TIMEOUT):
    """Ждёт, пока SonarQube поднимется и отдаст статус UP."""
    require_requests()
    url = f"{sonar_url.rstrip('/')}/api/system/status"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            response = requests.get(url, timeout=10)
            if response.ok and response.json().get("status") == "UP":
                log("✅ SonarQube готов к работе")
                return True
        except requests.RequestException:
            pass
        log("   ... SonarQube ещё запускается")
        time.sleep(5)
    return False


def read_ce_task_id(source):
    """Возвращает ceTaskId из отчёта sonar-scanner или Scanner for MSBuild."""
    source = Path(source)
    reports = [source / ".scannerwork" / "report-task.txt"]
    try:
        # Scanner for MSBuild кладёт отчёт в .sonarqube/out/...
        reports.extend((source / ".sonarqube").rglob("report-task.txt"))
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


def wait_for_computation(
    project_key, sonar_url, sonar_token, timeout=DEFAULT_TIMEOUT, task_id=None
):
    """Ждёт завершения фоновой обработки отчёта (Compute Engine).

    Если известен ceTaskId, следит за конкретной задачей: это точнее, чем
    /api/ce/component, где последняя успешная задача остаётся в current.
    """
    require_requests()
    auth = (sonar_token, "") if sonar_token else None
    deadline = time.time() + timeout

    if task_id:
        url = f"{sonar_url.rstrip('/')}/api/ce/task"
        while time.time() < deadline:
            try:
                response = requests.get(url, params={"id": task_id}, auth=auth, timeout=15)
                if response.ok:
                    task = response.json().get("task") or {}
                    status = task.get("status")
                    if status == "SUCCESS":
                        log("✅ SonarQube обработал отчёт")
                        return True
                    if status in ("FAILED", "CANCELED"):
                        error = task.get("error") or {}
                        detail = task.get("errorMsg") or error.get("message") or ""
                        raise PipelineError(
                            "SonarQube не смог обработать отчёт"
                            + (f": {detail}" if detail else " — смотрите логи задачи в интерфейсе.")
                        )
            except requests.RequestException:
                pass
            log("   ... SonarQube обрабатывает отчёт")
            time.sleep(2)
        log("⚠️  SonarQube всё ещё обрабатывает отчёт — собираю то, что уже доступно")
        return False

    url = f"{sonar_url.rstrip('/')}/api/ce/component"
    time.sleep(2)  # даём SonarQube поставить задачу в очередь
    while time.time() < deadline:
        try:
            response = requests.get(url, params={"component": project_key}, auth=auth, timeout=15)
            if response.ok:
                data = response.json()
                current = data.get("current") or {}
                queue = data.get("queue") or []
                status = current.get("status")
                if status in ("FAILED", "CANCELED"):
                    raise PipelineError(
                        "SonarQube не смог обработать отчёт — смотрите логи задачи в интерфейсе."
                    )
                if status == "SUCCESS" and not queue:
                    return True
                if not current and not queue:
                    return True
        except requests.RequestException:
            pass
        log("   ... SonarQube обрабатывает отчёт")
        time.sleep(3)
    log("⚠️  SonarQube всё ещё обрабатывает отчёт — собираю то, что уже доступно")
    return False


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
    ".git", ".idea", "node_modules", "dist", "build", "target", ".gradle", ".venv",
    "venv", "bin", "obj", "vendor", "Pods", ".dart_tool", "coverage", ".next",
    ".nuxt", "out", ".tox", "__pycache__",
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
    ".c": "C/C++",
    ".cc": "C/C++",
    ".cpp": "C/C++",
    ".h": "C/C++",
    ".hpp": "C/C++",
    ".rs": "Rust",
    ".m": "Objective-C",
    ".mm": "Objective-C",
}

# Языки, которые разбирает открытая SonarQube Community Edition (то, что у нас запущено).
COMMUNITY_LANGUAGES = {
    "Java", "Kotlin", "C#", "VB.NET", "JavaScript", "TypeScript", "Vue", "Svelte",
    "HTML", "CSS", "Python", "PHP", "Go", "Ruby", "Scala", "Groovy", "XML", "SQL",
}

SCAN_EXCLUSIONS = [
    "**/.git/**", "**/node_modules/**", "**/dist/**", "**/build/**", "**/bin/**",
    "**/obj/**", "**/target/**", "**/.gradle/**", "**/.venv/**", "**/venv/**",
    "**/vendor/**", "**/Pods/**", "**/.dart_tool/**", "**/coverage/**", "**/out/**",
    "**/*.min.js", "**/*.min.css", "**/*.designer.cs", "**/package-lock.json",
    "**/yarn.lock", "**/pnpm-lock.yaml",
]

DOTNET_SUFFIXES = {".sln", ".csproj", ".vbproj", ".fsproj"}


def iter_source_files(source, limit=20000):
    """Файлы проекта без служебных каталогов (node_modules, bin, build и т.п.)."""
    source = Path(source)
    seen = 0
    for root, dirnames, filenames in os.walk(source):
        dirnames[:] = [name for name in dirnames if name not in SKIP_SCAN_DIRS]
        for name in filenames:
            yield Path(root) / name
            seen += 1
            if seen >= limit:
                return


def detect_project_profile(source):
    """Определяет стек проекта: языки, тип (сайт, мобильное, десктоп, бэкенд)."""
    counts = {}
    markers = set()

    for path in iter_source_files(source):
        suffix = path.suffix.lower()
        if suffix in DOTNET_SUFFIXES:
            markers.add(suffix)
        if path.name in {
            "package.json", "pom.xml", "build.gradle", "build.gradle.kts",
            "settings.gradle", "settings.gradle.kts", "AndroidManifest.xml",
            "pubspec.yaml", "Package.swift", "go.mod", "Gemfile",
            "composer.json", "requirements.txt", "pyproject.toml", "CMakeLists.txt",
        }:
            markers.add(path.name)
        language = LANGUAGE_BY_SUFFIX.get(suffix)
        if language:
            counts[language] = counts.get(language, 0) + 1

    languages = sorted(counts, key=lambda item: counts[item], reverse=True)
    language_set = set(languages)
    kinds = []

    if "AndroidManifest.xml" in markers:
        kinds.append("мобильное (Android)")
    if "pubspec.yaml" in markers:
        kinds.append("мобильное (Flutter)")
    if language_set & {"Swift", "Objective-C"} or "Package.swift" in markers:
        kinds.append("мобильное/десктоп (Apple)")
    if markers & DOTNET_SUFFIXES:
        kinds.append("десктоп/сервер (.NET)")
    if language_set & {"JavaScript", "TypeScript", "Vue", "Svelte"} or (
        "HTML" in language_set and "package.json" in markers
    ):
        kinds.append("сайт (веб)")
    if language_set & {"Python", "PHP", "Go", "Ruby"} or markers & {
        "go.mod", "Gemfile", "composer.json", "requirements.txt", "pyproject.toml"
    }:
        kinds.append("серверное приложение")
    if language_set & {"Java", "Kotlin"} and "мобильное (Android)" not in kinds:
        kinds.append("JVM (сервер/десктоп)")
    if "C/C++" in language_set:
        kinds.append("десктоп/системное (C/C++)")

    return {
        "languages": counts,
        "kinds": kinds,
        "supported": [language for language in languages if language in COMMUNITY_LANGUAGES],
        "unsupported": [
            language for language in languages if language not in COMMUNITY_LANGUAGES
        ],
        "dotnet": bool(markers & DOTNET_SUFFIXES),
        "java_like": bool(language_set & {"Java", "Kotlin"}),
    }


def profile_summary(profile):
    """Короткое описание проекта для логов и прогресса проверки."""
    kinds = " + ".join(profile["kinds"]) or "тип не определён"
    supported = ", ".join(profile["supported"][:8]) or "нет поддерживаемых языков"
    summary = f"{kinds}; SonarQube проверит: {supported}"

    if profile["unsupported"]:
        summary += (
            "; не поддерживается в Community Edition: "
            + ", ".join(profile["unsupported"])
        )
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


def find_dotnet_target(source):
    """Решение/проект .NET для сборки перед анализом C# и VB.NET."""
    source = Path(source)
    targets = [
        path
        for path in source.rglob("*")
        if path.suffix.lower() in DOTNET_SUFFIXES
        and SKIP_SCAN_DIRS.isdisjoint(path.relative_to(source).parts[:-1])
    ]
    return min(targets, key=lambda path: len(path.parts)) if targets else None


def run_dotnet_scanner(source, project_key, sonar_url, sonar_token, exclusions, output):
    """Сборка .NET и анализ C#/VB через Scanner for MSBuild.

    Без сборки Roslyn-анализатор вообще не запускается, поэтому для десктопных и
    серверных .NET-проектов сканер для MSBuild — единственный рабочий путь.
    """
    target = find_dotnet_target(source)
    if target is None:
        return None

    source = Path(source)
    log(f"🧪 .NET-проект: {target.relative_to(source)} — сборка и анализ через Scanner for MSBuild")
    common = [
        f"/k:{project_key}",
        f"/n:{project_key}",
        f"/d:sonar.host.url={sonar_url}",
        f"/d:sonar.token={sonar_token}",
        "/d:sonar.scm.disabled=true",
        # Предупреждения компилятора (CS8618, CA1822 и т.п.) — не технический долг:
        # в дашборд должны попадать правила SonarQube, а не сообщения Roslyn.
        "/d:sonar.cs.roslyn.ignoreIssues=true",
        f"/d:sonar.exclusions={exclusions}",
    ]
    commands = [
        ["dotnet", "sonarscanner", "begin", *common],
        ["dotnet", "build", str(target), "--nologo"],
        ["dotnet", "sonarscanner", "end", f"/d:sonar.token={sonar_token}"],
    ]

    result = None
    for command in commands:
        log("   " + " ".join(command))
        result = subprocess.run(
            command,
            cwd=str(source),
            check=False,
            stdout=output,
            stderr=subprocess.STDOUT,
            text=True,
        )
        if result.returncode != 0:
            log("⚠️  Сборка .NET не удалась — C#/VB останутся без анализа, продолжаю остальные файлы")
            return result
    return result


def run_sonar_scanner(source, project_key, sonar_url, sonar_token):
    """Анализирует проект: .NET — через Scanner for MSBuild, остальное — sonar-scanner."""
    source = Path(source).resolve()
    # Хвосты прерванного скана (.scannerwork/.sonartmp) ломают следующий запуск.
    shutil.rmtree(source / ".scannerwork", ignore_errors=True)
    profile = detect_project_profile(source)
    log(f"🧩 Тип проекта: {profile_summary(profile)}")

    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as output:
        exclusions = list(SCAN_EXCLUSIONS)

        if profile["dotnet"] and shutil.which("dotnet") and shutil.which("sonar-scanner"):
            dotnet_result = run_dotnet_scanner(
                source, project_key, sonar_url, sonar_token, ",".join(exclusions), output
            )
            if dotnet_result is not None and dotnet_result.returncode == 0:
                # Scanner for MSBuild сам запускает полный анализ (C#/VB + веб).
                # Второй проход обычного сканера исключил бы .cs из проекта и
                # закрыл бы уже найденные проблемы C#.
                log("✅ .NET-анализ завершён — C#/VB и остальные файлы проверены")
                output.seek(0)
                sys.stdout.write(output.read())
                sys.stdout.flush()

                task_id = read_ce_task_id(source)
                if task_id:
                    log(f"   Задача SonarQube: {task_id}")
                return task_id

        parameters = [
            f"-Dsonar.host.url={sonar_url}",
            f"-Dsonar.token={sonar_token}",
            f"-Dsonar.projectKey={project_key}",
            f"-Dsonar.projectName={project_key}",
            "-Dsonar.sources=.",
            "-Dsonar.sourceEncoding=UTF-8",
            "-Dsonar.scm.disabled=true",
            f"-Dsonar.exclusions={','.join(exclusions)}",
        ]

        if profile["java_like"]:
            # Без собранных классов Java-анализатор падает с AnalysisException
            # ("please provide compiled classes with sonar.java.binaries"). Собирать
            # Android/Gradle/Maven проект внутри контейнера нельзя, поэтому отключаем
            # проверку classpath: правила, которым нужен байткод, будут недоступны.
            parameters.append("-Dsonar.java.binaries=.")
            log("ℹ️ Java/Kotlin без собранных классов — анализ по исходникам")

        scanner = shutil.which("sonar-scanner")
        if scanner:
            log("🧪 Запуск sonar-scanner...")
            result = subprocess.run(
                [scanner, *parameters],
                cwd=str(source),
                check=False,
                stdout=output,
                stderr=subprocess.STDOUT,
                text=True,
            )
        else:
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
            result = subprocess.run(
                command,
                check=False,
                stdout=output,
                stderr=subprocess.STDOUT,
                text=True,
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

    task_id = read_ce_task_id(source)
    if task_id:
        log(f"   Задача SonarQube: {task_id}")
    return task_id


def process_with_sonar(args, source):
    """Полный цикл SonarQube: (запуск сервера) -> скан -> сбор данных."""
    sonar_url = args.sonar_url.rstrip("/")

    if args.start_sonarqube:
        start_sonarqube()

    if not wait_for_sonarqube(sonar_url, args.scan_timeout):
        raise PipelineError(
            f"SonarQube недоступен по адресу {sonar_url}. "
            "Запустите: docker compose up -d sonarqube"
        )

    if not args.skip_scan:
        task_id = run_sonar_scanner(source, args.project_key, sonar_url, args.sonar_token)
        wait_for_computation(
            args.project_key, sonar_url, args.sonar_token, args.scan_timeout, task_id
        )

    payload = collect_sonar_data(
        args.project_key,
        sonar_url,
        args.sonar_token,
        source=source,
        repo_url=getattr(args, "repo", "") or "",
        branch=getattr(args, "branch", None),
        token=getattr(args, "git_token", "") or "",
    )

    try:
        run_semgrep(source, project_key=args.project_key)
        merged = merge_semgrep_into_sonar_data(args.project_key)
        if merged is not None:
            payload = merged
    except PipelineError as exc:
        log(f"⚠️  Semgrep не выполнен: {exc}")
        _remove_file(SEMGREP_DATA_PATH)

    return payload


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


def normalize_semgrep_finding(result):
    """Приводит одну находку Semgrep к единому виду для JSON-отчёта."""
    if not isinstance(result, dict):
        return None
    extra = result.get("extra") if isinstance(result.get("extra"), dict) else {}
    meta = extra.get("metadata") if isinstance(extra.get("metadata"), dict) else {}
    start = result.get("start") if isinstance(result.get("start"), dict) else {}
    end = result.get("end") if isinstance(result.get("end"), dict) else {}

    def as_list(value):
        if isinstance(value, list):
            return [str(item) for item in value if item is not None]
        return [str(value)] if value else []

    raw_severity = str(extra.get("severity") or "WARNING").upper()
    severity = SEMGREP_SEVERITY_MAP.get(raw_severity, "MAJOR")
    category = str(meta.get("category") or "security")
    category_lower = category.lower()
    if "correctness" in category_lower or "bug" in category_lower:
        issue_type = "BUG"
    elif "maintain" in category_lower or "best-practice" in category_lower:
        issue_type = "CODE_SMELL"
    else:
        issue_type = "VULNERABILITY"

    rule = str(result.get("check_id") or "semgrep")
    file_path = str(result.get("path") or "").replace("\\", "/")
    line = start.get("line")
    column = start.get("col")
    fingerprint = result.get("fingerprint") or extra.get("fingerprint")
    return {
        "id": f"{rule}:{file_path}:{line}:{column}",
        "check_id": rule,
        "rule": rule,
        "message": str(extra.get("message") or "").strip(),
        "category": category,
        "type": issue_type,
        "semgrep_severity": raw_severity,
        "severity": severity,
        "file": file_path,
        "line": line,
        "end_line": end.get("line"),
        "column": column,
        "end_column": end.get("col"),
        "cwe": as_list(meta.get("cwe")),
        "owasp": as_list(meta.get("owasp")),
        "confidence": meta.get("confidence"),
        "impact": meta.get("impact"),
        "likelihood": meta.get("likelihood"),
        "references": as_list(meta.get("references")),
        "fix": extra.get("fix") if isinstance(extra.get("fix"), str) else None,
        "fingerprint": fingerprint,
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


def run_semgrep(source, output_path=SEMGREP_DATA_PATH, project_key=None, config=None, timeout=DEFAULT_TIMEOUT):
    """Запускает Semgrep CE и сохраняет нормализованный JSON-отчёт.

    В контейнере semgrep и правила уже лежат в образе, поэтому при проверке
    инструмент и правила не скачиваются из сети.
    """
    source = Path(source).resolve()
    if not source.is_dir():
        raise PipelineError(f"Папка с кодом не найдена: {source}")

    config = str(config or semgrep_config_path())
    semgrep = shutil.which("semgrep")
    local_config = Path(config).expanduser()
    config_is_path = local_config.is_absolute() or config.startswith((".", "~")) or "\\" in config
    run_cwd = str(source)
    command = []

    # Локальный semgrep используем, только если его правила доступны на хосте;
    # иначе запускаем semgrep из образа, где правила уже лежат в /opt/semgrep-rules.
    if semgrep and (not config_is_path or local_config.exists()):
        command = [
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
    else:
        docker = shutil.which("docker")
        if not docker:
            raise PipelineError(
                "Не найден semgrep. Запустите анализ в контейнере: docker compose run --rm pipeline semgrep"
            )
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

    for pattern in SEMGREP_EXCLUDES:
        command += ["--exclude", pattern]

    log(f"🛡️  Запуск Semgrep (правила: {config})...")
    try:
        result = subprocess.run(
            command,
            cwd=run_cwd,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise PipelineError(f"Semgrep не завершился за {timeout} с") from exc
    except OSError as exc:
        raise PipelineError(f"Не удалось запустить Semgrep: {exc}") from exc

    raw = None
    if result.stdout and result.stdout.strip():
        try:
            raw = json.loads(result.stdout)
        except json.JSONDecodeError:
            raw = None

    if not isinstance(raw, dict) or not isinstance(raw.get("results"), list):
        details = (result.stderr or result.stdout or "").strip().splitlines()
        tail = " | ".join(line.strip() for line in details[-3:] if line.strip())
        raise PipelineError(
            f"Semgrep завершился с ошибкой (код {result.returncode}): {tail or 'нет вывода'}"
        )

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

    by_severity = {level: 0 for level in ("BLOCKER", "CRITICAL", "MAJOR", "MINOR", "INFO")}
    by_semgrep_severity = {level: 0 for level in ("ERROR", "WARNING", "INFO")}
    for finding in findings:
        by_severity[finding["severity"]] = by_severity.get(finding["severity"], 0) + 1
        raw_level = finding["semgrep_severity"]
        by_semgrep_severity[raw_level] = by_semgrep_severity.get(raw_level, 0) + 1

    errors = []
    for error in raw.get("errors") or []:
        if isinstance(error, dict):
            errors.append(
                {
                    "type": error.get("type"),
                    "message": error.get("message") or error.get("code"),
                    "path": error.get("path"),
                }
            )

    paths = raw.get("paths") if isinstance(raw.get("paths"), dict) else {}
    scanned = paths.get("scanned") if isinstance(paths.get("scanned"), list) else []
    payload = {
        "tool": "semgrep",
        "version": raw.get("version"),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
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
    semgrep_issues = []
    for finding in report.get("findings") or []:
        if not isinstance(finding, dict):
            continue
        file_path = finding.get("file") or "?"
        identifier = finding.get("fingerprint") or (
            f"{finding.get('rule')}:{file_path}:{finding.get('line')}:{finding.get('column')}"
        )
        semgrep_issues.append(
            {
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
        )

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


def build_analysis_prompt(data):
    """Формирует промпт, ответ на который разбирает дашборд."""
    metrics = {metric.get("key"): metric.get("value") for metric in data.get("metrics", [])}

    def metric(key, fallback="нет данных"):
        value = metrics.get(key)
        return fallback if value in (None, "") else value

    issues = sorted_issues(data)
    semgrep_summary = data.get("semgrep") if isinstance(data.get("semgrep"), dict) else {}
    lines = []
    for issue in issues[:MAX_ISSUES]:
        component = str(issue.get("component", "?")).split(":")[-1]
        source = issue.get("source")
        source_note = f", источник: {source}" if source else ""
        lines.append(
            f"- [{issue.get('severity', 'UNKNOWN')}] {issue.get('type', 'ISSUE')} "
            f"в {component}:{issue.get('line', '?')}: {issue.get('message', 'Без описания')} "
            f"(правило: {issue.get('rule', '?')}, трудозатраты: {issue.get('effort') or 'неизвестно'}{source_note})"
        )

    if not lines:
        raise PipelineError("В данных SonarQube и Semgrep нет проблем — объяснять нечего.")

    truncated = ""
    if len(issues) > MAX_ISSUES:
        truncated = f"\n(показаны первые {MAX_ISSUES} из {len(issues)} проблем)"

    project_key = data.get("project_key", DEFAULT_PROJECT_KEY)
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
1. Объясни каждую проблему простым человеческим языком: что не так и почему это важно.
2. Расположи проблемы по важности — от самых критичных к менее важным, учитывая severity, тип и влияние на бизнес.
3. Для каждой проблемы дай краткую рекомендацию по исправлению.

Ответ оформи строго по шаблону, без вступлений и выводов:

### 1. Подробное объяснение каждой проблемы:
- **<ТИП> в <файл>:<строка>**
  *Что не так:* ...
  *Почему это важно:* ...

### 2. Проблемы по степени важности (от наиболее важных):
1. **<ТИП> в <файл>:<строка>** *(критичная / средняя / низкая важность)*
   Причина: ...

### 3. Рекомендации по устранению каждой проблемы:
- **Для <ТИП> в <файл>:<строка>:** ...

Значения ТИП, файл и строку бери ровно такими, как в списке проблем."""


def ask_gigachat(prompt, credentials, model, attempts=3):
    """Запрос к GigaChat с длинным таймаутом и повторами.

    SDK по умолчанию ждёт ответ 30 секунд, а разбор большого отчёта GigaChat
    генерирует дольше — httpx падал с "The read operation timed out".
    Таймаут настраивается через GIGACHAT_TIMEOUT (в секундах).
    """
    from gigachat import GigaChat
    from gigachat.models import Chat, Messages, MessagesRole

    timeout = float(read_setting("GIGACHAT_TIMEOUT", "300") or 300)
    last_error = None

    for attempt in range(1, attempts + 1):
        try:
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
        except Exception as exc:  # сеть, таймауты, авторизация, лимиты GigaChat
            last_error = exc
            if attempt < attempts:
                pause = 5 * attempt
                log(
                    f"⚠️  GigaChat не ответил (попытка {attempt} из {attempts}): {exc}. "
                    f"Повтор через {pause} с"
                )
                time.sleep(pause)

    raise PipelineError(
        f"GigaChat не ответил за {int(timeout)} с (попыток: {attempts}): {last_error}"
    )


def explain_and_rank_with_gigachat(
    sonar_data_path=SONAR_DATA_PATH,
    output_path=GIGACHAT_REPORT_PATH,
    credentials="",
    model=DEFAULT_GIGACHAT_MODEL,
):
    """Отправляет проблемы в GigaChat и сохраняет объяснения, ранжирование и рекомендации."""
    data = load_sonar_data(sonar_data_path)
    prompt = build_analysis_prompt(data)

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
    result = ask_gigachat(prompt, credentials, model)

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
                "effort": issue.get("effort") or "неизвестно",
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


def normalize_prioritization(payload, data):
    """Приводит ответ GigaChat к единому списку проблем с оценками."""
    source_rows = {row["n"]: row for row in issue_rows(data)}
    raw_items = (payload or {}).get("prioritization")
    items = []
    if isinstance(raw_items, list):
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            try:
                number = int(raw.get("n"))
            except (TypeError, ValueError):
                number = None
            origin = source_rows.get(number) or {}
            risk = clamp_int(raw.get("technical_risk"))
            business = clamp_int(raw.get("business_criticality"))
            score = risk * business
            items.append(
                {
                    "type": str(raw.get("type") or origin.get("type") or "ISSUE"),
                    "file": str(raw.get("file") or origin.get("file") or ""),
                    "line": raw.get("line") if raw.get("line") is not None else origin.get("line"),
                    "title": str(raw.get("title") or f"{origin.get('type', 'Проблема')} в {origin.get('file', '')}:{origin.get('line') or '?'}"),
                    "severity": origin.get("severity", "UNKNOWN"),
                    "message": origin.get("message", ""),
                    "effort": origin.get("effort", "неизвестно"),
                    "technical_risk": risk,
                    "business_criticality": business,
                    "score": score,
                    "level": normalize_level(raw.get("level"), score),
                    "reason": str(raw.get("reason") or ""),
                    "source": origin.get("source") or "sonarqube",
                }
            )
    if not items:
        return fallback_prioritization(data)
    items.sort(key=lambda item: item["score"], reverse=True)
    for index, item in enumerate(items, start=1):
        item["rank"] = index
    return items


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
                        "effort": item.get("effort") or "неизвестно",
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


def normalize_roadmap(payload, prioritization):
    """Приводит roadmap из ответа GigaChat к единому виду."""
    raw = (payload or {}).get("roadmap")
    if not isinstance(raw, dict):
        return fallback_roadmap(prioritization)

    phases = []
    for phase in raw.get("phases") or []:
        if not isinstance(phase, dict):
            continue
        items = []
        for item in phase.get("items") or []:
            if not isinstance(item, dict):
                continue
            action = str(item.get("action") or item.get("title") or "").strip()
            if not action:
                continue
            items.append(
                {
                    "action": action,
                    "file": str(item.get("file") or ""),
                    "line": item.get("line"),
                    "priority": normalize_level(item.get("priority"), 50),
                    "effort": str(item.get("effort") or "неизвестно"),
                    "effect": str(item.get("effect") or ""),
                }
            )
        name = str(phase.get("name") or "").strip()
        if not name and not items:
            continue
        phases.append(
            {
                "name": name or f"Фаза {len(phases) + 1}",
                "period": str(phase.get("period") or ""),
                "goal": str(phase.get("goal") or ""),
                "items": items,
            }
        )
    if not phases:
        return fallback_roadmap(prioritization)
    return {"summary": str(raw.get("summary") or ""), "phases": phases}


def persist_roadmap(prioritization, roadmap, model="", source="gigachat", output_path=ROADMAP_PATH):
    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "model": model,
        "source": source,
        "prioritization": prioritization,
        "roadmap": roadmap,
    }
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return payload


def prioritize_and_build_roadmap(
    sonar_data_path=SONAR_DATA_PATH,
    output_path=ROADMAP_PATH,
    credentials="",
    model=DEFAULT_GIGACHAT_MODEL,
):
    """GigaChat оценивает проблемы (риск × бизнес-критичность) и строит roadmap."""
    data = load_sonar_data(sonar_data_path)
    if not (data.get("issues") or []):
        return persist_roadmap([], {"summary": "Проблем не найдено.", "phases": []}, model, "empty", output_path)

    source = "gigachat"
    parsed = None
    if not credentials:
        log("⚠️  Нет GIGACHAT_CREDENTIALS — приоритеты и roadmap считаются по правилам")
        source = "rules"
    else:
        prompt = build_prioritization_prompt(data)
        try:
            log(f"🧭 GigaChat оценивает приоритеты и строит roadmap ({model})...")
            answer = ask_gigachat(prompt, credentials, model)
            parsed = extract_json_object(answer)
            if parsed is None:
                log("⚠️  GigaChat вернул не JSON — приоритеты и roadmap считаются по правилам")
                source = "rules"
        except PipelineError as exc:
            log(f"⚠️  {exc} — приоритеты и roadmap считаются по правилам")
            source = "rules"

    prioritization = normalize_prioritization(parsed, data)
    roadmap = normalize_roadmap(parsed, prioritization)
    payload = persist_roadmap(prioritization, roadmap, model, source, output_path)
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
    explain_and_rank_with_gigachat(args.input, args.output, credentials, args.model)
    try:
        prioritize_and_build_roadmap(args.input, ROADMAP_PATH, credentials, args.model)
    except PipelineError as exc:
        log(f"⚠️  Roadmap не построен: {exc}")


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
    explain_and_rank_with_gigachat(SONAR_DATA_PATH, GIGACHAT_REPORT_PATH, credentials, args.model)
    try:
        prioritize_and_build_roadmap(SONAR_DATA_PATH, ROADMAP_PATH, credentials, args.model)
    except PipelineError as exc:
        log(f"⚠️  Roadmap не построен: {exc}")
    log("🎉 Пайплайн завершён. Обновите дашборд: cd dashboard && npm run dev")


def main(argv=None):
    load_env_file(BASE_DIR / ".env")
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
