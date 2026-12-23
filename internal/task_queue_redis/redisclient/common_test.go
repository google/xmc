// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//	http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package redisclient

import (
	"bufio"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"math/big"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/google/go-cmp/cmp"
)

// redisOptionsSubset is the part of redis.Options that LoadOptions derives from Config and
// environment variables.
type redisOptionsSubset struct {
	Addr                  string
	Username              string
	Password              string
	ContextTimeoutEnabled bool
	TLSEnabled            bool
	TLSMinVersion         uint16
	TLSServerName         string
	TLSInsecureSkipVerify bool
	HasCustomRootCAs      bool
}

func clearRedisEnv(t *testing.T) {
	t.Helper()
	for _, key := range []string{
		"REDIS_PASSWORD",
		"REDIS_USERNAME",
		"REDIS_TLS_ENABLED",
		"REDIS_TLS_CA_CERT_FILE",
		"REDIS_TLS_SERVER_NAME",
	} {
		t.Setenv(key, "")
	}
}

type testCertBundle struct {
	caFile     string
	serverCert tls.Certificate
	leaf       *x509.Certificate
}

func generateTestCertBundle(t *testing.T, dnsName string) testCertBundle {
	t.Helper()
	now := time.Now()
	caKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatalf("ecdsa.GenerateKey(CA) error = %v", err)
	}
	caTmpl := &x509.Certificate{
		SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "test-redis-ca"},
		NotBefore: now.Add(-time.Hour), NotAfter: now.Add(time.Hour),
		KeyUsage: x509.KeyUsageCertSign | x509.KeyUsageCRLSign, BasicConstraintsValid: true, IsCA: true,
	}
	caDER, err := x509.CreateCertificate(rand.Reader, caTmpl, caTmpl, &caKey.PublicKey, caKey)
	if err != nil {
		t.Fatalf("x509.CreateCertificate(CA) error = %v", err)
	}
	caCert, err := x509.ParseCertificate(caDER)
	if err != nil {
		t.Fatalf("x509.ParseCertificate(CA) error = %v", err)
	}

	srvKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatalf("ecdsa.GenerateKey(server) error = %v", err)
	}
	srvTmpl := &x509.Certificate{
		SerialNumber: big.NewInt(2), Subject: pkix.Name{CommonName: dnsName}, DNSNames: []string{dnsName},
		NotBefore: now.Add(-time.Hour), NotAfter: now.Add(time.Hour),
		KeyUsage: x509.KeyUsageDigitalSignature, ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	srvDER, err := x509.CreateCertificate(rand.Reader, srvTmpl, caCert, &srvKey.PublicKey, caKey)
	if err != nil {
		t.Fatalf("x509.CreateCertificate(server) error = %v", err)
	}
	leaf, err := x509.ParseCertificate(srvDER)
	if err != nil {
		t.Fatalf("x509.ParseCertificate(server) error = %v", err)
	}

	caFile := filepath.Join(t.TempDir(), "ca.crt")
	if err := os.WriteFile(caFile, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: caDER}), 0600); err != nil {
		t.Fatalf("os.WriteFile(caFile) error = %v", err)
	}
	return testCertBundle{
		caFile:     caFile,
		serverCert: tls.Certificate{Certificate: [][]byte{srvDER}, PrivateKey: srvKey, Leaf: leaf},
		leaf:       leaf,
	}
}

