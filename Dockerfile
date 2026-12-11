ARG PYTHON_IMAGE=python:3.13-slim
FROM ${PYTHON_IMAGE}
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock && useradd -u 10004 -m jianwei
COPY pyproject.toml LICENSE NOTICE ./
COPY LICENSES ./LICENSES
COPY orchestrator ./orchestrator
RUN pip install --no-cache-dir --no-deps --no-build-isolation .
USER 10004:10004
CMD ["uvicorn","orchestrator.api:app","--host","0.0.0.0","--port","8080","--no-access-log","--proxy-headers","--forwarded-allow-ips=127.0.0.1"]
