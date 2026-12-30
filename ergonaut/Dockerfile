# Build from the django-ergo repo root so Ergo is installed from source:
#   docker build -f ergonaut/Dockerfile .
ARG IMAGE_VERSION=python:3.12-slim

#
# Base Stage
FROM ${IMAGE_VERSION} AS base

ENV PATH=/app/.venv/bin:$PATH \
    LANG=C.UTF-8 \
    PYTHONUNBUFFERED=1

RUN mkdir /.cache && chmod -R 777 /.cache

RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq-dev \
    libjpeg-dev \
    libcurl4-openssl-dev \
    bash \
    libxml2-dev \
    libxslt-dev \
    curl \
    unzip \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir --upgrade pip setuptools uv

# Install Node.js for Vite build
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y nodejs \
    && rm -rf /var/lib/apt/lists/*

#
# Frontend Stage: depends only on ergonaut/frontend, so its layers stay cached
# while the Python code changes.
FROM base AS frontend

WORKDIR /app/packages/ergo-chat-ui
COPY packages/ergo-chat-ui/ /app/packages/ergo-chat-ui/
RUN npm ci && npm run build
WORKDIR /app/ergonaut/frontend
COPY ergonaut/frontend/package.json ergonaut/frontend/package-lock.json* /app/ergonaut/frontend/
RUN npm ci
COPY ergonaut/frontend/ /app/ergonaut/frontend/
RUN npm run build

#
# Dependencies Stage: the virtualenv with Ergonaut's pinned requirements. It
# changes only when requirements.freeze.txt does, so its layer stays cached
# while the code changes. Compilers live here, not in the release image.
FROM base AS deps

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    python3-dev \
    libffi-dev \
    libssl-dev \
    libcairo2-dev \
    pkg-config \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY ergonaut/requirements.freeze.txt /app/
RUN uv venv /app/.venv \
    && uv pip install --no-cache-dir -r requirements.freeze.txt

#
# Voice Bridge Dependencies Stage
# Realtime voice bridge environment: the same pinned packages, except the bridge's
# LiveKit agents need OpenAI SDK 3 (and newer redis/Pillow), which Ergo's own
# environment can't take. The voice-bridge Deployment runs
# /app/.voice-venv/bin/python -m ergonaut.realtime_voice_bridge start; nothing
# else uses it.
FROM deps AS voice-deps

COPY ergonaut/realtime-voice-requirements.txt /app/
RUN grep -vE '^(openai|redis|pillow)==' requirements.freeze.txt > /tmp/voice-base.txt \
    && uv venv /app/.voice-venv \
    && uv pip install --python /app/.voice-venv/bin/python --no-cache-dir \
        -r /tmp/voice-base.txt -r realtime-voice-requirements.txt

#
# Developer Stage
FROM base AS dev

ENV PYTHONPATH=/app:$PYTHONPATH \
    VIRTUAL_ENV=/venv

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    python3-dev \
    libpq-dev \
    libxml2-dev \
    libxslt-dev \
    libcurl4-openssl-dev \
    libssl-dev \
    libffi-dev \
    libcairo2-dev \
    pkg-config \
    curl \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir --upgrade pip setuptools uv

WORKDIR /app

RUN uv venv /venv
COPY ergonaut/requirements.freeze.txt /app/
RUN uv pip install --no-cache-dir -r requirements.freeze.txt

ENV PATH="/venv/bin:/usr/local/bin:${PATH}"

# Dev mounts the repo at /ergo and installs Ergo editable from it on start.
COPY ergonaut/ergonaut/ /app/ergonaut
COPY ergonaut/infra/ /app/infra

#
# Release Stage
FROM base AS release

# Agent shells can choose the base interpreter rather than /app/.venv.
# Keep its YAML parser on the same locked version used by the application.
COPY ergonaut/requirements.freeze.txt /tmp/ergonaut-requirements.txt
RUN /usr/local/bin/python3 -m pip install --no-cache-dir \
        "$(grep -i '^pyyaml==' /tmp/ergonaut-requirements.txt)" \
    && rm /tmp/ergonaut-requirements.txt

# ffmpeg supplies ffprobe for voice validation and supports agent video jobs.
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libfreetype6-dev \
    libjpeg62-turbo-dev \
    libpng-dev \
    && ffprobe -version >/dev/null \
    && rm -rf /var/lib/apt/lists/*

# Agent toolchain: bots shell out to git/ssh/gh, kubectl, the Claude Code and omp
# CLIs, and the Orca CLI.
ARG BW_CLI_VERSION=2026.11.2
ARG BW_CLI_LINUX_ZIP_SHA256=c03ed7f6612a39e9850b53db9154358e301679a162b06f31acd428be3fa6bd88
ARG ORCA_VERSION=1.4.180
ARG ORCA_LINUX_APPIMAGE_SHA256=af3b6e6a67fcc3cd034ca469ff8ee1d224b1a6e2df6215fd8452afd0fd8e92ab

# tini reaps the git/gh children bots leave behind; run Celery as `tini -- celery ...`
# when it is PID 1 (a container whose command is Celery itself).
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    tini \
    openssh-client \
    ca-certificates \
    gnupg \
    kubernetes-client \
    && mkdir -p -m 755 /etc/apt/keyrings \
    && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
        -o /etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
        > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

# Bitwarden CLI: pin and verify the standalone Linux x64 release.
RUN curl -fsSL \
        "https://github.com/bitwarden/clients/releases/download/cli-v${BW_CLI_VERSION}/bw-oss-linux-${BW_CLI_VERSION}.zip" \
        -o /tmp/bw.zip \
    && echo "${BW_CLI_LINUX_ZIP_SHA256}  /tmp/bw.zip" | sha256sum --check \
    && unzip -q /tmp/bw.zip bw -d /usr/local/bin \
    && chmod 0755 /usr/local/bin/bw \
    && rm /tmp/bw.zip \
    && bw --version

# omp runs on Bun. Codex runs OpenAI models on a ChatGPT login (transport: cli).
# Codex is pinned: its native binary ships as an optional dependency
# (@openai/codex-linux-x64) published minutes after the main package, and npm
# silently skips an optional dependency it can't resolve. A build in that gap
# baked a Codex that fails at startup, and the Docker cache kept it. Pinning
# keeps this layer reproducible; `codex --version` fails the build if the
# binary is missing. Bump CODEX_VERSION to upgrade.
ARG CODEX_VERSION=0.162.1
RUN npm install -g bun @anthropic-ai/claude-code "@openai/codex@${CODEX_VERSION}" \
        @oh-my-pi/pi-coding-agent \
    && npm cache clean --force \
    && codex --version

# Orca: pinned Linux AppImage, checksum verified before extraction. Extracted
# (no FUSE needed) and exposed through its bundled CLI. Libraries are the
# Electron runtime dependencies of the extracted app.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgtk-3-0 \
    libnss3 \
    libnspr4 \
    libatk1.0-0 \
    libatk-bridge2.0-0 \
    libatspi2.0-0 \
    libcups2 \
    libdrm2 \
    libgbm1 \
    libxkbcommon0 \
    libxcomposite1 \
    libxdamage1 \
    libxfixes3 \
    libxrandr2 \
    libpango-1.0-0 \
    libcairo2 \
    libasound2 \
    libpulse0 \
    libsndfile1 \
    xvfb \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL \
        "https://github.com/stablyai/orca/releases/download/v${ORCA_VERSION}/orca-linux.AppImage" \
        -o /tmp/orca.AppImage \
    && echo "${ORCA_LINUX_APPIMAGE_SHA256}  /tmp/orca.AppImage" | sha256sum --check \
    && chmod 0755 /tmp/orca.AppImage \
    && cd /tmp && ./orca.AppImage --appimage-extract >/dev/null \
    && mv /tmp/squashfs-root /opt/orca \
    && chmod -R a+rX /opt/orca \
    && rm -f /tmp/orca.AppImage \
    && ln -s /opt/orca/resources/bin/orca-ide /usr/local/bin/orca

# Everything below changes with the code, from least to most often, so a
# typical commit rebuilds only the last few small layers. Nothing here copies
# the virtualenv or the frontend's node_modules again.
WORKDIR /app
RUN mkdir -p /app/static/uploads && chmod 777 /app/static/uploads

COPY --from=deps /app/.venv /app/.venv
COPY --from=voice-deps /app/.voice-venv /app/.voice-venv
COPY --from=frontend /app/ergonaut/frontend/dist /app/frontend/dist

# Ergo, from this repo. Its dependencies are already in the virtualenv except
# the few Ergonaut doesn't pin, which this pulls in (pure Python wheels).
COPY pyproject.toml setup.py README.md HISTORY.md /ergo/
COPY src/ /ergo/src/
RUN uv pip install --no-cache-dir "/ergo[legacy,bots,browser,images,observability,telegram,prometheus]" \
    && uv pip install --python /app/.voice-venv/bin/python --no-cache-dir --no-deps /ergo \
    && rm -rf /ergo

COPY ergonaut/pyproject.toml ergonaut/README.md ergonaut/manage.py ergonaut/build_frontend.py ergonaut/build_backend.py /app/
COPY ergonaut/infra/ /app/infra
COPY ergonaut/ergonaut/ /app/ergonaut
# The pods run as uid 1000 with HOME=/home/dev; name that user so ssh, git and
# anything else that reads the home from /etc/passwd find /home/dev. A
# placeholder DATABASE_URL keeps collectstatic from starting embedded Postgres,
# which as root would add a `pgserver` user and take uid 1000.
RUN useradd --uid 1000 --user-group --home-dir /home/dev --no-create-home --shell /bin/bash dev
RUN uv pip install --no-cache-dir --no-deps -e . \
    && uv pip install --python /app/.voice-venv/bin/python --no-cache-dir --no-deps -e . \
    && DATABASE_URL=postgres://build@localhost/build python manage.py collectstatic --noinput \
    && DATABASE_URL=postgres://build@localhost/build DJANGO_SETTINGS_MODULE=ergonaut.settings.project /app/.voice-venv/bin/python -c "import django, httpx, openai, redis.asyncio; from livekit import api, rtc; from livekit.plugins import elevenlabs, silero; django.setup(); import ergonaut.realtime_voice_bridge, ergonaut.runtime_report; from django_ergo.conversation.attachments import openai_transcription"

# The django-ergo commit this image was built from; `ergonaut upgrade` compares
# it with the newest release. CI passes the pushed commit.
ARG ERGONAUT_VERSION=""
ENV ERGONAUT_VERSION=${ERGONAUT_VERSION}
LABEL org.opencontainers.image.revision=${ERGONAUT_VERSION}
# The same commit as a file no environment setting can override: each process
# reports it for deploy watches (ergonaut/runtime_report.py).
RUN printf '%s\n' "${ERGONAUT_VERSION}" > /app/BUILD_REVISION
