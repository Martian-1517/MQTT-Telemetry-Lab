# syntax=docker/dockerfile:1.7
# MQTT Telemetry Lab - telemetry simulator image
#
#   docker build -t mqtt-telemetry-lab .
#   docker run --rm -p 8000:8000 -v "${PWD}/output:/app/output" mqtt-telemetry-lab
#
# Behind a TLS-inspecting corporate proxy, pass your root CA (or CA chain) as a BuildKit secret
# (it is never stored in an image layer) and bump CORP_CA_ID so the trust-store layer is rebuilt:
#   docker build --secret id=corp_ca,src=/path/to/corporate-ca-chain.crt --build-arg CORP_CA_ID=2026-12 -t mqtt-telemetry-lab .

# ---------------------------------------------------------------- build stage
FROM python:3.12-slim AS builder
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_ROOT_USER_ACTION=ignore
WORKDIR /build
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN --mount=type=secret,id=corp_ca \
    if [ -s /run/secrets/corp_ca ]; then export PIP_CERT=/run/secrets/corp_ca; fi; \
    pip wheel --wheel-dir /wheels ".[mqtt]"

# -------------------------------------------------------------- runtime stage
FROM python:3.12-slim AS runtime
LABEL org.opencontainers.image.title="MQTT Telemetry Lab - telemetry simulator" \
      org.opencontainers.image.description="Standards-based async IoT telemetry simulator with an alert oracle" \
      org.opencontainers.image.source="https://github.com/Martian-1517/MQTT-Telemetry-Lab"

# UID 1000 matches the default user on most Linux desktops, so bind-mounted ./output stays writable.
ARG APP_UID=1000
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore \
    SIM_SCHEMAS_DIR=/app/schemas \
    SIM_SCENARIOS_DIR=/app/scenarios \
    SIM_OUTPUT_DIR=/app/output \
    SIM_DATA_DIR=/app/data

# Optional corporate root CA -> system trust store (used for outbound HTTPS, e.g. OpenSky).
# BuildKit does not include secret contents in its cache key, so set CORP_CA_ID to a new value
# (e.g. a date) whenever you add or rotate the corp_ca secret. Bundles are split into one file per
# certificate because update-ca-certificates skips files containing more than one.
ARG CORP_CA_ID=none
RUN --mount=type=secret,id=corp_ca \
    echo "corporate CA bundle id: ${CORP_CA_ID}"; \
    if [ -s /run/secrets/corp_ca ]; then \
      tr -d '\r' < /run/secrets/corp_ca | awk '/-----BEGIN CERTIFICATE-----/ {n++} n > 0 {print > ("/usr/local/share/ca-certificates/corporate-ca-" n ".crt")}' \
      && update-ca-certificates; \
    fi; \
    useradd --create-home --uid "${APP_UID}" --shell /usr/sbin/nologin simulator

WORKDIR /app
COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir --no-index --find-links=/wheels "mqtt-telemetry-lab[mqtt]" && rm -rf /wheels

COPY schemas ./schemas
COPY scenarios ./scenarios
COPY examples ./examples
RUN mkdir -p output data/profiles && chown -R simulator:simulator /app

USER simulator
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"]

ENTRYPOINT ["telemetry-sim"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8000"]
