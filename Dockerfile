# syntax=docker/dockerfile:1
FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.12 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app

# Dependencies first (cached layer), then the project itself.
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --extra all --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --extra all --no-editable


FROM python:3.13-slim
LABEL org.opencontainers.image.source="https://github.com/sinanerdinc/opet" \
      org.opencontainers.image.description="Opet fuel prices: CLI, HTTP API and MCP server" \
      org.opencontainers.image.licenses="MIT"

RUN useradd --create-home --uid 1000 opet && mkdir /data && chown opet /data
COPY --from=build /app/.venv /app/.venv

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    OPET_HOST=0.0.0.0 \
    OPET_ARCHIVE_PATH=/data/archive.sqlite

USER opet
VOLUME ["/data"]
EXPOSE 8000 8001

ENTRYPOINT ["opet"]
CMD ["--help"]
