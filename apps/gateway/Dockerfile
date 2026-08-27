# REMP gateway image.
#
# Targets a Raspberry Pi 5 or an x86 mini-PC at a noodsteunpunt. Two properties
# matter more than image size:
#
#   * it must start with no internet - nothing is fetched at runtime;
#   * it must not run as root, because it sits on a field network that people
#     plug unknown devices into.
#
# Build:  docker build -f apps/gateway/Dockerfile -t remp-gateway:1.0.0 .
# Run:    see apps/gateway/docker-compose.yml

FROM python:3.11-slim-bookworm AS builder

WORKDIR /build

# Build wheels for every package so the runtime image needs no compiler.
COPY packages/ ./packages/
COPY apps/gateway/ ./apps/gateway/

RUN python -m pip install --no-cache-dir --upgrade pip build \
 && for pkg in packages/remp-protocol packages/crypto packages/transport-core \
               packages/routing-engine packages/meshcore-adapter \
               packages/airlink-adapter; do \
        python -m build --wheel --outdir /wheels "$pkg"; \
    done

FROM python:3.11-slim-bookworm

LABEL org.opencontainers.image.title="REMP gateway" \
      org.opencontainers.image.description="Resilient Emergency Messaging Protocol gateway and local dashboard" \
      org.opencontainers.image.licenses="Apache-2.0"

# bluez gives the container a BLE stack for a companion radio attached over
# Bluetooth; a USB radio needs only the device passed through.
RUN apt-get update \
 && apt-get install -y --no-install-recommends bluez tini \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 remp \
 && mkdir -p /var/lib/remp \
 && chown remp:remp /var/lib/remp

COPY --from=builder /wheels /wheels
COPY apps/gateway/ /app/gateway-src/
COPY apps/dashboard/ /app/dashboard/

RUN python -m pip install --no-cache-dir --no-index --find-links /wheels \
        remp-protocol remp-crypto remp-transport-core remp-routing-engine \
        remp-meshcore-adapter remp-airlink-adapter \
 && python -m pip install --no-cache-dir \
        "fastapi>=0.110" "uvicorn[standard]>=0.27" "pydantic>=2.6" "cryptography>=42" \
 && cp -r /app/gateway-src/gateway /app/gateway \
 && rm -rf /wheels /app/gateway-src

WORKDIR /app
USER remp

ENV REMP_DATA_DIR=/var/lib/remp \
    REMP_HOST=0.0.0.0 \
    REMP_PORT=8080 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

VOLUME ["/var/lib/remp"]
EXPOSE 8080/tcp 47653/udp

# The health check asks the one question that matters operationally: is this
# gateway still able to carry traffic. A process that is up but has lost every
# transport is not healthy, however green its port looks.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import json,urllib.request,sys; \
d=json.load(urllib.request.urlopen('http://127.0.0.1:8080/health',timeout=4)); \
sys.exit(0 if d.get('status')=='ok' else 1)"

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "gateway.main"]
