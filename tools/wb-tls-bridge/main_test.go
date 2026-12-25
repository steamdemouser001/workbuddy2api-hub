// SPDX-License-Identifier: MIT

package main

import (
	"bufio"
	"crypto/md5"
	"crypto/sha256"
	"crypto/tls"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"fmt"
	"io"
	"net"
	"net/http"
	"path/filepath"
	"sort"
	"strings"
	"testing"
	"time"

	utls "github.com/refraction-networking/utls"
)

const (
	officialJA3    = "71dc8c533dd919ae9f4963224a4ba8fd"
	officialJA4    = "t13d120a00_5d04281c6031_b76c5ee2507d"
	officialJA3Raw = "771," +
		"4865-4866-4867-49199-49195-49200-49196-49191-52393-52392-49161-49171-49162-49172-156-157-47-53," +
		"0-23-65281-10-11-35-13-51-45-43," +
		"29-23-24," +
		"0"
)

func TestOfficialHelloSpecShape(t *testing.T) {
	spec := officialHelloSpec()
	if got := len(spec.CipherSuites); got != 18 {
		t.Fatalf("cipher suites = %d, want 18", got)
	}
	if got := len(spec.Extensions); got != 10 {
		t.Fatalf("extensions = %d, want 10", got)
	}
	if spec.CipherSuites[0] != tls.TLS_AES_128_GCM_SHA256 ||
		spec.CipherSuites[1] != tls.TLS_AES_256_GCM_SHA384 ||
		spec.CipherSuites[2] != tls.TLS_CHACHA20_POLY1305_SHA256 {
		t.Fatalf("TLS 1.3 ciphers must come first, got %v", spec.CipherSuites[:3])
	}
	var sigAlgs int
	for _, ext := range spec.Extensions {
		if sig, ok := ext.(*utls.SignatureAlgorithmsExtension); ok {
			sigAlgs = len(sig.SupportedSignatureAlgorithms)
		}
	}
	if sigAlgs != 9 {
		t.Fatalf("signature algorithms = %d, want 9", sigAlgs)
	}
}

type helloFields struct {
	version           uint16
	ciphers           []uint16
	exts              []uint16
	groups            []uint16
	ecpf              []uint8
	sigalgs           []uint16
	supportedVersions []uint16
	alpn              []string
	hasSNI            bool
	sessionIDLen      int
}

func isGREASE(v uint16) bool {
	return v&0x0f0f == 0x0a0a
}

