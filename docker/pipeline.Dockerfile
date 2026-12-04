# Источник sonar-scanner: готовый сканер из официального образа Docker Hub.
# Скачивание с binaries.sonarsource.com не работает (CloudFront отдаёт 403),
# поэтому берём файлы из уже собранного образа.
# Тег имеет вид <версия CLI-обёртки>_<версия sonar-scanner>: 11.1.1.1661_6.2.1.
FROM sonarsource/sonar-scanner-cli:11.1.1.1661_6.2.1 AS scanner

FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    SONAR_SCANNER_HOME=/opt/sonar-scanner \
    PATH=/opt/sonar-scanner/bin:$PATH

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        git \
        nodejs \
        openjdk-17-jre-headless \
    && rm -rf /var/lib/apt/lists/*

COPY --from=scanner /opt/sonar-scanner /opt/sonar-scanner

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py .
COPY api.py .

ENTRYPOINT ["python", "main.py"]
CMD ["--help"]