func TestLoadOptions_ValidConfigurations(t *testing.T) {
	bundle := generateTestCertBundle(t, "redis.internal")

	tests := []struct {
		name string
		env  map[string]string
		cfg  Config
		want redisOptionsSubset
	}{
		{"plaintext default", nil, Config{Addr: "redis-service:6379"}, redisOptionsSubset{Addr: "redis-service:6379"}},
		{"context timeouts opt-in", nil, Config{Addr: "redis-service:6379", ContextTimeoutEnabled: true}, redisOptionsSubset{Addr: "redis-service:6379", ContextTimeoutEnabled: true}},
		{"password and ACL username", map[string]string{"REDIS_USERNAME": "xmc-acl-user", "REDIS_PASSWORD": " s3cret "}, Config{Addr: "redis-service:6379"}, redisOptionsSubset{Addr: "redis-service:6379", Username: "xmc-acl-user", Password: " s3cret "}},
		{"explicit TLS disabled", map[string]string{"REDIS_TLS_ENABLED": " false "}, Config{Addr: "redis-service:6379"}, redisOptionsSubset{Addr: "redis-service:6379"}},
		{"TLS enabled with system root CAs", map[string]string{"REDIS_TLS_ENABLED": "true"}, Config{Addr: "cache.redis.azure.net:6380"}, redisOptionsSubset{Addr: "cache.redis.azure.net:6380", TLSEnabled: true, TLSMinVersion: tls.VersionTLS12}},
		{"TLS enabled with custom CA and server name", map[string]string{"REDIS_TLS_ENABLED": "true", "REDIS_TLS_CA_CERT_FILE": bundle.caFile, "REDIS_TLS_SERVER_NAME": "redis.internal"}, Config{Addr: "10.0.0.5:6379"}, redisOptionsSubset{Addr: "10.0.0.5:6379", TLSEnabled: true, TLSMinVersion: tls.VersionTLS12, TLSServerName: "redis.internal", HasCustomRootCAs: true}},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			clearRedisEnv(t)
			for k, v := range tc.env {
				t.Setenv(k, v)
			}

			client, err := NewClient(tc.cfg)
			if err != nil {
				t.Fatalf("NewClient(%+v) unexpected error = %v", tc.cfg, err)
			}
			defer client.Close()

			opts := client.Options()
			got := redisOptionsSubset{
				Addr:                  opts.Addr,
				Username:              opts.Username,
				Password:              opts.Password,
				ContextTimeoutEnabled: opts.ContextTimeoutEnabled,
			}
			if opts.TLSConfig != nil {
				got.TLSEnabled = true
				got.TLSMinVersion = opts.TLSConfig.MinVersion
				got.TLSServerName = opts.TLSConfig.ServerName
				got.TLSInsecureSkipVerify = opts.TLSConfig.InsecureSkipVerify
				got.HasCustomRootCAs = opts.TLSConfig.RootCAs != nil
				if opts.TLSConfig.RootCAs != nil {
					if _, err := bundle.leaf.Verify(x509.VerifyOptions{
						DNSName: "redis.internal",
						Roots:   opts.TLSConfig.RootCAs,
					}); err != nil {
						t.Errorf("custom RootCAs failed to verify leaf cert: %v", err)
					}
				}
			}
			if diff := cmp.Diff(tc.want, got); diff != "" {
				t.Errorf("NewClient(%+v) options mismatch (-want +got):\n%s", tc.cfg, diff)
			}
		})
	}
}

func TestLoadOptions_Errors(t *testing.T) {
	invalidCAFile := filepath.Join(t.TempDir(), "not-a-cert.pem")
	if err := os.WriteFile(invalidCAFile, []byte("not valid pem data"), 0600); err != nil {
		t.Fatalf("os.WriteFile() error = %v", err)
	}
	emptyCAFile := filepath.Join(t.TempDir(), "empty.pem")
	if err := os.WriteFile(emptyCAFile, nil, 0600); err != nil {
		t.Fatalf("os.WriteFile() error = %v", err)
	}
	missingCAFile := filepath.Join(t.TempDir(), "does-not-exist.pem")

	tests := []struct {
		name          string
		cfg           Config
		env           map[string]string
		wantErrSubstr string
		forbidSubstr  string
	}{
		{"rediss URL with credentials", Config{Addr: "rediss://acluser:supersecret@redis.example.com:6380"}, nil, "REDIS_TLS_ENABLED", "supersecret"},
		{"redis URL scheme", Config{Addr: "redis://redis.example.com:6379/0"}, nil, "must be host:port", ""},
		{"userinfo without scheme", Config{Addr: "user:topsecret@redis.example.com:6379"}, nil, "must be host:port", "topsecret"},
		{"invalid REDIS_TLS_ENABLED", Config{Addr: "redis-service:6379"}, map[string]string{"REDIS_TLS_ENABLED": "yes"}, "invalid REDIS_TLS_ENABLED", ""},
		{"CA file with TLS disabled", Config{Addr: "redis-service:6379"}, map[string]string{"REDIS_TLS_CA_CERT_FILE": invalidCAFile}, "REDIS_TLS_CA_CERT_FILE is set but REDIS_TLS_ENABLED is not true", ""},
		{"server name with TLS disabled", Config{Addr: "redis-service:6379"}, map[string]string{"REDIS_TLS_SERVER_NAME": "redis.internal"}, "REDIS_TLS_SERVER_NAME is set but REDIS_TLS_ENABLED is not true", ""},
		{"missing CA file", Config{Addr: "redis-service:6380"}, map[string]string{"REDIS_TLS_ENABLED": "true", "REDIS_TLS_CA_CERT_FILE": missingCAFile}, "failed to read REDIS_TLS_CA_CERT_FILE", ""},
		{"invalid PEM CA file", Config{Addr: "redis-service:6380"}, map[string]string{"REDIS_TLS_ENABLED": "true", "REDIS_TLS_CA_CERT_FILE": invalidCAFile}, "failed to parse any valid PEM certificates", ""},
		{"empty CA file", Config{Addr: "redis-service:6380"}, map[string]string{"REDIS_TLS_ENABLED": "true", "REDIS_TLS_CA_CERT_FILE": emptyCAFile}, "failed to parse any valid PEM certificates", ""},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			clearRedisEnv(t)
			for k, v := range tc.env {
				t.Setenv(k, v)
			}

			opts, err := LoadOptions(tc.cfg)
			if err == nil {
				t.Fatalf("LoadOptions(%+v) = %+v, nil; want error containing %q", tc.cfg, opts, tc.wantErrSubstr)
			}
			if !strings.Contains(err.Error(), tc.wantErrSubstr) {
				t.Errorf("LoadOptions() error = %q, want substring %q", err.Error(), tc.wantErrSubstr)
			}
			if tc.forbidSubstr != "" && strings.Contains(err.Error(), tc.forbidSubstr) {
				t.Errorf("LoadOptions() error leaked sensitive substring %q: %q", tc.forbidSubstr, err.Error())
			}
		})
	}
}