func parseClientHello(t *testing.T, raw []byte) *helloFields {
	t.Helper()
	if len(raw) < 9 || raw[0] != 0x16 {
		t.Fatalf("not a TLS handshake record: len=%d", len(raw))
	}
	recordLen := int(binary.BigEndian.Uint16(raw[3:5]))
	hs := raw[5:]
	if len(hs) < 4 || hs[0] != 0x01 {
		t.Fatalf("not a ClientHello: len=%d record=%d", len(hs), recordLen)
	}
	hsLen := int(hs[1])<<16 | int(hs[2])<<8 | int(hs[3])
	if len(hs) < 4+hsLen {
		t.Fatalf("truncated ClientHello: have %d want %d", len(hs)-4, hsLen)
	}
	p := hs[4 : 4+hsLen]
	f := &helloFields{}
	if len(p) < 34 {
		t.Fatal("ClientHello body too short")
	}
	f.version = binary.BigEndian.Uint16(p[0:2])
	p = p[34:] // legacy_version + random
	if len(p) < 1 {
		t.Fatal("missing session id length")
	}
	sidLen := int(p[0])
	f.sessionIDLen = sidLen
	p = p[1+sidLen:]
	if len(p) < 2 {
		t.Fatal("missing cipher suites length")
	}
	csLen := int(binary.BigEndian.Uint16(p[0:2]))
	p = p[2:]
	if len(p) < csLen+1 {
		t.Fatal("truncated cipher suites")
	}
	for i := 0; i+1 < csLen; i += 2 {
		v := binary.BigEndian.Uint16(p[i : i+2])
		if !isGREASE(v) {
			f.ciphers = append(f.ciphers, v)
		}
	}
	p = p[csLen:]
	cmLen := int(p[0])
	p = p[1+cmLen:]
	if len(p) < 2 {
		t.Fatal("missing extensions length")
	}
	extLen := int(binary.BigEndian.Uint16(p[0:2]))
	p = p[2:]
	if len(p) < extLen {
		t.Fatal("truncated extensions")
	}
	end := p[:extLen]
	for len(end) >= 4 {
		et := binary.BigEndian.Uint16(end[0:2])
		el := int(binary.BigEndian.Uint16(end[2:4]))
		if len(end) < 4+el {
			t.Fatal("truncated extension body")
		}
		data := end[4 : 4+el]
		end = end[4+el:]
		if !isGREASE(et) {
			f.exts = append(f.exts, et)
		}
		switch et {
		case 0:
			f.hasSNI = true
		case 10:
			if len(data) >= 2 {
				n := int(binary.BigEndian.Uint16(data[0:2]))
				for i := 2; i+1 < len(data) && i < 2+n; i += 2 {
					v := binary.BigEndian.Uint16(data[i : i+2])
					if !isGREASE(v) {
						f.groups = append(f.groups, v)
					}
				}
			}
		case 11:
			if len(data) >= 1 {
				n := int(data[0])
				for i := 1; i < len(data) && i < 1+n; i++ {
					f.ecpf = append(f.ecpf, data[i])
				}
			}
		case 13:
			if len(data) >= 2 {
				n := int(binary.BigEndian.Uint16(data[0:2]))
				for i := 2; i+1 < len(data) && i < 2+n; i += 2 {
					f.sigalgs = append(f.sigalgs, binary.BigEndian.Uint16(data[i:i+2]))
				}
			}
		case 16:
			if len(data) >= 2 {
				q := 2
				for q < len(data) {
					l := int(data[q])
					if q+1+l > len(data) {
						break
					}
					f.alpn = append(f.alpn, string(data[q+1:q+1+l]))
					q += 1 + l
				}
			}
		case 43:
			if len(data) >= 1 {
				n := int(data[0])
				for i := 1; i+1 < len(data) && i < 1+n; i += 2 {
					v := binary.BigEndian.Uint16(data[i : i+2])
					if !isGREASE(v) {
						f.supportedVersions = append(f.supportedVersions, v)
					}
				}
			}
		}
	}
	return f
}

func (f *helloFields) ja3() string {
	join := func(list []string) string { return strings.Join(list, "-") }
	var cs, es, gs, ef []string
	for _, c := range f.ciphers {
		cs = append(cs, fmt.Sprintf("%d", c))
	}
	for _, e := range f.exts {
		es = append(es, fmt.Sprintf("%d", e))
	}
	for _, g := range f.groups {
		gs = append(gs, fmt.Sprintf("%d", g))
	}
	for _, x := range f.ecpf {
		ef = append(ef, fmt.Sprintf("%d", x))
	}
	return fmt.Sprintf("%d,%s,%s,%s,%s", f.version, join(cs), join(es), join(gs), join(ef))
}

func (f *helloFields) maxVersion() uint16 {
	out := f.version
	for _, v := range f.supportedVersions {
		if v > out {
			out = v
		}
	}
	return out
}

