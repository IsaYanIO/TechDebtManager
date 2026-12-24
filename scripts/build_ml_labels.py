#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Собирает свежую разметку GigaChat для ML-модели приоритизации.

Берёт последнюю проверку каждого проекта из PostgreSQL, просит GigaChat
оценить каждую проблему (риск и бизнес-критичность) и сохраняет файлы
в data/ml/labeled/<проект>.json. Затем запустите: python main.py train-priority

Запуск в Docker (из корня проекта, Git Bash):
  docker compose run --rm --no-deps --entrypoint python \
    -v "$(pwd -W)/scripts:/app/scripts:ro" pipeline scripts/build_ml_labels.py
"""

import json
import os
import re
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))


def load_env(path=BASE_DIR / ".env"):
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


def label_prompt(project_key, data):
    from main import issue_rows

    metrics = {m.get("key"): m.get("value") for m in (data.get("metrics") or []) if isinstance(m, dict)}
    repo = data.get("repo_metrics") if isinstance(data.get("repo_metrics"), dict) else {}
    lines = []
    for row in issue_rows(data):
        line_no = row["line"] if row["line"] is not None else "?"
        lines.append(
            f"#{row['n']} [{row['severity']}] {row['type']} {row['file']}:{line_no} — "
            f"{row['message']} (правило: {row['rule']}, трудозатраты: {row['effort']}, источник: {row['source']})"
        )
    return f"""Ты — техлид. Оцени приоритет каждой проблемы технического долга проекта «{project_key}».

Контекст проекта:
- строк кода: {metrics.get('ncloc', 'нет данных')};
- багов: {metrics.get('bugs', 'нет данных')}, уязвимостей: {metrics.get('vulnerabilities', 'нет данных')};
- покрытие тестами: {metrics.get('coverage', 'нет данных')} %, дублирование: {metrics.get('duplicated_lines_density', 'нет данных')} %;
- коммиты за 90 дней: {repo.get('commits_last_90_days', 'нет данных')}, активные авторы: {repo.get('active_authors_last_90_days', 'нет данных')}, открытые issues: {repo.get('open_issues', 'нет данных')}.

Проблемы:
{chr(10).join(lines)}

Для каждой проблемы дай:
- technical_risk — технический риск от 1 до 10 (severity, тип, влияние на надёжность и безопасность, трудозатраты);
- business_criticality — бизнес-критичность от 1 до 10 (важность файла, активность проекта, риск для пользователей);
- score = technical_risk * business_criticality;
- level: score >= 70 — critical, 45–69 — high, 25–44 — medium, меньше 25 — low;
- reason — короткое пояснение.

Ответ строго JSON без markdown:
{{"prioritization": [{{"n": <номер>, "technical_risk": <1-10>, "business_criticality": <1-10>, "score": <число>, "level": "critical|high|medium|low", "reason": "<почему>"}}]}}
Оцени все проблемы из списка, номера n не меняй."""


def main():
    load_env()
    import auth
    import main as pipeline
    import priority_ml

    credentials = os.environ.get("GIGACHAT_CREDENTIALS", "").strip()
    if not credentials:
        raise SystemExit("Нет GIGACHAT_CREDENTIALS в окружении или .env")
    model = os.environ.get("GIGACHAT_MODEL", "").strip() or pipeline.DEFAULT_GIGACHAT_MODEL

    with auth.connect() as db:
        rows = db.execute(
            """
            SELECT DISTINCT ON (p.id) p.project_key AS name, f.content AS sonar
            FROM projects p
            JOIN runs r ON r.project_id = p.id
            JOIN project_files f ON f.project_id = p.id
                AND f.run_id = r.run_id AND f.filename = 'sonar_full_data.json'
            ORDER BY p.id, r.scanned_at DESC NULLS LAST, r.id DESC
            """
        ).fetchall()

    out_dir = priority_ml.LABELED_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    total = 0
    for row in rows:
        name = row["name"]
        try:
            data = json.loads(row["sonar"])
        except (TypeError, json.JSONDecodeError):
            continue
        if not (data.get("issues") or []):
            print(f"⏭  {name}: проблем нет")
            continue
        print(f"🤖 {name}: размечиваю {len(data.get('issues') or [])} проблем...", flush=True)
        try:
            answer = pipeline.ask_gigachat(label_prompt(name, data), credentials, model)
            parsed = pipeline.extract_json_object(answer)
        except Exception as exc:  # noqa: BLE001
            print(f"❌ {name}: GigaChat недоступен — {exc}")
            continue
        if not parsed or not parsed.get("prioritization"):
            print(f"❌ {name}: GigaChat вернул не JSON с prioritization")
            continue
        items = pipeline.normalize_prioritization(parsed, data)
        safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)
        payload = {
            "project": name,
            "source": "gigachat",
            "labeled_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "model": model,
            "prioritization": items,
            "sonar": data,
        }
        (out_dir / f"{safe_name}.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        total += len(items)
        print(f"✅ {name}: сохранено {len(items)} оценок → {out_dir / (safe_name + '.json')}", flush=True)
    print(f"Готово: всего оценок {total}")


if __name__ == "__main__":
    main()
