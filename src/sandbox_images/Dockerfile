# Build for linux/amd64. Only the three lock files and trusted runners enter the context.
FROM python:3.12.10-slim-bookworm@sha256:fd95fa221297a88e1cf49c55ec1828edd7c5a428187e67b5d1805692d11588db AS common
WORKDIR /opt/issue-agent
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
COPY general.lock ./
RUN python -I -B -m pip --isolated --disable-pip-version-check install --no-cache-dir \
        --require-hashes --only-binary=:all: --no-deps -r general.lock && python -I -B -m pip check

FROM common AS general
# Slim omits stdlib bytecode. Cache only the fixed interpreter's standard
# library here. Workers still start isolated with -I -B and no writable cache.
RUN python -I -m compileall -q -x '/site-packages/' /usr/local/lib/python3.12
COPY probe.py ./
COPY __init__.py runner.py worker.py redaction.py scope.py discover_worker.py discovery.py rules.py adapters.py ./_issue_agent_runtime/
COPY templates/__init__.py templates/csv_row.py templates/pagination.py ./_issue_agent_runtime/templates/
WORKDIR /workspace
USER 65532:65532
LABEL io.issue-agent.role="general"
ENTRYPOINT ["/usr/local/bin/python", "-I", "-B", "-u", "/opt/issue-agent/_issue_agent_runtime/runner.py"]

FROM general AS data
USER 0
COPY data.lock /opt/issue-agent/
RUN python -I -B -m pip --isolated --disable-pip-version-check install --no-cache-dir \
        --require-hashes --only-binary=:all: --no-deps -r /opt/issue-agent/data.lock && python -I -B -m pip check
USER 65532:65532
LABEL io.issue-agent.role="data"

FROM general AS web
USER 0
COPY web.lock /opt/issue-agent/
RUN python -I -B -m pip --isolated --disable-pip-version-check install --no-cache-dir \
        --require-hashes --only-binary=:all: --no-deps -r /opt/issue-agent/web.lock && python -I -B -m pip check
USER 65532:65532
LABEL io.issue-agent.role="web"
