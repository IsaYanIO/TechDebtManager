# Источник sonar-scanner: готовый сканер из официального образа Docker Hub.
# Скачивание с binaries.sonarsource.com не работает (CloudFront отдаёт 403),
# поэтому берём файлы из уже собранного образа.
# Тег имеет вид <версия CLI-обёртки>_<версия sonar-scanner>: 11.1.1.1661_6.2.1.
FROM sonarsource/sonar-scanner-cli:11.1.1.1661_6.2.1 AS scanner

# .NET SDK нужен для анализа C#/VB.NET: Roslyn-анализатор работает только
# через Scanner for MSBuild, обычный sonar-scanner эти файлы игнорирует.
FROM mcr.microsoft.com/dotnet/sdk:8.0 AS dotnet

FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    SONAR_SCANNER_HOME=/opt/sonar-scanner \
    SEMGREP_RULES_DIR=/opt/semgrep-rules \
    PATH=/opt/sonar-scanner/bin:/opt/dotnet-tools:$PATH \
    DOTNET_ROOT=/usr/share/dotnet \
    DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    DOTNET_NOLOGO=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        git \
        nodejs \
        openjdk-17-jre-headless \
        libicu72 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=scanner /opt/sonar-scanner /opt/sonar-scanner
COPY --from=dotnet /usr/share/dotnet /usr/share/dotnet

# Правила Semgrep кладём в образ на этапе сборки. При проверке Semgrep не
# скачивает ни инструмент, ни правила из сети: p/default покрывает основные
# языки, app-types.yml — мобильные, десктопные и веб-приложения.
RUN mkdir -p /opt/semgrep-rules \
    && curl -fsSL https://semgrep.dev/c/p/default -o /opt/semgrep-rules/default.yml \
    && test -s /opt/semgrep-rules/default.yml
COPY docker/semgrep/app-types.yml /opt/semgrep-rules/app-types.yml

# 11.3.0 — последняя версия Scanner for .NET, совместимая с SonarQube 9.9
# (12.x требует SonarQube 2025.1+).
RUN ln -s /usr/share/dotnet/dotnet /usr/local/bin/dotnet \
    && dotnet tool install --tool-path /opt/dotnet-tools dotnet-sonarscanner --version 10.4.1 \
    && dotnet tool list --tool-path /opt/dotnet-tools

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py .
COPY api.py .
COPY auth.py .
COPY priority_ml.py .
COPY db ./db

# Контейнер работает от непривилегированного пользователя: взлом процесса
# внутри контейнера не даёт прав root.
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/data /app/workspace \
    && chown -R appuser:appuser /app
USER appuser

ENTRYPOINT ["python", "main.py"]
CMD ["--help"]
