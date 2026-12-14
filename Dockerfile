ARG PYTHON_IMAGE=python:3.13-slim
FROM node:24.14.0-alpine AS frontend
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM ${PYTHON_IMAGE}
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fonts-noto-cjk && rm -rf /var/lib/apt/lists/*
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock && useradd -u 10004 -m jianwei
COPY pyproject.toml LICENSE NOTICE ./
COPY LICENSES ./LICENSES
COPY orchestrator ./orchestrator
COPY --from=frontend /frontend/dist/ ./orchestrator/static/
USER 10004:10004
CMD ["uvicorn","orchestrator.api:app","--host","0.0.0.0","--port","8080","--no-access-log","--proxy-headers"]
