// SPDX-License-Identifier: MIT
//
// wb-tls-bridge：本地 HTTP CONNECT 桥，用 uTLS 复刻 WorkBuddy 官方 Node/OpenSSL
// 的 ClientHello（18 cipher / 10 扩展 / 无 ALPN），让 Python 侧继续负责 HTTP
// 请求构造、连接复用与 SSE 读取。
//
// ClientHello 规格来自 misakano7545/workbuddy2api-panel 的
// internal/upstream/tlsfingerprint.go；本地桥实现参考 niyouqianma/workbuddy2api-hub
// 的 tools/wb-tls-bridge（MIT）。只监听回环地址，CONNECT 必须带 stdin 下发的
// 随机 secret，避免被本机其他进程当成开放代理。

package main

import (
	"bufio"
	"context"
	"crypto/subtle"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"

	utls "github.com/refraction-networking/utls"
)

const (
	connectTimeout   = 10 * time.Second
	handshakeTimeout = 15 * time.Second
)

var officialCipherSuites = []uint16{
	tls.TLS_AES_128_GCM_SHA256,
	tls.TLS_AES_256_GCM_SHA384,
	tls.TLS_CHACHA20_POLY1305_SHA256,
	tls.TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256,
	tls.TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256,
	tls.TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384,
	tls.TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384,
	tls.TLS_ECDHE_RSA_WITH_AES_128_CBC_SHA256,
	tls.TLS_ECDHE_ECDSA_WITH_CHACHA20_POLY1305_SHA256,
	tls.TLS_ECDHE_RSA_WITH_CHACHA20_POLY1305_SHA256,
	tls.TLS_ECDHE_ECDSA_WITH_AES_128_CBC_SHA,
	tls.TLS_ECDHE_RSA_WITH_AES_128_CBC_SHA,
	tls.TLS_ECDHE_ECDSA_WITH_AES_256_CBC_SHA,
	tls.TLS_ECDHE_RSA_WITH_AES_256_CBC_SHA,
	tls.TLS_RSA_WITH_AES_128_GCM_SHA256,
	tls.TLS_RSA_WITH_AES_256_GCM_SHA384,
	tls.TLS_RSA_WITH_AES_128_CBC_SHA,
	tls.TLS_RSA_WITH_AES_256_CBC_SHA,
}

var officialSigAlgs = []utls.SignatureScheme{
	0x0403, // ecdsa_secp256r1_sha256
	0x0804, // rsa_pss_rsae_sha256
	0x0401, // rsa_pkcs1_sha256
	0x0503, // ecdsa_secp384r1_sha384
	0x0805, // rsa_pss_rsae_sha384
	0x0501, // rsa_pkcs1_sha384
	0x0806, // rsa_pss_rsae_sha512
	0x0601, // rsa_pkcs1_sha512
	0x0201, // rsa_pkcs1_sha1
}

func officialHelloSpec() *utls.ClientHelloSpec {
	return &utls.ClientHelloSpec{
		TLSVersMin:         tls.VersionTLS12,
		TLSVersMax:         tls.VersionTLS13,
		CipherSuites:       officialCipherSuites,
		CompressionMethods: []byte{0},
		Extensions: []utls.TLSExtension{
			&utls.SNIExtension{},                      // 0
			&utls.UtlsExtendedMasterSecretExtension{}, // 23
			&utls.RenegotiationInfoExtension{
				Renegotiation: utls.RenegotiateOnceAsClient,
			}, // 65281
			&utls.SupportedCurvesExtension{Curves: []utls.CurveID{
				utls.X25519,    // 29
				utls.CurveP256, // 23
				utls.CurveP384, // 24
			}}, // 10
			&utls.SupportedPointsExtension{SupportedPoints: []byte{0}}, // 11
			&utls.SessionTicketExtension{},                             // 35
			&utls.SignatureAlgorithmsExtension{
				SupportedSignatureAlgorithms: officialSigAlgs,
			}, // 13
			&utls.KeyShareExtension{KeyShares: []utls.KeyShare{
				{Group: utls.X25519},
			}}, // 51
			&utls.PSKKeyExchangeModesExtension{
				Modes: []uint8{utls.PskModeDHE},
			}, // 45
			&utls.SupportedVersionsExtension{Versions: []uint16{
				tls.VersionTLS13,
				tls.VersionTLS12,
			}}, // 43
		},
	}
}

