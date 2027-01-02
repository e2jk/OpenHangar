# ── Vendor assets stage ────────────────────────────────────────────────────────
# Runs npm ci against the lock file (integrity-verified by npm), then uses
# scripts/install_vendor_assets.py to copy the needed files into /tmp/vendor/.
# No node, npm, or node_modules survive into the runtime image.
# Layer order: npm ci is cached independently of script changes.
FROM node:26-alpine@sha256:5f34ae846dc28d3666d2929d94301a3cf79ca946c36f467525ee869dfb171e33 AS vendor
WORKDIR /tmp/vendor-build
COPY requirements/package.json requirements/package-lock.json ./
# hadolint ignore=DL3018
RUN apk add --no-cache python3 && npm ci --ignore-scripts
COPY scripts/install_vendor_assets.py ./
RUN python3 install_vendor_assets.py \
        --copy-only \
        --requirements-dir /tmp/vendor-build \
        --output-dir /tmp/vendor


# ── Builder stage ─────────────────────────────────────────────────────────────
# All runtime dependencies ship as pre-built musllinux wheels (verified against
# every C-extension dependency at review time — cryptography, Pillow, bcrypt,
# argon2-cffi-bindings, cffi, greenlet, markupsafe, psycopg-binary, SQLAlchemy,
# wrapt), so no compiler or system headers are needed here.
FROM python:3.15-alpine3.25@sha256:13776e2caf0d34b5e76aedb7cec8682d4912b694e2cfda15ec7391124c1d211b AS builder

COPY requirements/pip-bootstrap.txt /tmp/pip-bootstrap.txt
COPY requirements/runtime.txt /tmp/requirements.txt

# Upgrade pip before it's used to install anything else: the base image
# ships pip 26.1.1, vulnerable to a console_scripts/gui_scripts path-traversal
# issue (fixed in 26.1.2) that's exploitable during package installation
# itself. Stripping pip from the final image (below) doesn't help with that —
# it's this install step that needs to run on a patched version.
# Hash-pinned via requirements/pip-bootstrap.txt (not an inline version,
# floor or otherwise) so this satisfies OpenSSF Scorecard's
# Pinned-Dependencies check *and* stays current: that file matches Renovate's
# "requirements/*.txt" pattern, so Renovate bumps it automatically under the
# same 14-day minimumReleaseAge + automerge policy as every other dependency
# here — no need to hand-edit a version string buried in this Dockerfile.
# --no-compile: skip .pyc generation (~23 MB). The venv is root-owned and
# read-only to appuser at runtime, so nothing would ever regenerate them —
# each gunicorn worker just re-parses sources once at boot instead.
# --require-hashes fails loudly (not silently falls back to a source build)
# if a musllinux wheel is ever missing for a pinned version/arch — treat
# that as a blocker, not something to fix with an in-image compiler.
RUN python -m venv /venv && \
    /venv/bin/pip install --no-cache-dir --no-compile --require-hashes -r /tmp/pip-bootstrap.txt && \
    /venv/bin/pip install --no-cache-dir --no-compile --require-hashes -r /tmp/requirements.txt

# Babel ships CLDR locale data for every locale on Earth (~30 MB); the app
# serves en, fr, nl, sv, de, es. Keep root.dat + those locales (including regional
# variants such as fr_BE/nl_BE that a browser may send). Must list every
# SUPPORTED_LOCALES entry: tests/test_language_support.py checks it.
RUN find /venv/lib/python*/site-packages/babel/locale-data/ -name '*.dat' \
        ! -name 'root.dat' ! -name 'en.dat' ! -name 'en_*.dat' \
        ! -name 'fr.dat' ! -name 'fr_*.dat' \
        ! -name 'nl.dat' ! -name 'nl_*.dat' \
        ! -name 'sv.dat' ! -name 'sv_*.dat' \
        ! -name 'de.dat' ! -name 'de_*.dat' \
        ! -name 'es.dat' ! -name 'es_*.dat' \
        -delete

# The runtime never installs packages — drop pip (and friends) from the venv.
# `pip uninstall` alone can leave the *-dist-info/METADATA behind (which is
# all vulnerability scanners key off), so also remove the package/dist-info
# directories explicitly — this is what actually clears CVE alerts against
# a pip version we don't ship.
RUN /venv/bin/pip uninstall -y pip setuptools wheel && \
    rm -rf /venv/lib/python*/site-packages/pip \
           /venv/lib/python*/site-packages/pip-*.dist-info \
           /venv/lib/python*/site-packages/setuptools \
           /venv/lib/python*/site-packages/setuptools-*.dist-info \
           /venv/lib/python*/site-packages/wheel \
           /venv/lib/python*/site-packages/wheel-*.dist-info


