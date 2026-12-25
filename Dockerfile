# WorkBuddy Multi-Account Reverse Proxy Gateway
#
# mihomo 作为独立 Docker 服务运行（见 docker-compose.yml），本镜像不再内置
# mihomo 二进制；网关通过 REST API 与共享配置目录对接它。
#
# 出站 TLS 指纹桥（tools/wb-tls-bridge）在镜像构建阶段用 Go/uTLS 编译成静态
# 二进制并放到 /app/bin/wb-tls-bridge；运行时由 wb_tls_bridge.py 按
# WB_TLS_FINGERPRINT（默认 auto）启动或回退 Python/OpenSSL。
FROM golang:1.24-alpine AS tls-bridge

WORKDIR /src

COPY tools/wb-tls-bridge/go.mod tools/wb-tls-bridge/go.sum ./
RUN go mod download

COPY tools/wb-tls-bridge/main.go ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /wb-tls-bridge .

FROM python:3.11-alpine

# Set environment
ENV PYTHONUNBUFFERED=1     HOST=0.0.0.0     PORT=8788     API_KEY=     TZ=Asia/Shanghai

WORKDIR /app

# Alpine timezone & certs
RUN apk add --no-cache tzdata ca-certificates &&     cp /usr/share/zoneinfo/${TZ} /etc/localtime &&     echo "${TZ}" > /etc/timezone

# Copy application files (Zero external pip dependencies needed)
COPY wb_*.py dashboard.html ./

# Local Go/uTLS TLS-fingerprint bridge + attribution.
COPY --from=tls-bridge /wb-tls-bridge /app/bin/wb-tls-bridge
COPY tools/wb-tls-bridge/README.md tools/wb-tls-bridge/LICENSE /app/licenses/wb-tls-bridge/

# Create data directories
RUN mkdir -p /app/accounts /app/usage

# Volume persistence for credentials and usage logs
VOLUME ["/app/accounts", "/app/usage"]

EXPOSE 8788

# Health probe for docker / orchestrators: /health always answers 200 and
# only exposes account identity to an authorised caller. The URL follows
# PORT so a remapped container still reports healthy.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT','8788'), timeout=3)" || exit 1

# Launch the proxy in the project's LAN mode: --lan listens on every interface
# and forces an api key (generated once, persisted in ./accounts/settings.json
# and printed in the startup log). Without it the container published port 8788
# to the network while key checking stayed off.
# No --port on purpose: the gateway already reads PORT from the environment
# (default 8788), and the exec form cannot expand a variable. Keeping the exec
# form leaves python as PID 1, so `docker stop` still delivers SIGTERM.
CMD ["python", "-m", "wb_proxy", "--host", "0.0.0.0", "--lan"]