func main() {
	listen := flag.String("listen", "127.0.0.1:0", "loopback address to listen on")
	parentWatch := flag.Bool("parent-watch", false, "exit when stdin reaches EOF")
	flag.Parse()

	reader := bufio.NewReader(os.Stdin)
	secret, err := reader.ReadString('\n')
	if err != nil || len(strings.TrimSpace(secret)) < 32 {
		log.Fatal("bridge authentication secret required on stdin")
	}
	secret = strings.TrimSpace(secret)
	if *parentWatch {
		go func() {
			_, _ = io.Copy(io.Discard, reader)
			os.Exit(0)
		}()
	}
	host, _, err := net.SplitHostPort(*listen)
	if err != nil || (host != "127.0.0.1" && host != "::1" && host != "localhost") {
		log.Fatal("bridge must listen on loopback")
	}

	listener, err := net.Listen("tcp", *listen)
	if err != nil {
		log.Fatal(err)
	}
	defer listener.Close()

	fmt.Fprintf(os.Stdout, "LISTEN %s\n", listener.Addr().String())
	_ = os.Stdout.Sync()

	for {
		conn, err := listener.Accept()
		if err != nil {
			if netErr, ok := err.(net.Error); ok && netErr.Temporary() {
				time.Sleep(50 * time.Millisecond)
				continue
			}
			return
		}
		go serveClient(conn, secret)
	}
}

func serveClient(client net.Conn, secret string) {
	defer client.Close()
	if tc, ok := client.(*net.TCPConn); ok {
		_ = tc.SetNoDelay(true)
	}
	_ = client.SetDeadline(time.Now().Add(connectTimeout))

	reader := bufio.NewReader(client)
	req, err := http.ReadRequest(reader)
	if err != nil {
		writeHTTPError(client, http.StatusBadRequest, "Bad Request")
		return
	}
	if req.Body != nil {
		defer req.Body.Close()
	}
	if req.Method != http.MethodConnect {
		writeHTTPError(client, http.StatusMethodNotAllowed, "CONNECT Required")
		return
	}
	provided := req.Header.Get("X-WB-Bridge-Auth")
	if subtle.ConstantTimeCompare([]byte(provided), []byte(secret)) != 1 {
		writeHTTPError(client, http.StatusForbidden, "Forbidden")
		return
	}

	target := strings.TrimSpace(req.Host)
	if target == "" {
		target = strings.TrimSpace(req.RequestURI)
	}
	host, err := connectTargetHost(target)
	if err != nil {
		writeHTTPError(client, http.StatusBadRequest, "Bad CONNECT Target")
		return
	}

	var raw net.Conn
	proxyURL := strings.TrimSpace(req.Header.Get("X-WB-Upstream-Proxy"))
	if proxyURL != "" {
		raw, err = dialProxyTunnel(proxyURL, target)
	} else {
		raw, err = net.DialTimeout("tcp", target, connectTimeout)
	}
	if err != nil {
		writeHTTPError(client, http.StatusBadGateway, "Upstream Connect Failed")
		return
	}
	defer raw.Close()
	if tc, ok := raw.(*net.TCPConn); ok {
		_ = tc.SetNoDelay(true)
	}

	roots, err := rootCAsFromEnv()
	if err != nil {
		writeHTTPError(client, http.StatusBadGateway, "CA Bundle Failed")
		return
	}
	tlsConn := utls.UClient(raw, &utls.Config{
		ServerName: host,
		MinVersion: tls.VersionTLS12,
		RootCAs:    roots,
	}, utls.HelloCustom)
	if err := tlsConn.ApplyPreset(officialHelloSpec()); err != nil {
		writeHTTPError(client, http.StatusBadGateway, "TLS Fingerprint Failed")
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), handshakeTimeout)
	defer cancel()
	if err := tlsConn.HandshakeContext(ctx); err != nil {
		writeHTTPError(client, http.StatusBadGateway, "TLS Handshake Failed")
		return
	}
	_ = raw.SetDeadline(time.Time{})
	_ = client.SetDeadline(time.Time{})

	if _, err := io.WriteString(client,
		"HTTP/1.1 200 Connection Established\r\n\r\n"); err != nil {
		return
	}
	proxyBidirectional(client, reader, tlsConn)
}