# ── Runtime stage ─────────────────────────────────────────────────────────────
# Lean image: only runtime OS packages + the pre-built venv from the builder.
# Alpine rootfs (~7 MB) instead of Debian trixie-slim (~81 MB), and
# postgresql19-client is ~4 MB and pulls no Perl — superseding the old
# Debian-specific multi-stage dance (a separate pgclient stage existed
# purely to avoid postgresql-client-18's ~50 MB Perl dependency via
# postgresql-client-common; apk's package has no such dependency, so that
# whole stage is gone).
FROM python:3.15-alpine3.25@sha256:13776e2caf0d34b5e76aedb7cec8682d4912b694e2cfda15ec7391124c1d211b

ARG VERSION=development
LABEL org.opencontainers.image.version=${VERSION}
LABEL org.opencontainers.image.description="OpenHangar — aircraft ops manager and logbook for owner-operators and clubs, self-hosted and open-source"
ENV OPENHANGAR_VERSION=${VERSION}

ENV PYTHONUNBUFFERED=1
ENV PATH="/venv/bin:$PATH"
# Fontconfig (WeasyPrint's PDFs) keeps its font cache under XDG_CACHE_HOME.
# The reference setups run the container read-only with only /tmp writable;
# without this, every PDF logs "Fontconfig error: No writable cache
# directories" and rescans the fonts.
ENV XDG_CACHE_HOME=/tmp/.cache

# The python:3.14-alpine base image ships its own pip/setuptools/wheel in the
# system site-packages (separate from the app's /venv, which already has
# these stripped in the builder stage above). Nothing in this image ever
# invokes pip at runtime, so drop it here too — same reasoning as the venv
# cleanup: this is what actually clears pip CVE alerts, not just hides them.
# ensurepip/ bundles pip's own wheel (pointless — pip is stripped above) and
# pydoc_data/ backs the `pydoc` CLI/`help()` builtin, neither used here.
# Note: these all originate in the base image's own layers, so deleting them
# here doesn't reduce the exported image size (a later layer's whiteout
# doesn't reclaim bytes an earlier layer already wrote); it's still worth
# doing to keep unused, potentially CVE-flagged files (a stale bundled pip
# wheel) out of scans. Unlike the old Debian stage, no dpkg doc/man
# path-exclude config is needed here — apk installs no man/doc pages by
# default, so there's nothing to exclude.
RUN rm -rf /usr/local/lib/python*/site-packages/pip \
           /usr/local/lib/python*/site-packages/pip-*.dist-info \
           /usr/local/lib/python*/site-packages/setuptools \
           /usr/local/lib/python*/site-packages/setuptools-*.dist-info \
           /usr/local/lib/python*/site-packages/wheel \
           /usr/local/lib/python*/site-packages/wheel-*.dist-info \
           /usr/local/bin/pip3 /usr/local/bin/pip3.* /usr/local/bin/pip \
           /usr/local/lib/python*/ensurepip \
           /usr/local/lib/python*/pydoc_data

