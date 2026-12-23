# Build the SPA separately so the API image can serve one self-contained release.
FROM node:22-alpine AS frontend-build

WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Compose runs the API on CPU. Keep CUDA dependencies out of this image.
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --timeout 90 torch==2.8.0 --index-url https://download.pytorch.org/whl/cpu
COPY backend/requirements-prod.txt ./requirements.txt
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --timeout 90 -r requirements.txt && pip check

COPY backend/app ./app
COPY backend/seeds ./seeds
COPY --from=frontend-build /build/frontend/dist ./frontend/dist

RUN useradd --create-home --shell /usr/sbin/nologin roleradar \
    && mkdir -p /app/storage/uploads /app/storage/generated \
    && chown -R roleradar:roleradar /app
USER roleradar

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health/live', timeout=3)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
