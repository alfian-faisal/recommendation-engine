# syntax=docker/dockerfile:1
# Image "app": Python 3.12 + uv + DuckDB (+ ekstensi), user non-root.
# CLI Claude Code memakai binary bawaan extension VS Code (lihat infra/app/claude).
#
# Urutan layer = dari yang paling jarang berubah ke yang paling sering berubah,
# supaya rebuild hanya mengulang layer yang memang berubah.
FROM python:3.12-slim

ARG USERNAME=dev
ARG USER_UID=1000
ARG USER_GID=1000
# Versi dikunci supaya rebuild hari ini = rebuild besok
ARG UV_VERSION=0.10.4
# Harus sama dengan versi duckdb di pyproject.toml (dicek di langkah terakhir)
ARG DUCKDB_VERSION=2.0.1

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# --- 1) Paket OS (cache apt disimpan antar build) ------------------------------------
RUN rm -f /etc/apt/apt.conf.d/docker-clean
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update \
    && apt-get install -y --no-install-recommends git curl ca-certificates

# --- 2) User non-root (UID sama dengan user WSL -> file di /workspace tidak jadi milik root)
RUN groupadd --gid "${USER_GID}" "${USERNAME}" \
    && useradd --uid "${USER_UID}" --gid "${USER_GID}" --create-home --shell /bin/bash "${USERNAME}" \
    && mkdir -p /opt/venv /workspace "/home/${USERNAME}/.claude" \
    && chown "${USER_UID}:${USER_GID}" /opt/venv /workspace "/home/${USERNAME}/.claude"

# --- 3) uv dari PyPI (bukan ghcr.io, yang sering timeout di jaringan kantor) ----------
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --timeout 120 --retries 10 "uv==${UV_VERSION}"

USER ${USERNAME}

# venv di /opt/venv (di luar /workspace), supaya tidak tertutup bind mount dan tidak
# bentrok dengan .venv milik host (WSL).
ENV PATH="/home/${USERNAME}/.local/bin:/opt/venv/bin:${PATH}" \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_HTTP_TIMEOUT=120 \
    UV_HTTP_RETRIES=10 \
    PYTHONPATH=/workspace/src

WORKDIR /workspace

# --- 4) Ekstensi DuckDB dipasang saat build (bukan saat runtime) ---------------------
# httpfs (S3), aws (credential chain AWS), iceberg (+ avro, otomatis ikut saat LOAD).
# Dijalankan di env sementara dengan duckdb==DUCKDB_VERSION, SEBELUM uv sync, supaya layer
# ±150 MB ini tidak diunduh ulang setiap kali uv.lock berubah.
RUN --mount=type=cache,target=/home/${USERNAME}/.cache/uv,uid=${USER_UID},gid=${USER_GID} \
    uv run --no-project --with "duckdb==${DUCKDB_VERSION}" python -c "import duckdb; \
c = duckdb.connect(); [c.install_extension(e) for e in ('httpfs', 'aws', 'iceberg')]; \
c.load_extension('iceberg')"

# --- 5) Dependency Python dari uv.lock (versi + hash dikunci) ------------------------
# Hanya pyproject.toml + uv.lock yang di-copy: layer ini ter-cache selama lock tidak berubah.
COPY --chown=${USER_UID}:${USER_GID} pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/home/${USERNAME}/.cache/uv,uid=${USER_UID},gid=${USER_GID} \
    uv sync --frozen --no-install-project

# --- 6) Verifikasi: versi duckdb di lock = DUCKDB_VERSION, ekstensi bisa di-LOAD offline
RUN python -c "import duckdb, sys; \
v = duckdb.__version__; \
sys.exit(f'duckdb {v} != DUCKDB_VERSION ${DUCKDB_VERSION}: samakan ARG di Dockerfile') if v != '${DUCKDB_VERSION}' else None; \
c = duckdb.connect(config={'autoinstall_known_extensions': False}); \
[c.load_extension(e) for e in ('httpfs', 'aws', 'avro', 'iceberg')]; \
print('duckdb', v, 'ekstensi OK')"

# --- 7) Wrapper CLI Claude Code ------------------------------------------------------
# Tidak memasang salinan CLI sendiri (±400 MB, ±11 menit download): wrapper menjalankan
# binary yang sudah dibawa extension VS Code, jadi versi CLI = versi extension.
COPY --chmod=755 infra/app/claude /usr/local/bin/claude
