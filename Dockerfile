FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.17 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app

# Dependencies change rarely, so they get their own cached layer.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY README.md ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM python:3.13-slim
RUN useradd --system --no-create-home gateway
WORKDIR /app
COPY --from=build /app/.venv ./.venv
COPY catalog.yaml ./
ENV PATH="/app/.venv/bin:$PATH" GATEWAY_HOST=0.0.0.0
USER gateway
EXPOSE 8080
HEALTHCHECK --interval=5s --timeout=2s --start-period=10s \
  CMD ["python", "-c", "import urllib.request as r; r.urlopen('http://127.0.0.1:8080/readyz', timeout=1)"]
CMD ["gateway"]