func connectTargetHost(target string) (string, error) {
	host, port, err := net.SplitHostPort(target)
	if err != nil || strings.TrimSpace(host) == "" {
		return "", fmt.Errorf("invalid CONNECT target")
	}
	number, err := strconv.Atoi(port)
	if err != nil || number < 1 || number > 65535 {
		return "", fmt.Errorf("invalid CONNECT port")
	}
	return host, nil
}

func dialProxyTunnel(rawProxyURL, target string) (net.Conn, error) {
	proxyURL, err := url.Parse(rawProxyURL)
	if err != nil || !strings.EqualFold(proxyURL.Scheme, "http") ||
		proxyURL.Hostname() == "" {
		return nil, fmt.Errorf("invalid HTTP proxy URL")
	}
	proxyPort := proxyURL.Port()
	if proxyPort == "" {
		proxyPort = "80"
	}
	proxyAddr := net.JoinHostPort(proxyURL.Hostname(), proxyPort)

	conn, err := net.DialTimeout("tcp", proxyAddr, connectTimeout)
	if err != nil {
		return nil, err
	}
	if tc, ok := conn.(*net.TCPConn); ok {
		_ = tc.SetNoDelay(true)
	}
	_ = conn.SetDeadline(time.Now().Add(connectTimeout))

	req := fmt.Sprintf("CONNECT %s HTTP/1.1\r\nHost: %s\r\n", target, target)
	if proxyURL.User != nil {
		password, _ := proxyURL.User.Password()
		credentials := proxyURL.User.Username() + ":" + password
		token := base64.StdEncoding.EncodeToString([]byte(credentials))
		req += fmt.Sprintf("Proxy-Authorization: Basic %s\r\n", token)
	}
	req += "\r\n"
	if _, err := io.WriteString(conn, req); err != nil {
		conn.Close()
		return nil, err
	}

	reader := bufio.NewReader(conn)
	resp, err := http.ReadResponse(reader, &http.Request{Method: http.MethodConnect})
	if err != nil {
		conn.Close()
		return nil, err
	}
	if resp.StatusCode != http.StatusOK {
		conn.Close()
		return nil, fmt.Errorf("proxy CONNECT returned %d", resp.StatusCode)
	}
	// CONNECT 200 没有响应体；reader 里若已缓冲了隧道数据，不能丢。
	if reader.Buffered() > 0 {
		return &bufferedConn{Conn: conn, reader: reader}, nil
	}
	return conn, nil
}

type bufferedConn struct {
	net.Conn
	reader *bufio.Reader
}

func (c *bufferedConn) Read(p []byte) (int, error) {
	return c.reader.Read(p)
}

// rootCAsFromEnv 读取 WB_CA_BUNDLE / SSL_CERT_FILE，把私有 CA 追加到系统根证书。
// 与 Python 侧 shared_ssl_context() 的信任集保持一致；路径无效时 fail closed。
func rootCAsFromEnv() (*x509.CertPool, error) {
	path := strings.TrimSpace(os.Getenv("WB_CA_BUNDLE"))
	if path == "" {
		path = strings.TrimSpace(os.Getenv("SSL_CERT_FILE"))
	}
	if path == "" {
		return nil, nil
	}
	pem, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read CA bundle: %w", err)
	}
	pool, err := x509.SystemCertPool()
	if err != nil || pool == nil {
		pool = x509.NewCertPool()
	}
	if !pool.AppendCertsFromPEM(pem) {
		return nil, fmt.Errorf("CA bundle contains no certificates: %s", path)
	}
	return pool, nil
}

func proxyBidirectional(client net.Conn, clientReader io.Reader, upstream net.Conn) {
	done := make(chan struct{}, 2)
	go func() {
		_, _ = io.Copy(upstream, clientReader)
		done <- struct{}{}
	}()
	go func() {
		_, _ = io.Copy(client, upstream)
		done <- struct{}{}
	}()
	<-done
	_ = client.Close()
	_ = upstream.Close()
	<-done
}

func writeHTTPError(conn net.Conn, status int, reason string) {
	body := reason + "\n"
	fmt.Fprintf(conn,
		"HTTP/1.1 %d %s\r\nContent-Type: text/plain\r\nContent-Length: %d\r\n"+
			"Connection: close\r\n\r\n%s",
		status, http.StatusText(status), len(body), body)
}