# postgresql19-client: pg_dump (backups) + psql (restores). One major version
# ahead of, or equal to, the postgres server image in the compose stack: a
# newer pg_dump backs up an older server, an older one refuses a newer server
# (#845), so the client moves first on a PostgreSQL major upgrade.
# libpq: shared library those two binaries need (postgresql19-client already
#   depends on it, but pinning it explicitly documents the requirement and
#   survives a future postgresql19-client dependency change).
# tzdata: Alpine's musl libc ships no IANA timezone database by default —
#   Python's zoneinfo module (and any timezone-aware formatting) needs it.
# bash: docker-entrypoint.sh below is a bash script (restore.sh/upgrade.sh
#   also use #!/usr/bin/env bash, but both run on the Docker *host*, not in
#   this container, so only entrypoint's shebang matters here) — adding the
#   ~5 MB package is far lower-risk than rewriting it POSIX-sh-clean.
# pango: native rendering library the weasyprint pip package (AMP PDF export)
#   dlopen's via cffi at runtime — no compiler or dev headers needed, so this
#   doesn't change the builder-stage invariant above. Alpine's pango package
#   pulls in cairo, harfbuzz, fontconfig, and freetype as transitive deps.
# font-dejavu: Alpine ships no fonts at all by default — without one,
#   WeasyPrint would render all text as blank boxes.
# apk upgrade first: pulls in security patches not yet in the pinned base
#   image digest, same purpose as the old image's `apt-get upgrade -y`.
# Drop the community repo before touching apk at all: apk update/add refuses
# to proceed if ANY configured repo's index is unreachable, even for a
# package that lives entirely in main — and every package this image
# actually installs (checked against the APKINDEX) does. Observed in
# practice: main's smaller index reliably completes over a flaky/dead-IPv6
# path where community's larger one gets truncated mid-transfer, failing
# the whole build for a repo nothing here needs.
# APK_CACHE_BUST (set by ci.yml, see the version job) forces this layer to
# actually re-run instead of replaying a stale cache hit forever: with a
# pinned base image digest and unchanged instruction text, --cache-from
# would otherwise make "apk upgrade" a no-op on every rebuild, defeating
# its whole purpose above. Referencing the ARG in the RUN command itself
# is what makes its value part of this layer's cache key.
ARG APK_CACHE_BUST=unset
# hadolint ignore=DL3018
RUN echo "apk-cache-bust: ${APK_CACHE_BUST}" && \
    sed -i '/community/d' /etc/apk/repositories && \
    apk upgrade --no-cache && \
    apk add --no-cache postgresql19-client libpq tzdata bash pango font-dejavu

# Age is in community. Scope that repository to this pinned installation.
RUN apk add --no-cache --repository https://dl-cdn.alpinelinux.org/alpine/v3.25/community age=1.4.0-r0

WORKDIR /app

# The non-root runtime user (owns /data only, below). uid/gid are
# pinned to 1000 (rather than left to adduser's default) because bind-mount
# ownership instructions elsewhere (docs/development.md) rely on that value.
RUN addgroup -g 1000 appuser && adduser -D -u 1000 -G appuser -s /bin/bash appuser

# Copy the fully-built venv from the builder
COPY --from=builder /venv /venv

# Copy translations first so pybabel compile is cached independently of other
# source changes — the compiled .mo files survive the full app/ COPY below.
COPY app/translations/ /app/translations/
RUN pybabel compile -d /app/translations

# Copy the rest of the application code. Code and scripts stay owned by
# root (the runtime user can read, not change them): code running as the
# app's user could otherwise persist by editing /app or the scripts the host
# runs, wherever the container is not read-only. Only /data is the app's.
COPY app/ /app/

# Copy pre-built vendor assets from the vendor stage (npm-installed, no CDN needed)
COPY --from=vendor /tmp/vendor/ /app/static/vendor/

# Bundle the demo management scripts so the host can mount them out
# (kept separate from /app/demo/ which is the Python blueprint)
COPY demo/ /app/demo-scripts/

# Bundle the restore script outside /app so it survives the app bind-mount
COPY docker/restore.sh /usr/local/bin/restore.sh

# Bundle the upgrade script; the host's launcher copies it (and restore.sh,
# and the demo's refresh.sh) out of this signed image to run it
COPY docker/upgrade.sh /usr/local/bin/upgrade.sh
COPY docker/openhangar-launcher.sh /usr/local/bin/openhangar-launcher.sh
# The managed database's template and renderer: docker/upgrade.sh copies them
# out of this signed image to regenerate an instance's database file
COPY docker/managed-database/ /usr/local/share/openhangar/managed-database/
# The reference files the installer (`init`, app/installer) writes into a new
# install's folder
COPY docker/docker-compose.yml docker/docker-compose.local.yml /usr/local/share/openhangar/install/
COPY docker/traefik/dynamic.yml /usr/local/share/openhangar/install/traefik/dynamic.yml

# Copy entrypoint (executable) and helper script (invoked as `python
# wait-for-postgres.py`, so it needs no execute bit of its own)
COPY --chmod=755 docker/docker-entrypoint.sh /usr/local/bin/
COPY docker/wait-for-postgres.py /usr/local/bin/

RUN mkdir -p /data/uploads /data/backups && chown -R appuser:appuser /data

USER 1000:1000

EXPOSE 5000

# Readiness probe: /health/ready verifies DB connectivity and is restricted to
# in-container (loopback) callers. start-period covers app boot + migrations.
# python's urlopen raises on any non-2xx response, so no curl is needed at runtime.
HEALTHCHECK --interval=10s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:5000/health/ready', timeout=4)"]

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
