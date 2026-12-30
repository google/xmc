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

// Package redisclient delayed promotion requires non-cluster Redis >= 6.2; the promoter script
// accesses payload and dedup keys not declared in KEYS.
package redisclient

import (
	"context"
	"fmt"
	"sync"
	"time"

	"github.com/redis/go-redis/v9"
	"xmanager_cloud/internal/logging"
)

const (
	// DefaultPromoteInterval is the default polling interval for DelayedPromoter.
	DefaultPromoteInterval = 1 * time.Second
	// DefaultPromoteBatchSize is the default maximum number of entries promoted per Lua call.
	DefaultPromoteBatchSize int64 = 100
	// DefaultWaitingTTL is the default expiry for the per-study waiting marker set on promotion.
	DefaultWaitingTTL = 10 * time.Minute
)

// promoteDelayedScript atomically moves due entries (score <= server TIME in ms) from the
// per-stream ZSET into the target Redis stream, setting each promoted entry's waiting marker
// (with a PX expiry) and removing its ZSET member, payload key, and dedup key in the same atomic
// script. Entries with expired payloads are dropped without setting the waiting marker.
// Returns {promotedCount, expiredMember1, ...}.
// KEYS: [zsetKey, streamName]
// ARGV: [payloadPrefix, dedupPrefix, batchLimit, maxLen, waitingPrefix, waitingTTLMs]
var promoteDelayedScript = redis.NewScript(`
local t = redis.call('TIME')
local nowMs = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local members = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', nowMs, 'LIMIT', 0, tonumber(ARGV[3]))
local res = {0}
for _, member in ipairs(members) do
	local payloadKey = ARGV[1] .. member
	local dedupKey = ARGV[2] .. member
	local data = redis.call('GET', payloadKey)
	if data then
		redis.call('XADD', KEYS[2], 'MAXLEN', '~', ARGV[4], '*', 'data', data, 'failedAttempts', '0')
		redis.call('SET', ARGV[5] .. member, '1', 'PX', tonumber(ARGV[6]))
		res[1] = res[1] + 1
	else
		table.insert(res, member)
	end
	redis.call('ZREM', KEYS[1], member)
	redis.call('DEL', payloadKey)
	redis.call('DEL', dedupKey)
end
return res
`)

// DelayedPromoterConfig configures a DelayedPromoter. Zero values use defaults.
type DelayedPromoterConfig struct {
	PollInterval time.Duration
	BatchSize    int64
	WaitingTTL   time.Duration
}

// DelayedPromoter polls a per-stream delayed ZSET and atomically promotes due entries into the
// target stream. It is safe to run concurrently on every replica without leader election.
// Non-cluster Redis >= 6.2 only; the promoter script accesses keys not declared in KEYS.
type DelayedPromoter struct {
	client       Client
	streamName   string
	pollInterval time.Duration
	batchSize    int64
	waitingTTL   time.Duration

	mu     sync.Mutex
	cancel context.CancelFunc
	wg     sync.WaitGroup
}

// NewDelayedPromoter creates a DelayedPromoter for streamName using client.
func NewDelayedPromoter(client Client, streamName string, cfg DelayedPromoterConfig) *DelayedPromoter {
	p := &DelayedPromoter{
		client:       client,
		streamName:   streamName,
		pollInterval: DefaultPromoteInterval,
		batchSize:    DefaultPromoteBatchSize,
		waitingTTL:   DefaultWaitingTTL,
	}
	if cfg.PollInterval > 0 {
		p.pollInterval = cfg.PollInterval
	}
	if cfg.BatchSize > 0 {
		p.batchSize = cfg.BatchSize
	}
	if cfg.WaitingTTL > 0 {
		p.waitingTTL = cfg.WaitingTTL
	}
	return p
}

// Start launches the promoter background loop until ctx is cancelled or Stop is called.
func (p *DelayedPromoter) Start(ctx context.Context) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.cancel != nil {
		return
	}
	loopCtx, cancel := context.WithCancel(ctx)
	p.cancel = cancel
	p.wg.Add(1)
	go func() {
		defer p.wg.Done()
		p.run(loopCtx)
	}()
}

// Stop signals the promoter loop to stop without waiting for it to exit.
func (p *DelayedPromoter) Stop() {
	p.mu.Lock()
	cancel := p.cancel
	p.mu.Unlock()
	if cancel != nil {
		cancel()
	}
}

// Wait blocks until the promoter background loop has exited.
func (p *DelayedPromoter) Wait() {
	p.wg.Wait()
}

// promoteOnce executes one atomic promotion batch and returns the number of entries promoted.
func (p *DelayedPromoter) promoteOnce(ctx context.Context) (int64, error) {
	promoted, _, err := p.promoteBatch(ctx)
	return promoted, err
}

func (p *DelayedPromoter) promoteBatch(ctx context.Context) (int64, int64, error) {
	scripter, err := validateDelayedClient(p.client, p.streamName)
	if err != nil {
		return 0, 0, err
	}
	keys := []string{delayedZSetKey(p.streamName), p.streamName}
	args := []any{
		delayedPayloadPrefix(p.streamName),
		delayedDedupPrefix(p.streamName),
		p.batchSize,
		DefaultMaxLen,
		delayedWaitingPrefix(p.streamName),
		max(p.waitingTTL.Milliseconds(), 1),
	}
	raw, err := promoteDelayedScript.Run(ctx, scripter, keys, args...).Slice()
	if err != nil {
		return 0, 0, fmt.Errorf("failed to promote delayed messages for stream %s: %w", p.streamName, err)
	}
	if len(raw) == 0 {
		return 0, 0, nil
	}
	promoted, _ := raw[0].(int64)
	for _, item := range raw[1:] {
		if member, ok := item.(string); ok {
			logging.Warn(ctx, "Dropped delayed message with expired payload", "stream", p.streamName, "member", member)
		}
	}
	return promoted, int64(len(raw) - 1), nil
}

func (p *DelayedPromoter) run(ctx context.Context) {
	ticker := time.NewTicker(p.pollInterval)
	defer ticker.Stop()

	for {
		p.drainDue(ctx)
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func (p *DelayedPromoter) drainDue(ctx context.Context) {
	for {
		if ctx.Err() != nil {
			return
		}
		promoted, expired, err := p.promoteBatch(ctx)
		if err != nil {
			if ctx.Err() == nil {
				logging.Warn(ctx, "Failed to promote delayed messages", "stream", p.streamName, "error", err)
			}
			return
		}
		if promoted+expired < p.batchSize {
			return
		}
	}
}
