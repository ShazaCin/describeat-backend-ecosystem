# The matcher service: answers POST /t2s/sync with the title playing
# and the position in it.
#
# The model and the index are NOT baked into the image. They are
# deployment artifacts, they are large, and they change whenever the
# catalogue grows, so they are mounted at run time and named by the
# environment:
#
#   DESCRIBEAT_MATCH_MODEL     the checkpoint
#   DESCRIBEAT_MATCH_INDEX     the catalogue index
#   DESCRIBEAT_MATCH_CATALOGUE the title-id catalogue
#
# Build from the repository root, so the training service is available
# to install alongside this one:
#
#   docker build -f services/match-service/Dockerfile -t describeat-match .
#
# The training service is not on PyPI, so it is installed from the
# checkout. Everything else comes from the index.

FROM python:3.11-slim

# ffmpeg decodes the MP3 the app sends. The service does not decode it
# in Python: ffmpeg does the decode and the resample in one pass, which
# is eighty milliseconds against three and a half seconds for the same
# work in Python.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# The services are installed from the checkout, because they are not
# published. The layer is cached until a source file changes.
#
# The fingerprinter and the MCP server are installed only when they are
# present. They are separate packages in the same repository, and a
# checkout that has them gets the commands that add a title to the
# index and that serve the matcher to an agent; a checkout without them
# still builds a working matcher.
#
# The order matters. The service depends on the training service, and
# neither is on PyPI, so pip resolves the dependency from the index
# unless the training service is already installed. Installing the
# service first therefore fails with "no matching distribution found
# for describeat-match-train".
#
# The MCP server depends on the matcher service, so it is installed
# after it. The matcher service is installed last because it is the
# one with the extras that pull in the server runtime.
COPY services/ /app/services/

RUN set -eux; \
    for service in match-train match-fingerprint; do \
        if [ -d "/app/services/$service" ]; then \
            echo "installing $service"; \
            python -m pip install --no-cache-dir "/app/services/$service"; \
        fi; \
    done; \
    python -m pip install --no-cache-dir "/app/services/match-service[server]"; \
    if [ -d "/app/services/match-mcp" ]; then \
        echo "installing match-mcp"; \
        python -m pip install --no-cache-dir "/app/services/match-mcp"; \
    fi

# The catalogue artifacts are mounted here. The directory exists in the
# image so that a deployment which mounts nothing gets a clear error
# rather than a confusing one about a missing mount point.
RUN mkdir -p /data

ENV DESCRIBEAT_MATCH_MODEL=/data/model.pt \
    DESCRIBEAT_MATCH_INDEX=/data/index.pt \
    DESCRIBEAT_MATCH_CATALOGUE=/data/catalogue.json \
    DESCRIBEAT_MATCH_DEVICE=cpu \
    DESCRIBEAT_MATCH_CONFIDENCE_CHECK=0.85 \
    PORT=5000

# The service is WSGI, so it runs under gunicorn without changing. One
# worker per device: the model is loaded once per worker, and a second
# worker on the same GPU doubles the memory for nothing.
#
# The threads are there for the requests that wait on ffmpeg, which
# releases the GIL. One worker with four threads answers a listener
# queue better than four workers, which load the model four times.
EXPOSE 5000

CMD ["gunicorn", \
     "--bind", "0.0.0.0:5000", \
     "--workers", "1", \
     "--threads", "4", \
     "--timeout", "30", \
     "--graceful-timeout", "30", \
     "describeat_match_service.app:application"]
