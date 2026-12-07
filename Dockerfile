# The official tunnel client is a static Linux binary (amd64/arm64).
FROM ghcr.io/openai/tunnel-client:v0.0.22 AS tunnel
FROM docker.io/library/python:3.14-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/tmp
WORKDIR /app

COPY --from=tunnel /usr/bin/tunnel-client /usr/local/bin/tunnel-client
COPY --from=tunnel /usr/bin/cloudflared /usr/local/bin/cloudflared
COPY requirements-tested.txt pyproject.toml ./
COPY src/ ./src/
RUN python -m pip install -r requirements-tested.txt \
    && python -m pip install --no-deps . \
    && python -m pip check \
    && install -d -m 0700 -o 10001 -g 10001 /var/lib/imap-mcp

USER 10001:10001
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/readyz', timeout=3).close()"]
ENTRYPOINT ["python", "-m", "imap_mcp.runtime"]
CMD ["run", "--mcp.command", "python -m imap_mcp.server", "--health.listen-addr", "127.0.0.1:8080", "--log.level", "warn", "--log.format", "json"]

FROM runtime AS test
COPY tests/ ./tests/
COPY install.sh compose.yaml Dockerfile ./
ENTRYPOINT ["python", "-m", "pytest"]
CMD ["-q", "-p", "no:cacheprovider"]
