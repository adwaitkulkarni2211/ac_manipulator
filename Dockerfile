FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080

RUN groupadd --system app && useradd --system --gid app --home-dir /app --shell /sbin/nologin app

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY ac_controller ./ac_controller
COPY config.toml ./config.toml

RUN chown -R app:app /app

USER app

EXPOSE 8080

CMD ["sh", "-c", "exec uvicorn ac_controller.server:app --host 0.0.0.0 --port ${PORT:-8080}"]
