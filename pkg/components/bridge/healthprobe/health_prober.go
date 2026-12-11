// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// Package healthprobe implements active network health probing and coordinate
// resolution for XMC components.
package healthprobe

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strings"
	"time"
)

const (
	defaultHealthProbeTimeout = 5 * time.Second
)

// HealthProbeResult contains health probe telemetry and outcome.
type HealthProbeResult struct {
	// Healthy indicates whether the network probe succeeded (HTTP 2xx, TCP connection established,
	// or gRPC health SERVING / UNIMPLEMENTED).
	Healthy bool `json:"healthy"`
	// StatusCode is the HTTP response status code (if an HTTP probe was executed).
	StatusCode int `json:"statusCode,omitempty"`
	// Latency is the measured round-trip probe execution time.
	Latency time.Duration `json:"latency,omitempty"`
	// Message is a human-readable diagnostic message describing probe outcome.
	Message string `json:"message,omitempty"`
}

// HealthProber performs active HTTP, TCP, and gRPC network probes against component endpoints.
type HealthProber interface {
	// Probe dispatches a health probe to target, inferring HTTP, gRPC, or TCP from its scheme prefix.
	Probe(ctx context.Context, target string, timeout time.Duration) (*HealthProbeResult, error)
	// ProbeHTTP executes an HTTP GET health check against targetURL.
	ProbeHTTP(ctx context.Context, targetURL string, timeout time.Duration) (*HealthProbeResult, error)
	// ProbeTCP verifies TCP network socket establishment against address (host:port).
	ProbeTCP(ctx context.Context, address string, timeout time.Duration) (*HealthProbeResult, error)
	// ProbeGRPC calls grpc.health.v1.Health/Check against address ([grpc://]host:port).
	ProbeGRPC(ctx context.Context, address string, timeout time.Duration) (*HealthProbeResult, error)
}

// NetworkHealthProber implements HealthProber for HTTP, TCP, and gRPC network connectivity.
type NetworkHealthProber struct {
	httpClient   *http.Client
	dialer       *net.Dialer
	probeTimeout time.Duration
}

var _ HealthProber = (*NetworkHealthProber)(nil)

// HealthProberOption configures a NetworkHealthProber instance.
type HealthProberOption func(*NetworkHealthProber)

// noRedirect stops an HTTP probe at the first response instead of following its Location header,
// so a probe target cannot send xmc-bridge to another host (for example a login page that answers
// 200 OK).
func noRedirect(*http.Request, []*http.Request) error {
	return http.ErrUseLastResponse
}

// WithHealthHTTPClient sets a custom HTTP client for HTTP health probing. The prober works on its
// own shallow copy and leaves c untouched; a client without a CheckRedirect policy does not follow
// redirects.
func WithHealthHTTPClient(c *http.Client) HealthProberOption {
	return func(p *NetworkHealthProber) {
		if p == nil || c == nil {
			return
		}
		cp := *c
		if cp.CheckRedirect == nil {
			cp.CheckRedirect = noRedirect
		}
		p.httpClient = &cp
	}
}

// WithHealthDialer sets a custom net.Dialer for TCP and gRPC health probing.
func WithHealthDialer(d *net.Dialer) HealthProberOption {
	return func(p *NetworkHealthProber) {
		if p != nil && d != nil {
			p.dialer = d
		}
	}
}

// WithHealthProbeTimeout sets the default probe timeout duration.
func WithHealthProbeTimeout(t time.Duration) HealthProberOption {
	return func(p *NetworkHealthProber) {
		if p != nil && t > 0 {
			p.probeTimeout = t
		}
	}
}

// NewNetworkHealthProber creates a new NetworkHealthProber instance with optional configurations.
func NewNetworkHealthProber(opts ...HealthProberOption) *NetworkHealthProber {
	p := &NetworkHealthProber{
		httpClient:   &http.Client{CheckRedirect: noRedirect},
		dialer:       &net.Dialer{},
		probeTimeout: defaultHealthProbeTimeout,
	}
	for _, opt := range opts {
		if opt != nil {
			opt(p)
		}
	}
	return p
}

// Probe dispatches a health probe by protocol prefix (http://, https://, grpc://, tcp://, or bare
// host:port for TCP). grpcs:// is rejected with ErrGRPCSNotSupported.
func (p *NetworkHealthProber) Probe(ctx context.Context, target string, timeout time.Duration) (*HealthProbeResult, error) {
	if p == nil {
		return nil, errors.New("network health prober is nil")
	}
	trimmed := strings.TrimSpace(target)
	lower := strings.ToLower(trimmed)
	switch {
	case strings.HasPrefix(lower, "http://") || strings.HasPrefix(lower, "https://"):
		return p.ProbeHTTP(ctx, trimmed, timeout)
	case strings.HasPrefix(lower, grpcScheme) || strings.HasPrefix(lower, grpcsScheme):
		return p.ProbeGRPC(ctx, trimmed, timeout)
	case strings.HasPrefix(lower, "tcp://"):
		return p.ProbeTCP(ctx, trimmed[6:], timeout)
	default:
		return p.ProbeTCP(ctx, trimmed, timeout)
	}
}

