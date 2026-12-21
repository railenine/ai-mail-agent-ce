FROM python:3.11-slim AS panel

WORKDIR /app

COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY LICENSE THIRD_PARTY_NOTICES.md alembic.ini ./
COPY alembic/ alembic/
COPY src/__init__.py src/config.py src/main.py src/
COPY src/api/ src/api/
COPY src/db/ src/db/
COPY src/mail/ src/mail/
COPY design/ design/
COPY static/ static/
COPY deploy/hermes-mail/AGENTS.md deploy/hermes-mail/
COPY scripts/index_attachment_indicators.py scripts/

FROM panel AS test
COPY requirements-test.txt constraints-test.txt ./
RUN pip install --no-cache-dir -r requirements-test.txt && pip check
COPY pytest.ini Dockerfile docker-compose.yml ./
COPY scripts/bench_workspace_api.py scripts/smoke_compose.py scripts/setup_env.py scripts/
COPY deploy/hermes-mail/prepare.py deploy/hermes-mail/
COPY tests/ tests/
CMD ["python", "-m", "pytest", "-q", "tests"]

# Default for docker build and Compose. Never inherit the test environment.
FROM panel AS runtime

CMD ["python", "-m", "uvicorn", "src.main:app", "--no-proxy-headers", "--host", "0.0.0.0", "--port", "8000"]
