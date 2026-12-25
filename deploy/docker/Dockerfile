# Optional: the MCP server and the poller as non-root containers. The primary deploy is deploy/alpine/ (OpenRC).
#   docker compose -f deploy/docker/docker-compose.yml build
#   docker compose -f deploy/docker/docker-compose.yml run --rm track login   # once: stores the token in the volume
#   docker compose -f deploy/docker/docker-compose.yml up -d
# Or by hand: two containers from one image on one /data volume, `serve --http` (the default command) and `track`.
# Publishing serve's port needs MCP_HTTP_BIND=0.0.0.0, which requires the Cloudflare Access settings
# (remote.py refuses otherwise). The containers need outbound HTTPS to FireBoard and, for MQTT, the broker.
# Python 3.14, as on Alpine 3.24, which CI installs on (deploy/alpine/smoke-test.sh). On musl, 3.12 and 3.13 crash
# on very deeply nested JSON instead of raising an error; api.py refuses such an answer before it is parsed.
FROM python:3.14-alpine AS builder
RUN apk add --no-cache build-base linux-headers
WORKDIR /build
COPY . .
RUN pip wheel --no-cache-dir --wheel-dir=/wheels .

FROM python:3.14-alpine
RUN addgroup -S mcp && adduser -S -G mcp -u 10001 mcp \
    && mkdir -m 0700 /data && chown mcp:mcp /data
COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels
USER 10001
WORKDIR /home/mcp
# config.json (settings and cooker profiles), the token that `login` writes, and state.db (the history).
ENV FIREBOARD_CONFIG_DIR=/data
VOLUME /data
EXPOSE 8722
# For `serve`: 200 while the server is up (the Access check does not apply to health routes). `track` listens
# on nothing, so turn this off for it, as docker-compose.yml does.
HEALTHCHECK --interval=30s --timeout=3s CMD wget -qO- http://127.0.0.1:8722/healthz || exit 1
ENTRYPOINT ["mcp-server-fireboard"]
CMD ["serve", "--http"]
