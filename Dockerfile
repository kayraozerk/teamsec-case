# syntax=docker/dockerfile:1
# NEDEN multi-stage: the Rust toolchain (~1 GB) stays in the builder; the runtime image only
# carries the loan-normalizer binary + Python. One image runs bank, web and worker (plan K01).

# ---------- Stage 1: Rust builder ----------
FROM rust:1-slim AS rust-builder
WORKDIR /build
# Dependency layer first: manifests + a dummy main, so crates are cached across code edits.
COPY adapter/rust/loan-normalizer/Cargo.toml adapter/rust/loan-normalizer/Cargo.lock ./
RUN mkdir src && echo 'fn main() {}' > src/main.rs && cargo build --release --locked
COPY adapter/rust/loan-normalizer/src ./src
# touch: make sure cargo rebuilds the real main.rs instead of reusing the dummy artifact.
RUN touch src/main.rs && cargo build --release --locked

# ---------- Stage 2: Python runtime ----------
FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"
COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY . .
COPY --from=rust-builder /build/target/release/loan-normalizer /usr/local/bin/loan-normalizer
RUN useradd --create-home --uid 1000 app && mkdir -p /data/bank && chown -R app /data /app
USER app
EXPOSE 8000 8001
CMD ["gunicorn", "config.wsgi", "--bind", "0.0.0.0:8000", "--timeout", "300"]