// effectiveTimeout returns timeout, or the prober's default when timeout is not positive.
func (p *NetworkHealthProber) effectiveTimeout(timeout time.Duration) time.Duration {
	if timeout > 0 {
		return timeout
	}
	if p.probeTimeout > 0 {
		return p.probeTimeout
	}
	return defaultHealthProbeTimeout
}

// probeHTTPClient returns the configured HTTP client, or one that does not follow redirects when the
// prober was built without NewNetworkHealthProber.
func (p *NetworkHealthProber) probeHTTPClient() *http.Client {
	if p.httpClient != nil {
		return p.httpClient
	}
	return &http.Client{CheckRedirect: noRedirect}
}

// transportCause returns the cause of an http.Client.Do failure without the *url.Error wrapper,
// which quotes the request URL together with its query string.
func transportCause(err error) error {
	var urlErr *url.Error
	if errors.As(err, &urlErr) && urlErr.Err != nil {
		return urlErr.Err
	}
	return err
}

// ProbeHTTP executes a bounded HTTP GET probe against targetURL, reading up to 64KB of the response body.
// Its errors and result messages never quote targetURL, which may embed credentials or query tokens;
// callers name the probed address themselves.
func (p *NetworkHealthProber) ProbeHTTP(ctx context.Context, targetURL string, timeout time.Duration) (*HealthProbeResult, error) {
	if p == nil {
		return nil, errors.New("network health prober is nil")
	}
	targetURL = strings.TrimSpace(targetURL)
	if targetURL == "" {
		return nil, errors.New("targetURL must not be empty")
	}
	u, err := url.ParseRequestURI(targetURL)
	if err != nil {
		return nil, errors.New("invalid probe URL")
	}
	if u.User != nil {
		return nil, errors.New("probe URL must not contain userinfo")
	}
	probeCtx, cancel := context.WithTimeout(ctx, p.effectiveTimeout(timeout))
	defer cancel()

	req, err := http.NewRequestWithContext(probeCtx, http.MethodGet, targetURL, nil)
	if err != nil {
		return nil, errors.New("failed to create probe request")
	}
	start := time.Now()
	resp, err := p.probeHTTPClient().Do(req)
	latency := time.Since(start)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return &HealthProbeResult{Healthy: false, Latency: latency, Message: fmt.Sprintf("HTTP probe failed: %v", transportCause(err))}, nil
	}
	defer resp.Body.Close()
	if _, err := io.Copy(io.Discard, io.LimitReader(resp.Body, 64*1024)); err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return &HealthProbeResult{Healthy: false, StatusCode: resp.StatusCode, Latency: time.Since(start), Message: fmt.Sprintf("HTTP body read failed: %v", err)}, nil
	}
	healthy := resp.StatusCode >= http.StatusOK && resp.StatusCode < http.StatusMultipleChoices
	msg := fmt.Sprintf("HTTP %d", resp.StatusCode)
	if !healthy {
		msg = fmt.Sprintf("HTTP %d (unhealthy status)", resp.StatusCode)
	}
	return &HealthProbeResult{Healthy: healthy, StatusCode: resp.StatusCode, Latency: time.Since(start), Message: msg}, nil
}

// ProbeTCP tests TCP network socket connectivity to address (host:port).
func (p *NetworkHealthProber) ProbeTCP(ctx context.Context, address string, timeout time.Duration) (*HealthProbeResult, error) {
	if p == nil {
		return nil, errors.New("network health prober is nil")
	}
	trimmed := strings.TrimSpace(address)
	if len(trimmed) >= 6 && strings.EqualFold(trimmed[:6], "tcp://") {
		tcpCandidate := trimmed[6:]
		if _, _, err := net.SplitHostPort(tcpCandidate); err == nil {
			trimmed = tcpCandidate
		}
	}
	if trimmed == "" {
		return nil, errors.New("address must not be empty")
	}
	if _, _, err := net.SplitHostPort(trimmed); err != nil {
		return nil, fmt.Errorf("invalid TCP address %q: %w", address, err)
	}
	probeCtx, cancel := context.WithTimeout(ctx, p.effectiveTimeout(timeout))
	defer cancel()

	start := time.Now()
	conn, err := p.dialContext(probeCtx, trimmed)
	latency := time.Since(start)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return &HealthProbeResult{Healthy: false, Latency: latency, Message: fmt.Sprintf("TCP dial failed: %v", err)}, nil
	}
	_ = conn.Close()
	return &HealthProbeResult{Healthy: true, Latency: latency, Message: "TCP dial succeeded"}, nil
}
