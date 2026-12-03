FROM python:3.12-slim

# git & curl berguna di dalam devcontainer (Claude Code juga sering memakai git)
RUN apt-get update \
    && apt-get install -y --no-install-recommends git curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Claude Code CLI (installer native, tidak butuh Node.js).
# Dipasang di sini, bukan lewat "features" devcontainer, supaya membuka container
# tidak perlu download dari ghcr.io setiap kali (lambat/timeout di jaringan kantor).
RUN curl -fsSL https://claude.ai/install.sh | bash
ENV PATH="/root/.local/bin:${PATH}"

WORKDIR /workspace

# Install dependency dulu (layer ini di-cache, jadi rebuild cepat kalau cuma kode yang berubah)
COPY requirements.txt .
# - timeout & retries dinaikkan karena jaringan lambat (default pip: timeout 15 detik)
# - cache mount: file yang sudah ter-download disimpan, jadi kalau build gagal
#   lalu diulang, tidak download dari nol lagi
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --timeout 120 --retries 10 -r requirements.txt
