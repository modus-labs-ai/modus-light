FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MODUS_DB_PATH=/data/kernel.db \
    MODUS_SPEND_CAP_TOKENS=50000

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src

RUN pip install --no-cache-dir . && mkdir -p /data

VOLUME ["/data"]
EXPOSE 8787

ENTRYPOINT ["modus-light"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8787", "--db", "/data/kernel.db", "--upstream", "mock"]