// ja4 按 FoxIO 规范计算：a = 协议 + 版本 + SNI + cipher 数 + extension 数 + ALPN。
// 注意顺序是 cipher 数在前、extension 数在后（与某些实现相反）。
func (f *helloFields) ja4() string {
	ver := f.maxVersion()
	verText := fmt.Sprintf("1%d", int(ver&0xff)-1)
	sni := "i"
	if f.hasSNI {
		sni = "d"
	}
	a := fmt.Sprintf("t%s%s%02x%02x", verText, sni, len(f.ciphers), len(f.exts))
	if len(f.alpn) > 0 && len(f.alpn[0]) >= 2 {
		a += f.alpn[0][:2]
	} else {
		a += "00"
	}
	var cs []int
	for _, c := range f.ciphers {
		cs = append(cs, int(c))
	}
	sort.Ints(cs)
	var bIn []string
	for _, c := range cs {
		bIn = append(bIn, fmt.Sprintf("%04x", c))
	}
	b := sha256.Sum256([]byte(strings.Join(bIn, ",")))

	var ex, sa []int
	for _, e := range f.exts {
		if e != 0 && e != 16 {
			ex = append(ex, int(e))
		}
	}
	for _, s := range f.sigalgs {
		sa = append(sa, int(s))
	}
	sort.Ints(ex)
	sort.Ints(sa)
	var cIn, saIn []string
	for _, e := range ex {
		cIn = append(cIn, fmt.Sprintf("%04x", e))
	}
	for _, s := range sa {
		saIn = append(saIn, fmt.Sprintf("%04x", s))
	}
	c := sha256.Sum256([]byte(strings.Join(cIn, ",") + "_" + strings.Join(saIn, ",")))
	return fmt.Sprintf("%s_%s_%s", a, hex.EncodeToString(b[:])[:12], hex.EncodeToString(c[:])[:12])
}

func readClientHello(conn net.Conn) ([]byte, error) {
	_ = conn.SetReadDeadline(time.Now().Add(5 * time.Second))
	header := make([]byte, 5)
	if _, err := io.ReadFull(conn, header); err != nil {
		return nil, err
	}
	if header[0] != 0x16 {
		return nil, fmt.Errorf("unexpected record type %d", header[0])
	}
	recordLen := int(binary.BigEndian.Uint16(header[3:5]))
	body := make([]byte, recordLen)
	if _, err := io.ReadFull(conn, body); err != nil {
		return nil, err
	}
	return append(header, body...), nil
}

func captureClientHello(t *testing.T) []byte {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	got := make(chan []byte, 1)
	go func() {
		conn, err := ln.Accept()
		if err != nil {
			got <- nil
			return
		}
		defer conn.Close()
		raw, err := readClientHello(conn)
		if err != nil {
			got <- nil
			return
		}
		got <- raw
	}()
	go func() {
		raw, err := net.DialTimeout("tcp", ln.Addr().String(), 3*time.Second)
		if err != nil {
			return
		}
		defer raw.Close()
		uc := utls.UClient(raw, &utls.Config{
			ServerName:         "www.workbuddy.cn",
			InsecureSkipVerify: true,
		}, utls.HelloCustom)
		if err := uc.ApplyPreset(officialHelloSpec()); err != nil {
			return
		}
		_ = uc.Handshake()
	}()
	select {
	case raw := <-got:
		if len(raw) == 0 {
			t.Fatal("failed to capture ClientHello")
		}
		return raw
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for ClientHello")
		return nil
	}
}

func TestClientHelloMatchesOfficial(t *testing.T) {
	f := parseClientHello(t, captureClientHello(t))
	if got := f.ja3(); got != officialJA3Raw {
		t.Fatalf("JA3 raw mismatch\n want: %s\n  got: %s", officialJA3Raw, got)
	}
	if got := fmt.Sprintf("%x", md5.Sum([]byte(f.ja3()))); got != officialJA3 {
		t.Fatalf("JA3 md5 = %s, want %s", got, officialJA3)
	}
	if got := f.ja4(); got != officialJA4 {
		t.Fatalf("JA4 = %s, want %s", got, officialJA4)
	}
	if len(f.ciphers) != 18 {
		t.Errorf("ciphers = %d, want 18", len(f.ciphers))
	}
	if len(f.exts) != 10 {
		t.Errorf("extensions = %d, want 10", len(f.exts))
	}
	if len(f.sigalgs) != 9 {
		t.Errorf("sigalgs = %d, want 9", len(f.sigalgs))
	}
	if len(f.alpn) != 0 {
		t.Errorf("ALPN must be empty, got %v", f.alpn)
	}
	if fmt.Sprint(f.groups) != "[29 23 24]" {
		t.Errorf("groups = %v, want [29 23 24]", f.groups)
	}
	if f.sessionIDLen != 32 {
		t.Errorf("session_id len = %d, want 32", f.sessionIDLen)
	}
}

