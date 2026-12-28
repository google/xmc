// Copyright 2025 Google LLC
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
// Package redisclient is a prototype implementation of the message queueing system that is meant
// to replace Cloud Tasks in the current design.
package redisclient

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"fmt"
	"os"
	"strconv"
	"strings"
	"time"

	"xmanager_cloud/internal/logging"

	"github.com/redis/go-redis/v9"
)

// TaskResult is the return type of TaskHandler.
type TaskResult struct {
	// Whether the task was run successfully.
	WasRunSuccessful bool
	// Whether the task should be retried.
	ShouldBeRetried bool
	Error           error
}

// Config holds all of the necessary pieces to connect to Redis instance.
type Config struct {
	Addr string
	// ContextTimeoutEnabled makes socket reads and writes honor the deadline of the command's
	// context instead of the client's fixed read and write timeouts. Off by default.
	ContextTimeoutEnabled bool
}

// Publisher is an interface for publishing messages to Redis.
type Publisher interface {
	AddMessage(ctx context.Context, data string, failedAttempts string) error
	// AddMessages adds new messages in a single pipelined round trip and returns one error per
	// message, nil for the messages that were added. A non-nil error does not guarantee the message
	// was not added: the reply may be lost after Redis applied the XADD, and go-redis may retry the
	// pipeline, so consumers must tolerate duplicates.
	AddMessages(ctx context.Context, data []string) []error
	// BacklogLength returns the number of unprocessed messages for the consumer group on the
	// publisher's stream, exact below maxThreshold and capped just above it.
	BacklogLength(ctx context.Context, group string, maxThreshold int) (int64, error)
	Ping(ctx context.Context) error
	Close(ctx context.Context) error
}

// Consumer is an interface for consuming messages from Redis.
type Consumer interface {
	InitializeClient(ctx context.Context)
	StartWorker(ctx context.Context, workerID string)
	RunCleanup(ctx context.Context, workerID string)
	SetTaskHandler(taskHandler func(ctx context.Context, workerID string, data string) TaskResult)
	ExtendClaim(ctx context.Context) error
	Ping(ctx context.Context) error
	Close(ctx context.Context) error
}

// Client is the subset of go-redis commands used by this package. *redis.Client satisfies it.
type Client interface {
	Ping(ctx context.Context) *redis.StatusCmd
	Close() error
	Del(ctx context.Context, keys ...string) *redis.IntCmd
	FlushAll(ctx context.Context) *redis.StatusCmd
	XAdd(ctx context.Context, a *redis.XAddArgs) *redis.StringCmd
	XAck(ctx context.Context, stream, group string, ids ...string) *redis.IntCmd
	XClaim(ctx context.Context, a *redis.XClaimArgs) *redis.XMessageSliceCmd
	XAutoClaim(ctx context.Context, a *redis.XAutoClaimArgs) *redis.XAutoClaimCmd
	XGroupCreateMkStream(ctx context.Context, stream, group, start string) *redis.StatusCmd
	XReadGroup(ctx context.Context, a *redis.XReadGroupArgs) *redis.XStreamSliceCmd
	XPendingExt(ctx context.Context, a *redis.XPendingExtArgs) *redis.XPendingExtCmd
	XLen(ctx context.Context, stream string) *redis.IntCmd
	XRange(ctx context.Context, stream, start, stop string) *redis.XMessageSliceCmd
	XRangeN(ctx context.Context, stream, start, stop string, count int64) *redis.XMessageSliceCmd
	XInfoGroups(ctx context.Context, key string) *redis.XInfoGroupsCmd
	Pipelined(ctx context.Context, fn func(redis.Pipeliner) error) ([]redis.Cmder, error)
}

type baseManager struct {
	Client
	StreamName string
}

// PublisherClient is an extension of baseManager that allows publishing messages to Redis.
type PublisherClient struct {
	baseManager
}

// ConsumerClient is an extension of baseManager that allows consuming messages from Redis.
type ConsumerClient struct {
	baseManager
	GroupName               string
	MaxRetries              int
	DLQStreamName           string
	ProcessTimeout          time.Duration
	AbandonedMessageTimeout time.Duration
	TaskHandler             func(ctx context.Context, workerID string, data string) TaskResult
	ReadBatchSize           int64
}

