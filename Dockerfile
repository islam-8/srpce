# syntax=docker/dockerfile:1
#
# SRPCE REST API image.
#   docker build -t srpce:1.0.0 .
#   docker run --rm -p 127.0.0.1:8080:8080 srpce:1.0.0
# Interactive API documentation is then served at http://127.0.0.1:8080/docs
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Install the package (with the API extra) from the local sources.
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install ".[api]" && rm -rf build ./*.egg-info

# The example network is baked in so the container is useful out of the box; mount your own
# files over /data (see docker-compose.yml) to serve a different topology.
COPY examples ./examples

# Run as an unprivileged user.
RUN useradd --system --uid 10001 --no-create-home srpce
USER srpce

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3).status == 200 else 1)"

ENTRYPOINT ["srpce"]
CMD ["serve", "-t", "/app/examples/backbone.yaml", "-d", "/app/examples/demands.yaml", "-i", "/app/examples/intents.yaml", "--host", "0.0.0.0", "--port", "8080"]