func TestConnectTargetHost(t *testing.T) {
	valid := map[string]string{
		"www.workbuddy.ai:443": "www.workbuddy.ai",
		"[::1]:443":            "::1",
	}
	for target, want := range valid {
		got, err := connectTargetHost(target)
		if err != nil || got != want {
			t.Errorf("connectTargetHost(%q) = %q, %v; want %q", target, got, err, want)
		}
	}
	for _, target := range []string{"", "host", "host:0", "host:70000", ":443"} {
		if _, err := connectTargetHost(target); err == nil {
			t.Errorf("connectTargetHost(%q) should fail", target)
		}
	}
}

func TestDialProxyTunnel(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	errCh := make(chan error, 1)
	go func() {
		conn, err := ln.Accept()
		if err != nil {
			errCh <- err
			return
		}
		defer conn.Close()
		reader := bufio.NewReader(conn)
		req, err := http.ReadRequest(reader)
		if err != nil {
			errCh <- err
			return
		}
		target := req.Host
		if target == "" {
			target = req.RequestURI
		}
		if req.Method != http.MethodConnect || target != "www.workbuddy.ai:443" {
			errCh <- fmt.Errorf("unexpected CONNECT %s %s", req.Method, target)
			return
		}
		if got, want := req.Header.Get("Proxy-Authorization"),
			"Basic "+base64.StdEncoding.EncodeToString([]byte("user:pass")); got != want {
			errCh <- fmt.Errorf("Proxy-Authorization = %q, want %q", got, want)
			return
		}
		if _, err := io.WriteString(conn, "HTTP/1.1 200 Connection Established\r\n\r\n"); err != nil {
			errCh <- err
			return
		}
		buf := make([]byte, 4)
		if _, err := io.ReadFull(reader, buf); err != nil {
			errCh <- err
			return
		}
		if string(buf) != "ping" {
			errCh <- fmt.Errorf("tunnel payload = %q", buf)
			return
		}
		_, _ = conn.Write([]byte("pong"))
		errCh <- nil
	}()

	conn, err := dialProxyTunnel("http://user:pass@"+ln.Addr().String(), "www.workbuddy.ai:443")
	if err != nil {
		t.Fatalf("dialProxyTunnel: %v", err)
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(3 * time.Second))
	if _, err := conn.Write([]byte("ping")); err != nil {
		t.Fatal(err)
	}
	buf := make([]byte, 4)
	if _, err := io.ReadFull(conn, buf); err != nil {
		t.Fatal(err)
	}
	if string(buf) != "pong" {
		t.Fatalf("got %q, want pong", buf)
	}
	if err := <-errCh; err != nil {
		t.Fatalf("proxy server: %v", err)
	}
}

func TestRootCAsFromEnv(t *testing.T) {
	t.Setenv("WB_CA_BUNDLE", "")
	t.Setenv("SSL_CERT_FILE", "")
	if pool, err := rootCAsFromEnv(); err != nil || pool != nil {
		t.Fatalf("empty env: pool=%v err=%v; want nil, nil", pool, err)
	}
	missing := filepath.Join(t.TempDir(), "missing.pem")
	t.Setenv("WB_CA_BUNDLE", missing)
	if _, err := rootCAsFromEnv(); err == nil {
		t.Fatal("missing CA bundle should fail closed")
	}
}
