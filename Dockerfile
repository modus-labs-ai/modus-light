FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MODUS_DB_PATH=/data/kernel.db \
    MODUS_SPEND_CAP_TOKENS=50000

RUN groupadd --system modus && useradd --system --gid modus --create-home modus

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src

RUN pip install --no-cache-dir . && mkdir -p /data && chown -R modus:modus /data /app

USER modus
VOLUME ["/data"]
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/health', timeout=3)" || exit 1

ENTRYPOINT ["modus-light"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8787", "--db", "/data/kernel.db", "--upstream", "mock", "--strict-auth"]