// Ping checks the health of the Redis connection.
func (b *baseManager) Ping(ctx context.Context) error {
	if b.Client == nil {
		return fmt.Errorf("redis client is nil")
	}
	return b.Client.Ping(ctx).Err()
}

func validateAddr(addr string) error {
	if strings.Contains(addr, "://") || strings.ContainsAny(addr, "@/") {
		return fmt.Errorf("invalid redis address: must be host:port without a URL scheme, path, or embedded credentials; configure TLS via REDIS_TLS_ENABLED and credentials via REDIS_PASSWORD/REDIS_USERNAME")
	}
	return nil
}

func parseTLSEnabled(raw string) (bool, error) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return false, nil
	}
	enabled, err := strconv.ParseBool(trimmed)
	if err != nil {
		return false, fmt.Errorf("invalid REDIS_TLS_ENABLED value %q: %w", raw, err)
	}
	return enabled, nil
}

func loadCACertPool(caCertFile string) (*x509.CertPool, error) {
	caPEM, err := os.ReadFile(caCertFile)
	if err != nil {
		return nil, fmt.Errorf("failed to read REDIS_TLS_CA_CERT_FILE %q: %w", caCertFile, err)
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(caPEM) {
		return nil, fmt.Errorf("failed to parse any valid PEM certificates from REDIS_TLS_CA_CERT_FILE %q", caCertFile)
	}
	return pool, nil
}

func loadTLSConfig() (*tls.Config, error) {
	tlsEnabled, err := parseTLSEnabled(os.Getenv("REDIS_TLS_ENABLED"))
	if err != nil {
		return nil, err
	}
	caCertFile := strings.TrimSpace(os.Getenv("REDIS_TLS_CA_CERT_FILE"))
	serverName := strings.TrimSpace(os.Getenv("REDIS_TLS_SERVER_NAME"))
	if !tlsEnabled {
		if caCertFile != "" {
			return nil, fmt.Errorf("REDIS_TLS_CA_CERT_FILE is set but REDIS_TLS_ENABLED is not true")
		}
		if serverName != "" {
			return nil, fmt.Errorf("REDIS_TLS_SERVER_NAME is set but REDIS_TLS_ENABLED is not true")
		}
		return nil, nil
	}
	tlsConfig := &tls.Config{
		MinVersion: tls.VersionTLS12,
		ServerName: serverName,
	}
	if caCertFile != "" {
		pool, err := loadCACertPool(caCertFile)
		if err != nil {
			return nil, err
		}
		tlsConfig.RootCAs = pool
	}
	return tlsConfig, nil
}

// LoadOptions builds validated go-redis client options from redisConfig and environment variables
// (REDIS_PASSWORD, REDIS_USERNAME, REDIS_TLS_ENABLED, REDIS_TLS_CA_CERT_FILE, REDIS_TLS_SERVER_NAME).
func LoadOptions(redisConfig Config) (*redis.Options, error) {
	if err := validateAddr(redisConfig.Addr); err != nil {
		return nil, err
	}
	tlsConfig, err := loadTLSConfig()
	if err != nil {
		return nil, err
	}
	options := &redis.Options{
		Addr:                  redisConfig.Addr,
		ContextTimeoutEnabled: redisConfig.ContextTimeoutEnabled,
		TLSConfig:             tlsConfig,
	}
	if username := os.Getenv("REDIS_USERNAME"); username != "" {
		options.Username = username
	}
	if password := os.Getenv("REDIS_PASSWORD"); password != "" {
		options.Password = password
	} else {
		logging.Warn(context.Background(), "Redis password environment variable is empty")
	}
	return options, nil
}

// NewClient returns a new *redis.Client configured with validated options for the given Config.
func NewClient(redisConfig Config) (*redis.Client, error) {
	options, err := LoadOptions(redisConfig)
	if err != nil {
		return nil, err
	}
	return redis.NewClient(options), nil
}
