# syntax=docker/dockerfile:1

# ---------- Stage 1: Tailwind CSS build ----------
FROM node:20-alpine AS frontend
WORKDIR /build
COPY package.json ./
# Use npm ci when a lockfile is committed, fall back to npm install until one exists
RUN if [ -f package-lock.json ]; then npm ci; else npm install --no-audit --no-fund; fi
COPY tailwind.config.js ./
COPY src/ ./src/
# Templates + app code so the content globs in tailwind.config.js resolve
COPY app/ ./app/
RUN npx tailwindcss -i src/css/input.css -o /build/app/static/css/app.css --minify

# ---------- Stage 2: Runtime ----------
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# App code
COPY alembic.ini ./
COPY alembic/ ./alembic/
COPY app/ ./app/
# Static assets from the Tailwind build (baked in, no CDN dependency);
# copied after app/ so a gitignored local app/static/css/app.css can't clobber it
COPY --from=frontend /build/app/static/css/app.css /app/app/static/css/app.css
# Non-root user; /data holds keeper.db + photos/
RUN useradd -m -u 10001 keeper \
    && mkdir -p /data/photos \
    && chown -R keeper:keeper /data /app
USER keeper
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2).status==200 else 1)"
CMD ["sh", "-c", "python -m app.db_boot && uvicorn app.main:app --host 0.0.0.0 --port 8080"]
