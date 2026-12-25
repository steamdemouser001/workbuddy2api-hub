# wb-tls-bridge

本地回环 HTTP CONNECT 桥：用 [uTLS](https://github.com/refraction-networking/utls) 复刻
WorkBuddy 官方 Node/OpenSSL 的 ClientHello（18 个 cipher、10 个扩展、9 个 sigalg、
无 ALPN），随后转发明文 HTTP/1.1。

Python 网关仍负责 HTTP 请求构造、keep-alive 连接池、请求头顺序与 SSE 读取；桥只接管
TCP → TLS 握手这一段。

## 来源与许可

- ClientHello 规格来自 [`misakano7545/workbuddy2api-panel`](https://github.com/misakano7545/workbuddy2api-panel)
  的 `internal/upstream/tlsfingerprint.go`。
- 桥的实现参考 [`niyouqianma/workbuddy2api-hub`](https://github.com/niyouqianma/workbuddy2api-hub)
  的 `tools/wb-tls-bridge`（MIT）。
- 本项目以 MIT 许可发布，见 `LICENSE`。

## 构建

要求 Go 1.24+：

```sh
cd tools/wb-tls-bridge
go build -trimpath -ldflags="-s -w" -o wb-tls-bridge .
```

Docker 镜像在 `Dockerfile` 中通过多阶段构建自动编译并放到 `/app/bin/wb-tls-bridge`。

## 运行

网关启动时会通过 stdin 写入一行随机 secret（至少 32 字符），桥校验
`X-WB-Bridge-Auth` 后只接受回环连接：

```text
LISTEN 127.0.0.1:54321
```

- `--parent-watch`：stdin 读到 EOF 时退出，父进程退出后桥不会残留。
- `--listen`：默认 `127.0.0.1:0`，只允许回环地址。

CONNECT 头：

- `X-WB-Bridge-Auth: <secret>`：必填。
- `X-WB-Upstream-Proxy: http://[user:pass@]host:port`：可选；桥先经该 HTTP 代理
  发 `CONNECT` 再握手。
- 目标证书按 Go 系统根证书校验；设置 `WB_CA_BUNDLE` 或 `SSL_CERT_FILE` 时追加私有 CA。

## 环境变量（Python 侧）

- `WB_TLS_FINGERPRINT=auto|node|python`：默认 `auto`（桥可用则用，不可用回退
  Python/OpenSSL）；`node` 强制桥；`python` 关闭桥。
- `WB_TLS_BRIDGE=auto|off|host:port`：默认自动查找内置二进制；`host:port` 使用
  已启动的外部桥（需 `WB_TLS_BRIDGE_SECRET`）。
- `WB_TLS_BRIDGE_BIN=/path/to/wb-tls-bridge`：显式指定二进制路径。
- `WB_CA_BUNDLE=/path/to/ca.pem`：私有 CA；桥和 Python 回退路径都会使用。
