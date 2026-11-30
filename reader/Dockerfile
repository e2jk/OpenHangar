# OpenHangar logbook reader (#695): reads photos of paper logbooks for the
# main app. A separate image because onnxruntime only ships glibc (manylinux)
# wheels, and the main image is Alpine (musl). Debian slim, Python 3.14.
#
# The handwriting model is downloaded at startup into /models (pinned
# revision, SHA-256 checked) — mount a volume there to keep it.
FROM python:3.14-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    OPENHANGAR_READER_MODEL_DIR=/models \
    OPENHANGAR_READER_PORT=8080

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt \
    && useradd --uid 1000 --create-home reader \
    && mkdir -p /models && chown reader:reader /models

COPY openhangar_reader /app/openhangar_reader
WORKDIR /app
USER 1000:1000
VOLUME ["/models"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10m --retries=3 \
    CMD ["python", "-c", "import json,urllib.request,sys; sys.exit(0 if json.load(urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4))['ready'] else 1)"]

CMD ["python", "-m", "openhangar_reader.service"]
