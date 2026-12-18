# --- Build stage: compile C extensions, then discard compilers and headers ---
FROM python:3.12-slim-bookworm AS build

RUN apt-get update --yes --quiet && \
    apt-get install --yes --quiet --no-install-recommends \
        build-essential \
        libpq-dev \
        libjpeg62-turbo-dev \
        zlib1g-dev \
        libwebp-dev \
        curl \
        ca-certificates \
        gnupg \
    && rm -rf /var/lib/apt/lists/*

# LibreOffice for Word (.docx) uploads (docs/ops/libreoffice.md): upstream
# TDF build, pinned. Bumping it changes these three lines (and LO_SERIES and
# the /opt path below when the series moves on). Only the Writer set is
# unpacked: no Calc/Impress/Base, no Java or Python script providers.
ARG LO_VERSION=26.8.3.1
ARG LO_SERIES=26.8
ARG LO_SHA256=e7cd3538e85818ff9dd9bb65386769fde927011242aace5a144989f4000dcabf
ARG LO_KEY=C2839ECAD9408FBE9531C3E9F434A1EFAFEEAEA3
COPY docker/libreoffice-build-key.asc /tmp/lo-key.asc
RUN set -eu; \
    cd /tmp; \
    url="https://downloadarchive.documentfoundation.org/libreoffice/old/${LO_VERSION}/deb/x86_64/LibreOffice_${LO_VERSION}_Linux_x86-64_deb.tar.gz"; \
    curl -fsSL --retry 3 -o lo.tar.gz "$url"; \
    curl -fsSL --retry 3 -o lo.tar.gz.asc "$url.asc"; \
    echo "${LO_SHA256}  lo.tar.gz" | sha256sum -c -; \
    export GNUPGHOME="$(mktemp -d)"; \
    gpg --batch --quiet --import lo-key.asc; \
    gpg --batch --with-colons --list-keys | grep -q "^fpr:::::::::${LO_KEY}:"; \
    gpg --batch --verify lo.tar.gz.asc lo.tar.gz; \
    tar -xzf lo.tar.gz; \
    mkdir /lo-root; \
    for pkg in \
        "libreoffice${LO_SERIES}" "libreoffice${LO_SERIES}-ure" \
        "libobasis${LO_SERIES}-core" "libobasis${LO_SERIES}-writer" \
        "libobasis${LO_SERIES}-math" "libobasis${LO_SERIES}-graphicfilter" \
        "libobasis${LO_SERIES}-ooofonts" "libobasis${LO_SERIES}-en-us" \
        "libreoffice${LO_SERIES}-en-us" "libreoffice${LO_SERIES}-writer" \
        "libreoffice${LO_SERIES}-math"; do \
        dpkg-deb -x LibreOffice_${LO_VERSION}_Linux_x86-64_deb/DEBS/${pkg}_${LO_VERSION}-1_amd64.deb /lo-root; \
    done; \
    test -x "/lo-root/opt/libreoffice${LO_SERIES}/program/soffice.bin"; \
    rm -rf "$GNUPGHOME" lo.tar.gz lo.tar.gz.asc LibreOffice_* lo-key.asc

# Install the application server and project requirements.
COPY requirements.txt /
RUN pip install --no-cache-dir "gunicorn==22.0.0" -r /requirements.txt

# --- Runtime stage: only what the app needs to serve requests ---
FROM python:3.12-slim-bookworm

# Add user that will be used in the container.
RUN useradd appuser

# Port used by this container to serve HTTP.
EXPOSE 8000

# Set environment variables.
# 1. Force Python stdout and stderr streams to be unbuffered.
# 2. Set PORT variable that is used by Gunicorn. This should match "EXPOSE"
#    command.
ENV PYTHONUNBUFFERED=1 \
    PORT=8000 \
    HOME=/tmp \
    TMPDIR=/tmp \
    PLAYWRIGHT_BROWSERS_PATH=/usr/local/share/ms-playwright

# Runtime system libraries (not headers or compilers).
RUN apt-get update --yes --quiet && \
    apt-get install --yes --quiet --no-install-recommends \
        libgl1 \
        libglib2.0-0 \
        poppler-utils \
        libpango-1.0-0 \
        libpangoft2-1.0-0 \
        libnss3 \
        libnspr4 \
        libcups2 \
        libdbus-1-3 \
        libcairo2 \
        libx11-6 \
        libxext6 \
        libxrender1 \
        libxinerama1 \
        libxrandr2 \
        libsm6 \
        libice6 \
        libfontconfig1 \
        libfreetype6 \
    && rm -rf /var/lib/apt/lists/*

# Copy the installed Python environment from the build stage.
COPY --from=build /usr/local/lib/python3.12/site-packages/ /usr/local/lib/python3.12/site-packages/
COPY --from=build /usr/local/bin/ /usr/local/bin/

# Install headless Chromium (used by assignments/pdf_renderer.py to typeset
# math in downloaded assignment PDFs) plus its OS-level dependencies.
# --with-deps auto-detects this image's OS (Debian bookworm) and installs
# exactly the apt packages Chromium needs, rather than hand-maintaining a
# fragile list here. Must run as root (before "USER appuser" below), and
# PLAYWRIGHT_BROWSERS_PATH (set above) points it at a fixed, non-/tmp
# location so the browser persists in the image and stays readable by the
# non-root "appuser" user that actually serves requests.
RUN playwright install --with-deps chromium && \
    chmod -R o+rX /usr/local/share/ms-playwright

# LibreOffice (Word uploads), root-owned and read-only. The build fails if a
# library it needs is missing, if it isn't the pinned version, or if a .docx
# doesn't convert.
COPY --from=build /lo-root/opt/libreoffice26.8 /opt/libreoffice26.8
COPY docker/libreoffice_smoke.py /tmp/libreoffice_smoke.py
RUN set -eu; \
    if ldd /opt/libreoffice26.8/program/soffice.bin /opt/libreoffice26.8/program/libmergedlo.so | grep "not found"; then exit 1; fi; \
    /opt/libreoffice26.8/program/soffice --version | grep -F "26.8.3"; \
    python -I /tmp/libreoffice_smoke.py /opt/libreoffice26.8/program/soffice; \
    rm -f /tmp/libreoffice_smoke.py

# Use /app folder as a directory where the source code is stored.
WORKDIR /app

# Copy the source code of the project into the container. The code stays
# owned by root, so the app user can't change it (Word uploads plan §5.6);
# it is compiled here because the app user can't write __pycache__ later.
# Only the folders written at runtime belong to "appuser": the
# collectstatic target, media uploads and tiktoken's cache.
COPY . .
RUN python -m compileall -q -j0 -x '/(\.git|node_modules)/' /app && \
    mkdir -p /app/staticfiles /app/media && \
    chown -R appuser:appuser /app/staticfiles /app/media /app/ai_processor/tiktoken_cache

# Use user "appuser" to run the build commands below and the server itself.
USER appuser

# Runtime command that executes when "docker run" is called, it does the
# following:
#   1. Collect static files (H-271). Not at build time: settings.py needs
#      SECRET_KEY, Stripe, Cloudinary and Redis values at import, and those
#      are not passed into the image build. set -e stops the start if it fails.
#   2. Start the application server with exec, so gunicorn is PID 1 and no
#      shell is left holding the environment (Word uploads plan §5.5).
#      gunicorn reads ./gunicorn.conf.py (it makes the master non-dumpable).
# WARNING:
#   Migrating database at the same time as starting the server IS NOT THE BEST
#   PRACTICE. The database should be migrated manually or using the release
#   phase facilities of your hosting platform.
# NOTE: --timeout 100 is mirrored by WEBHOOK_REQUEST_HARD_TIMEOUT_SECONDS in
# billing/webhooks.py, which derives STRIPE_EVENT_CLAIM_STALE_AFTER from it —
# the point at which a still-running Stripe webhook claim is treated as
# abandoned by a killed worker and may be stolen by another delivery. If you
# raise the timeout here, raise that constant too, or a slow-but-alive request
# can have its claim stolen and run concurrently with the thief (which can
# duplicate non-refundable Stripe side effects).
# WEB_CONCURRENCY and GUNICORN_THREADS override the worker and thread counts
# without a rebuild; unset, they default to 9 and 4.
CMD set -xe; python manage.py collectstatic --noinput; exec gunicorn AutoGrader.wsgi:application --bind 0.0.0.0:${PORT} --timeout 100 --workers ${WEB_CONCURRENCY:-9} --threads ${GUNICORN_THREADS:-4} --max-requests 1000 --worker-class gthread --keep-alive 5 --max-requests-jitter 200
