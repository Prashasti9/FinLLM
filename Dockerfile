# One image for every FinLLM service (API, dashboard, Dagster, MLflow).
# The project folder is mounted at runtime at the SAME absolute path as on the Mac, because MLflow
# stores absolute paths to model files; the image only holds Python and the libraries.
FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml /tmp/pyproject.toml
RUN python -c "import tomllib; d = tomllib.load(open('/tmp/pyproject.toml', 'rb'))['project']; \
print('\n'.join(d['dependencies']))" > /tmp/requirements.txt \
    && pip install --no-cache-dir -r /tmp/requirements.txt

ENV PYTHONUNBUFFERED=1 \
    FINLLM_SQLITE_WAL=0 \
    FINLLM_API_HOST=0.0.0.0