func TestConstructors_PropagateLoadOptionsError(t *testing.T) {
	clearRedisEnv(t)
	t.Setenv("REDIS_TLS_ENABLED", "not-a-bool")
	cfg := Config{Addr: "redis-service:6380"}

	if c, err := NewClient(cfg); err == nil || c != nil {
		t.Errorf("NewClient() = (%v, %v), want (nil, error)", c, err)
	}
	if p, err := NewPublisher(cfg, "stream"); err == nil || p != nil {
		t.Errorf("NewPublisher() = (%v, %v), want (nil, error)", p, err)
	}
	if c, err := NewConsumer(cfg, "stream", "group", "dlq", 3, time.Second, time.Second, 1); err == nil || c != nil {
		t.Errorf("NewConsumer() = (%v, %v), want (nil, error)", c, err)
	}
}

func TestNewClient_TLSHandshakeWithCustomCA(t *testing.T) {
	bundle := generateTestCertBundle(t, "redis.memorystore.internal")
	lis, err := tls.Listen("tcp", "127.0.0.1:0", &tls.Config{
		MinVersion:   tls.VersionTLS12,
		Certificates: []tls.Certificate{bundle.serverCert},
	})
	if err != nil {
		t.Fatalf("tls.Listen() error = %v", err)
	}
	defer lis.Close()

	go func() {
		for {
			conn, err := lis.Accept()
			if err != nil {
				return
			}
			go serveFakeRESPConn(conn)
		}
	}()

	clearRedisEnv(t)
	t.Setenv("REDIS_TLS_ENABLED", "true")
	t.Setenv("REDIS_TLS_CA_CERT_FILE", bundle.caFile)
	t.Setenv("REDIS_TLS_SERVER_NAME", "redis.memorystore.internal")

	client, err := NewClient(Config{Addr: lis.Addr().String(), ContextTimeoutEnabled: true})
	if err != nil {
		t.Fatalf("NewClient() error = %v", err)
	}
	defer client.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	if err := client.Ping(ctx).Err(); err != nil {
		t.Fatalf("client.Ping() over TLS with custom CA failed: %v", err)
	}
}

// serveFakeRESPConn answers minimal RESP3/RESP2 handshake and PING commands for TLS verification.
func serveFakeRESPConn(conn net.Conn) {
	defer conn.Close()
	reader := bufio.NewReader(conn)
	for {
		line, err := reader.ReadString('\n')
		if err != nil {
			return
		}
		if !strings.HasPrefix(line, "*") {
			continue
		}
		n, err := strconv.Atoi(strings.TrimSpace(line[1:]))
		if err != nil {
			return
		}
		args := make([]string, 0, n)
		for range n {
			lenLine, err := reader.ReadString('\n')
			if err != nil {
				return
			}
			_ = lenLine
			argLine, err := reader.ReadString('\n')
			if err != nil {
				return
			}
			args = append(args, strings.TrimSpace(argLine))
		}
		if len(args) == 0 {
			continue
		}
		switch strings.ToUpper(args[0]) {
		case "HELLO":
			_, _ = conn.Write([]byte("-ERR unknown command 'HELLO'\r\n"))
		case "CLIENT":
			_, _ = conn.Write([]byte("+OK\r\n"))
		case "PING":
			_, _ = conn.Write([]byte("+PONG\r\n"))
		default:
			_, _ = conn.Write([]byte("+OK\r\n"))
		}
	}
}
