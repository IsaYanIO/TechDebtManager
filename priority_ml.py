#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ML-приоритизация проблем (логистическая регрессия).

Модель — мультиномиальная логистическая регрессия по четырём уровням
приоритета (critical/high/medium/low). Для каждой проблемы она даёт
технический риск (1–10), бизнес-критичность (1–10) и итог «риск ×
критичность» (1–100). Обучение — на размеченных проверках из БД (таблица project_files) и файлах
свежей разметки GigaChat из data/ml/labeled. Прогноз работает без
scikit-learn: коэффициенты хранятся в JSON.
"""

import json
import math
import re
import time
from collections import Counter
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
PROJECTS_DIR = DATA_DIR / "projects"
MODEL_PATH = DATA_DIR / "ml" / "priority_model.json"
LABELED_DIR = DATA_DIR / "ml" / "labeled"

DEFAULT_GITHUB_USER = "IsaYanIO"
LEVEL_ORDER = ["low", "medium", "high", "critical"]

FEATURES = [
    "severity_rank",
    "is_vulnerability",
    "is_bug",
    "is_code_smell",
    "from_semgrep",
    "effort_log",
    "effort_known",
    "line_log",
    "file_depth",
    "file_is_test",
    "file_is_ui",
    "file_issues",
    "file_critical_issues",
    "project_critical_ratio",
    "project_coverage",
    "project_duplication",
    "project_debt_ratio",
    "project_ncloc_log",
    "project_bugs_log",
    "project_vulns_log",
    "repo_commits_log",
    "repo_authors_log",
    "repo_open_issues_log",
    "repo_contributors_log",
    "repo_active",
]

FEATURE_LABELS = {
    "severity_rank": "высокая критичность правила (severity)",
    "is_vulnerability": "тип «уязвимость»",
    "is_bug": "тип «баг»",
    "is_code_smell": "тип «код-смелл»",
    "from_semgrep": "находка Semgrep (безопасность)",
    "effort_log": "трудозатраты на исправление",
    "effort_known": "известные трудозатраты",
    "line_log": "позиция проблемы в файле",
    "file_depth": "глубина пути файла",
    "file_is_test": "файл тестов",
    "file_is_ui": "файл интерфейса",
    "file_issues": "число проблем в файле",
    "file_critical_issues": "критичные проблемы в файле",
    "project_critical_ratio": "доля критичных проблем в проекте",
    "project_coverage": "покрытие тестами",
    "project_duplication": "дублирование кода",
    "project_debt_ratio": "технический долг на строку кода",
    "project_ncloc_log": "размер проекта (строк кода)",
    "project_bugs_log": "баги в проекте",
    "project_vulns_log": "уязвимости в проекте",
    "repo_commits_log": "коммиты за 90 дней",
    "repo_authors_log": "активные авторы за 90 дней",
    "repo_open_issues_log": "открытые issues репозитория",
    "repo_contributors_log": "участники репозитория",
    "repo_active": "активность репозитория",
}

SEVERITY_RANK = {"BLOCKER": 5, "CRITICAL": 4, "MAJOR": 3, "MINOR": 2, "INFO": 1}
TEST_HINTS = ("test", "spec", "__tests__", "tests/", "testing")
UI_HINTS = ("activity", "fragment", "component", "screen", "view", "page", "dialog", "layout", "styles")


def _num(value, default=0.0):
    try:
        number = float(str(value).strip().replace(",", "."))
    except (TypeError, ValueError):
        return default
    if math.isnan(number) or math.isinf(number):
        return default
    return number


def parse_effort_minutes(effort):
    """'35min' -> 35, '1h 30min' -> 90, '2d' -> 960."""
    if effort is None:
        return 0.0
    text = str(effort).strip().lower()
    if not text or text in ("неизвестно", "unknown", "none"):
        return 0.0
    total = 0.0
    for value, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(min|h|d)", text):
        number = float(value)
        if unit == "min":
            total += number
        elif unit == "h":
            total += number * 60
        elif unit == "d":
            total += number * 480
    if total == 0 and re.fullmatch(r"\d+(?:\.\d+)?", text):
        total = float(text)
    return total


def _clamp_int(value, low=1, high=10):
    return max(low, min(high, int(round(value))))


def level_from_score(score):
    if score >= 70:
        return "critical"
    if score >= 45:
        return "high"
    if score >= 25:
        return "medium"
    return "low"


def issue_file(issue):
    return str(issue.get("component", "?")).split(":")[-1]


def rows_from_data(data):
    """Проблемы в едином виде (как issue_rows в main.py)."""
    order = {"BLOCKER": 0, "CRITICAL": 1, "MAJOR": 2, "MINOR": 3, "INFO": 4}
    issues = [item for item in (data.get("issues") or []) if isinstance(item, dict)]
    issues = sorted(
        issues,
        key=lambda item: (
            order.get(str(item.get("severity", "")).upper(), 5),
            issue_file(item),
            item.get("line") or 0,
        ),
    )
    rows = []
    for index, issue in enumerate(issues, start=1):
        rows.append(
            {
                "n": index,
                "type": str(issue.get("type", "ISSUE")),
                "file": issue_file(issue),
                "line": issue.get("line"),
                "severity": str(issue.get("severity", "UNKNOWN")),
                "message": issue.get("message", "Без описания"),
                "rule": issue.get("rule", "?"),
                "effort": issue.get("effort") or "неизвестно",
                "source": issue.get("source") or "sonarqube",
            }
        )
    return rows


class FeatureContext:
    """Признаки проблем одного проекта (SonarQube, Semgrep, GitHub/GitLab API)."""

    def __init__(self, data, rows=None):
        self.rows = rows if rows is not None else rows_from_data(data)
        self.metrics = {}
        for metric in data.get("metrics") or []:
            if isinstance(metric, dict) and metric.get("key"):
                self.metrics[metric["key"]] = metric.get("value")
        self.repo = data.get("repo_metrics") if isinstance(data.get("repo_metrics"), dict) else {}
        self.file_counts = Counter(row["file"] for row in self.rows)
        self.file_critical = Counter(
            row["file"]
            for row in self.rows
            if row["severity"].upper() in ("BLOCKER", "CRITICAL")
        )
        total = len(self.rows) or 1
        critical = sum(self.file_critical.values())
        self.project_critical_ratio = critical / total
        ncloc = _num(self.metrics.get("ncloc"), 0.0)
        self.debt_ratio = _num(self.metrics.get("sqale_index"), 0.0) / max(ncloc, 1.0)

    def features(self, row):
        file_path = str(row.get("file") or "").replace("\\", "/")
        lower = file_path.lower()
        parts = [part for part in lower.split("/") if part]
        effort = parse_effort_minutes(row.get("effort"))
        line = _num(row.get("line"), 0.0)
        severity = str(row.get("severity") or "").upper()
        issue_type = str(row.get("type") or "").upper()
        repo = self.repo
        return {
            "severity_rank": SEVERITY_RANK.get(severity, 1),
            "is_vulnerability": 1.0 if issue_type == "VULNERABILITY" else 0.0,
            "is_bug": 1.0 if issue_type == "BUG" else 0.0,
            "is_code_smell": 1.0 if issue_type == "CODE_SMELL" else 0.0,
            "from_semgrep": 1.0 if str(row.get("source") or "").lower() == "semgrep" else 0.0,
            "effort_log": math.log1p(effort),
            "effort_known": 1.0 if effort > 0 else 0.0,
            "line_log": math.log1p(max(line, 0.0)),
            "file_depth": float(len(parts)),
            "file_is_test": 1.0 if any(hint in lower for hint in TEST_HINTS) else 0.0,
            "file_is_ui": 1.0 if any(hint in lower for hint in UI_HINTS) else 0.0,
            "file_issues": math.log1p(self.file_counts.get(row["file"], 0)),
            "file_critical_issues": math.log1p(self.file_critical.get(row["file"], 0)),
            "project_critical_ratio": self.project_critical_ratio,
            "project_coverage": _num(self.metrics.get("coverage"), 0.0) / 100.0,
            "project_duplication": _num(self.metrics.get("duplicated_lines_density"), 0.0) / 100.0,
            "project_debt_ratio": math.log1p(max(self.debt_ratio, 0.0)),
            "project_ncloc_log": math.log1p(max(_num(self.metrics.get("ncloc"), 0.0), 0.0)),
            "project_bugs_log": math.log1p(max(_num(self.metrics.get("bugs"), 0.0), 0.0)),
            "project_vulns_log": math.log1p(max(_num(self.metrics.get("vulnerabilities"), 0.0), 0.0)),
            "repo_commits_log": math.log1p(max(_num(repo.get("commits_last_90_days"), 0.0), 0.0)),
            "repo_authors_log": math.log1p(max(_num(repo.get("active_authors_last_90_days"), 0.0), 0.0)),
            "repo_open_issues_log": math.log1p(max(_num(repo.get("open_issues"), 0.0), 0.0)),
            "repo_contributors_log": math.log1p(max(_num(repo.get("contributors"), 0.0), 0.0)),
            "repo_active": 1.0
            if _num(repo.get("commits_last_90_days"), 0.0) > 0
            or _num(repo.get("active_authors_last_90_days"), 0.0) > 0
            else 0.0,
        }


def _find_issue(rows, item):
    """Ищет проблему SonarQube/Semgrep, к которой относится пункт roadmap."""
    file_path = str(item.get("file") or "")
    line = item.get("line")
    issue_type = str(item.get("type") or "").upper()
    message = str(item.get("message") or "").strip()
    candidates = [
        row
        for row in rows
        if row["file"] == file_path and (line is None or row.get("line") == line)
    ]
    for row in candidates:
        if row["type"].upper() == issue_type and row["message"].strip() == message:
            return row
    for row in candidates:
        if row["type"].upper() == issue_type:
            return row
    return candidates[0] if candidates else None


def _repo_name(project_name, data):
    repo = (data.get("repo_metrics") or {}).get("repo")
    if repo:
        return repo
    # TechDebtManager-IsaYanIO-HolidayKeeper2--master -> IsaYanIO/HolidayKeeper2
    rest = project_name.split("--", 1)[0]
    if "-" in rest:
        rest = rest.split("-", 1)[1]
    owner, _, name = rest.partition("-")
    return f"{owner}/{name}" if owner and name else project_name


def _project_texts(projects_dir=None):
    """Пары (имя проекта, roadmap.json, sonar_full_data.json) из последних проверок БД."""
    try:
        import auth

        with auth.connect() as db:
            rows = db.execute(
                """
                SELECT p.project_key AS name, r.content AS roadmap, s.content AS sonar
                FROM projects p
                JOIN LATERAL (
                    SELECT run_id FROM runs WHERE project_id = p.id
                    ORDER BY scanned_at DESC NULLS LAST, id DESC LIMIT 1
                ) lr ON TRUE
                JOIN project_files r ON r.project_id = p.id
                    AND r.run_id = lr.run_id AND r.filename = 'roadmap.json'
                JOIN project_files s ON s.project_id = p.id
                    AND s.run_id = lr.run_id AND s.filename = 'sonar_full_data.json'
                ORDER BY p.project_key
                """
            ).fetchall()
        return [(row["name"], row["roadmap"], row["sonar"]) for row in rows]
    except Exception as exc:  # noqa: BLE001 — ошибка БД важнее обучения
        raise RuntimeError(f"База данных недоступна: {exc}") from exc


def _examples_from_texts(name, roadmap_text, sonar_text):
    """Примеры одного проекта: (список примеров, запись источника, причина пропуска)."""
    try:
        roadmap = json.loads(roadmap_text)
        data = json.loads(sonar_text)
    except json.JSONDecodeError:
        return [], None, None
    items = roadmap.get("prioritization") or []
    # Только внешняя разметка (GigaChat/эксперт): свои прогнозы не подмешиваем.
    if not items or roadmap.get("source") not in ("gigachat", "expert"):
        reason = f"{name}: источник {roadmap.get('source')}" if items else None
        return [], None, reason
    rows = rows_from_data(data)
    if not rows:
        return [], None, None
    context = FeatureContext(data, rows)
    repo = _repo_name(name, data)
    project_examples = []
    for item in items:
        if not isinstance(item, dict):
            continue
        risk = _clamp_int(_num(item.get("technical_risk"), 0.0) or 5)
        business = _clamp_int(_num(item.get("business_criticality"), 0.0) or 5)
        level = str(item.get("level") or level_from_score(risk * business)).strip().lower()
        if level not in LEVEL_ORDER:
            level = level_from_score(risk * business)
        row = _find_issue(rows, item)
        if row is None:
            row = {
                "n": 0,
                "type": str(item.get("type") or "ISSUE"),
                "file": str(item.get("file") or ""),
                "line": item.get("line"),
                "severity": str(item.get("severity") or "UNKNOWN"),
                "message": str(item.get("message") or ""),
                "effort": item.get("effort") or "неизвестно",
                "source": item.get("source") or "sonarqube",
            }
        project_examples.append(
            {
                "project": name,
                "repo": repo,
                "features": context.features(row),
                "technical_risk": risk,
                "business_criticality": business,
                "level": level,
            }
        )
    source = {"project": name, "repo": repo, "examples": len(project_examples)} if project_examples else None
    return project_examples, source, None


def _labeled_texts(projects_dir):
    """Файлы разметки из <data>/ml/labeled/*.json (свежая разметка GigaChat/эксперта)."""
    labeled_dir = Path(projects_dir).parent / "ml" / "labeled"
    items = []
    for path in sorted(labeled_dir.glob("*.json")):
        try:
            bundle = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(bundle, dict):
            continue
        roadmap_text = json.dumps(
            {
                "source": bundle.get("source") or "gigachat",
                "prioritization": bundle.get("prioritization") or [],
            },
            ensure_ascii=False,
        )
        sonar_text = json.dumps(bundle.get("sonar") or {}, ensure_ascii=False)
        items.append((str(bundle.get("project") or path.stem), roadmap_text, sonar_text))
    return items


def collect_examples(projects_dir=PROJECTS_DIR):
    """Собирает размеченные примеры из выполненных проверок проектов."""
    examples = []
    sources = []
    skipped = []
    texts = list(_project_texts(projects_dir)) + _labeled_texts(projects_dir)
    for name, roadmap_text, sonar_text in texts:
        project_examples, source, reason = _examples_from_texts(name, roadmap_text, sonar_text)
        if project_examples:
            examples.extend(project_examples)
        if source:
            sources.append(source)
        if reason:
            skipped.append(reason)
    return examples, sources, skipped


def _softmax(logits):
    top = max(logits)
    exps = [math.exp(value - top) for value in logits]
    total = sum(exps) or 1.0
    return [value / total for value in exps]


def _classify(model, features):
    """Логиты -> вероятности классов (без scikit-learn)."""
    prep = model["preprocessing"]
    mean = prep["mean"]
    scale = prep["scale"]
    z = [
        (features.get(name, 0.0) - mean[index]) / scale[index]
        for index, name in enumerate(model.get("features") or FEATURES)
    ]
    logits = []
    for coef, intercept in zip(model["coef"], model["intercept"]):
        value = intercept
        for weight, x_value in zip(coef, z):
            value += weight * x_value
        logits.append(value)
    probabilities = _softmax(logits)
    classes = model["classes"]
    return {label: probability for label, probability in zip(classes, probabilities)}, z


def _predict_from_probs(model, probabilities):
    stats = model["class_stats"]
    risk_value = sum(probabilities[label] * stats[label]["technical_risk"] for label in probabilities)
    business_value = sum(
        probabilities[label] * stats[label]["business_criticality"] for label in probabilities
    )
    risk = _clamp_int(risk_value)
    business = _clamp_int(business_value)
    score = risk * business
    return risk, business, score, level_from_score(score)


def _disagreement(examples, model, probabilities_by_example):
    mismatches = 0
    for example, probabilities in zip(examples, probabilities_by_example):
        _, _, _, level = _predict_from_probs(model, probabilities)
        if level != example["level"]:
            mismatches += 1
    total = len(examples) or 1
    return mismatches / total * 100.0


def _fit(train_examples, train_levels):
    from sklearn.linear_model import LogisticRegression
    from sklearn.preprocessing import StandardScaler

    scaler = StandardScaler()
    x_values = [
        [float(example["features"].get(name, 0.0)) for name in FEATURES]
        for example in train_examples
    ]
    x_train = scaler.fit_transform(x_values)
    # C=5 выбрано по 4-кратной кросс-валидации: меньше штраф за веса
    # даёт лучшее совпадение с разметкой на маленькой выборке.
    classifier = LogisticRegression(max_iter=3000, C=5.0)
    classifier.fit(x_train, train_levels)
    classes = [str(label) for label in classifier.classes_]
    mean = [float(value) for value in scaler.mean_]
    scale = [float(value) if value not in (0.0, 0) else 1.0 for value in scaler.scale_]
    model = {
        "classes": classes,
        "preprocessing": {"mean": mean, "scale": scale},
        "coef": [[float(value) for value in row] for row in classifier.coef_],
        "intercept": [float(value) for value in classifier.intercept_],
    }
    return model


def _class_stats(train_examples, classes):
    stats = {}
    for label in classes:
        values = [example for example in train_examples if example["level"] == label]
        if not values:
            values = [example for example in train_examples if example["level"] == "medium"] or train_examples
        stats[label] = {
            "technical_risk": sum(item["technical_risk"] for item in values) / len(values),
            "business_criticality": sum(item["business_criticality"] for item in values) / len(values),
        }
    return stats


def train_from_projects(
    projects_dir=PROJECTS_DIR,
    output_path=MODEL_PATH,
    test_size=0.25,
    random_state=42,
    github_user=DEFAULT_GITHUB_USER,
    github_timeout=10,
):
    """Обучает мультиномиальную логистическую регрессию и сохраняет JSON."""
    try:
        from sklearn.model_selection import train_test_split
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "Не установлен scikit-learn. Выполните: pip install -r requirements.txt"
        ) from exc

    examples, sources, skipped = collect_examples(projects_dir)
    if len(examples) < 10:
        raise RuntimeError(
            f"Мало размеченных примеров: {len(examples)}. Нужны проверки с roadmap.json (GigaChat)."
        )

    indexes = list(range(len(examples)))
    train_idx, test_idx = train_test_split(
        indexes, test_size=test_size, random_state=random_state
    )
    train_examples = [examples[index] for index in train_idx]
    test_examples = [examples[index] for index in test_idx]

    holdout_model = _fit(train_examples, [item["level"] for item in train_examples])
    holdout_model["class_stats"] = _class_stats(train_examples, holdout_model["classes"])
    holdout_probs = [_classify(holdout_model, item["features"])[0] for item in test_examples]
    disagreement = _disagreement(test_examples, holdout_model, holdout_probs)

    final_model = _fit(examples, [item["level"] for item in examples])
    final_model["class_stats"] = _class_stats(examples, final_model["classes"])

    public_repos = []
    if github_user:
        public_repos = _github_public_repos(github_user, github_timeout)

    payload = {
        "version": 2,
        "algorithm": "LogisticRegression (multinomial)",
        "trained_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "target": "priority level (technical_risk × business_criticality)",
        "classes": final_model["classes"],
        "features": FEATURES,
        "preprocessing": final_model["preprocessing"],
        "coef": final_model["coef"],
        "intercept": final_model["intercept"],
        "class_stats": final_model["class_stats"],
        "metrics": {
            "samples": len(examples),
            "train_samples": len(train_idx),
            "test_samples": len(test_idx),
            "disagreement_percent": round(disagreement, 1),
            "agreement_percent": round(100.0 - disagreement, 1),
            "level_counts": dict(Counter(item["level"] for item in examples)),
        },
        "sources": sources,
        "skipped": skipped,
        "github_user": github_user,
        "github_public_repos": public_repos,
    }
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return payload


def _github_public_repos(user, timeout=10):
    """Список открытых репозиториев пользователя GitHub (для журнала обучения)."""
    try:
        import requests

        response = requests.get(
            f"https://api.github.com/users/{user}/repos",
            params={"per_page": 100, "type": "owner", "sort": "updated"},
            timeout=timeout,
            headers={"Accept": "application/vnd.github+json"},
        )
        response.raise_for_status()
        items = response.json()
        if isinstance(items, list):
            return [item.get("name") for item in items if item.get("name") and not item.get("private")]
    except Exception:  # noqa: BLE001 — список репозиториев не обязателен для обучения
        return []
    return []


def load_model(path=MODEL_PATH):
    path = Path(path)
    if not path.is_file():
        return None
    try:
        model = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(model, dict) or not model.get("coef") or not model.get("classes"):
        return None
    if not model.get("class_stats"):
        return None
    if "features" not in model:
        model["features"] = FEATURES
    return model


def model_summary(model):
    if not model:
        return None
    metrics = model.get("metrics") or {}
    return {
        "algorithm": model.get("algorithm", "LogisticRegression (multinomial)"),
        "trained_at": model.get("trained_at"),
        "samples": metrics.get("samples"),
        "disagreement_percent": metrics.get("disagreement_percent"),
        "agreement_percent": metrics.get("agreement_percent"),
        "sources": [item.get("repo") for item in (model.get("sources") or []) if item.get("repo")],
    }


def _top_factors(model, features, z_values, top_class, limit=2):
    """Признаки, которые сильнее всего поднимают вероятность выбранного класса."""
    classes = model["classes"]
    top_index = classes.index(top_class)
    other_indexes = [index for index in range(len(classes)) if index != top_index]
    contributions = []
    for feature_index, name in enumerate(model.get("features") or FEATURES):
        top_weight = model["coef"][top_index][feature_index]
        other_weight = (
            sum(model["coef"][index][feature_index] for index in other_indexes) / len(other_indexes)
            if other_indexes
            else 0.0
        )
        contribution = (top_weight - other_weight) * z_values[feature_index]
        if contribution > 0:
            contributions.append((contribution, name))
    contributions.sort(reverse=True)
    return [FEATURE_LABELS.get(name, name) for _, name in contributions[:limit]]


def predict_rows(model, data, rows=None):
    """Прогноз приоритета для всех проблем проекта."""
    if not model:
        return []
    rows = rows if rows is not None else rows_from_data(data)
    context = FeatureContext(data, rows)
    predictions = []
    for row in rows:
        features = context.features(row)
        probabilities, z_values = _classify(model, features)
        risk, business, score, level = _predict_from_probs(model, probabilities)
        top_class = max(probabilities, key=probabilities.get)
        confidence = probabilities.get(top_class, 0.0)
        factors = _top_factors(model, features, z_values, top_class)
        factor_text = ", ".join(factors) if factors else "остальные факторы"
        reason = (
            f"ML-модель (логистическая регрессия): уровень {level} "
            f"(уверенность {confidence:.0%}); риск {risk}/10, "
            f"бизнес-критичность {business}/10 — главные факторы: {factor_text}."
        )
        predictions.append(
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
                "level": level,
                "reason": reason,
                "confidence": round(confidence, 4),
                "model": "logistic_regression",
            }
        )
    predictions.sort(key=lambda item: item["score"], reverse=True)
    for index, item in enumerate(predictions, start=1):
        item["rank"] = index
    return predictions
