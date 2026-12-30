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

// Package redisclient delayed scheduling requires non-cluster Redis >= 6.2 (matching the consumer
// path's XAUTOCLAIM requirement).
package redisclient

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/redis/go-redis/v9"
)

const delayedSafetyTTLSeconds = 86400

// DelayedEnqueueStatus reports the outcome of AddDelayedMessageIfIdle.
type DelayedEnqueueStatus string

const (
	// DelayedEnqueueEnqueued indicates a new delayed message was scheduled.
	DelayedEnqueueEnqueued DelayedEnqueueStatus = "enqueued"
	// DelayedEnqueueAlreadyDelayed indicates a delayed message is already pending for dedupKey.
	DelayedEnqueueAlreadyDelayed DelayedEnqueueStatus = "delayed"
	// DelayedEnqueueAlreadyWaiting indicates a promoted message is already waiting in the stream for dedupKey.
	DelayedEnqueueAlreadyWaiting DelayedEnqueueStatus = "waiting"
	// DelayedEnqueueLocked indicates the caller-supplied lock key is currently held.
	DelayedEnqueueLocked DelayedEnqueueStatus = "locked"
)

var (
	// addDelayedScript atomically checks first-wins dedup, reads the server clock via TIME,
	// stores the payload and dedup key with a delay + 24h safety TTL, and adds the dedupKey
	// to the per-stream ZSET with score = due ms.
	// KEYS: [zsetKey, payloadKey, dedupKey]
	// ARGV: [delayMs, dedupMember, data, safetyTTLSeconds]
	addDelayedScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[3]) == 1 then
	return 0
end
local t = redis.call('TIME')
local nowMs = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local dueMs = nowMs + tonumber(ARGV[1])
local ttlSecs = math.ceil(tonumber(ARGV[1]) / 1000) + tonumber(ARGV[4])
redis.call('SET', KEYS[3], '1', 'EX', ttlSecs)
redis.call('SET', KEYS[2], ARGV[3], 'EX', ttlSecs)
redis.call('ZADD', KEYS[1], dueMs, ARGV[2])
return 1
`)

	// addDelayedIfIdleScript atomically checks lock, pending delayed dedup, and stream waiting
	// markers before scheduling a delayed message. Returns 3 (locked), 1 (already delayed),
	// 2 (already waiting), or 0 (enqueued).
	// KEYS: [zsetKey, payloadKey, dedupKey, waitingKey, lockKey]
	// ARGV: [delayMs, dedupMember, data, safetyTTLSeconds]
	addDelayedIfIdleScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[5]) == 1 then
	return 3
end
if redis.call('EXISTS', KEYS[3]) == 1 then
	return 1
end
if redis.call('EXISTS', KEYS[4]) == 1 then
	return 2
end
local t = redis.call('TIME')
local nowMs = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local dueMs = nowMs + tonumber(ARGV[1])
local ttlSecs = math.ceil(tonumber(ARGV[1]) / 1000) + tonumber(ARGV[4])
redis.call('SET', KEYS[3], '1', 'EX', ttlSecs)
redis.call('SET', KEYS[2], ARGV[3], 'EX', ttlSecs)
redis.call('ZADD', KEYS[1], dueMs, ARGV[2])
return 0
`)

	// postponeDelayedScript atomically postpones an already-pending dedupKey to at least
	// now+minDelay (refreshing payload and dedup TTLs), heals an orphaned dedup key or missing
	// payload by re-inserting, and leaves entries already due at or after now+minDelay untouched.
	// KEYS: [zsetKey, payloadKey, dedupKey]
	// ARGV: [minDelayMs, dedupMember, data, safetyTTLSeconds]
	postponeDelayedScript = redis.NewScript(`
local t = redis.call('TIME')
local nowMs = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local dueMs = nowMs + tonumber(ARGV[1])
local ttlSecs = math.ceil(tonumber(ARGV[1]) / 1000) + tonumber(ARGV[4])
local cur = redis.call('ZSCORE', KEYS[1], ARGV[2])
if not cur or redis.call('EXISTS', KEYS[2]) == 0 then
	redis.call('SET', KEYS[3], '1', 'EX', ttlSecs)
	redis.call('SET', KEYS[2], ARGV[3], 'EX', ttlSecs)
	redis.call('ZADD', KEYS[1], dueMs, ARGV[2])
	return 1
end
if tonumber(cur) < dueMs then
	redis.call('ZADD', KEYS[1], dueMs, ARGV[2])
	redis.call('EXPIRE', KEYS[3], ttlSecs)
	redis.call('EXPIRE', KEYS[2], ttlSecs)
	return 1
end
return 0
`)

	// cancelDelayedScript atomically removes a pending delayed message's ZSET member, payload key,
	// and dedup key. Returns 1 if any key or member was removed, else 0.
	// KEYS: [zsetKey, payloadKey, dedupKey]
	// ARGV: [dedupMember]
	cancelDelayedScript = redis.NewScript(`
local removed = redis.call('ZREM', KEYS[1], ARGV[1])
local delPayload = redis.call('DEL', KEYS[2])
local delDedup = redis.call('DEL', KEYS[3])
if removed > 0 or delPayload > 0 or delDedup > 0 then
	return 1
end
return 0
`)
)

// DelayedPublisherClient schedules, postpones, and cancels delayed messages for a single Redis stream.
// Requires non-cluster Redis >= 6.2.
type DelayedPublisherClient struct {
	baseManager
}

// NewDelayedPublisherWithClient creates a DelayedPublisherClient reusing an existing Redis client.
func NewDelayedPublisherWithClient(client Client, streamName string) *DelayedPublisherClient {
	return &DelayedPublisherClient{baseManager: baseManager{Client: client, StreamName: streamName}}
}

// AddDelayedMessage schedules data to be delivered to the target stream after delay, deduplicated
// by dedupKey using first-wins semantics. If dedupKey is already pending, it returns (false, nil)
// and leaves the existing scheduled message untouched.
func (p *DelayedPublisherClient) AddDelayedMessage(ctx context.Context, data string, delay time.Duration, dedupKey string) (bool, error) {
	return p.runDelayedScript(ctx, addDelayedScript, data, delay, dedupKey)
}

// AddDelayedMessageIfIdle atomically schedules data after delay only when lockKey is absent,
// dedupKey has no pending delayed message, and dedupKey has no waiting marker in the stream.
func (p *DelayedPublisherClient) AddDelayedMessageIfIdle(ctx context.Context, data string, delay time.Duration, dedupKey, lockKey string) (DelayedEnqueueStatus, error) {
	if err := validateDelayedInputs(data, delay, dedupKey); err != nil {
		return "", err
	}
	if lockKey == "" {
		return "", errors.New("lockKey must not be empty")
	}
	scripter, err := validateDelayedClient(p.Client, p.StreamName)
	if err != nil {
		return "", err
	}
	keys := []string{
		delayedZSetKey(p.StreamName),
		delayedPayloadKey(p.StreamName, dedupKey),
		delayedDedupKey(p.StreamName, dedupKey),
		delayedWaitingKey(p.StreamName, dedupKey),
		lockKey,
	}
	res, err := addDelayedIfIdleScript.Run(ctx, scripter, keys, delay.Milliseconds(), dedupKey, data, delayedSafetyTTLSeconds).Int64()
	if err != nil {
		return "", fmt.Errorf("failed to conditionally schedule delayed message on stream %s: %w", p.StreamName, err)
	}
	switch res {
	case 0:
		return DelayedEnqueueEnqueued, nil
	case 1:
		return DelayedEnqueueAlreadyDelayed, nil
	case 2:
		return DelayedEnqueueAlreadyWaiting, nil
	case 3:
		return DelayedEnqueueLocked, nil
	default:
		return "", fmt.Errorf("unexpected conditional schedule status %d on stream %s", res, p.StreamName)
	}
}

// ClearWaiting removes the stream waiting marker for dedupKey.
func (p *DelayedPublisherClient) ClearWaiting(ctx context.Context, dedupKey string) error {
	if err := validateDedupKey(dedupKey); err != nil {
		return err
	}
	if isNilDelayedClient(p.Client) {
		return errors.New("redis client is nil")
	}
	if p.StreamName == "" {
		return errors.New("stream name must not be empty")
	}
	if err := p.Client.Del(ctx, delayedWaitingKey(p.StreamName, dedupKey)).Err(); err != nil {
		return fmt.Errorf("failed to clear waiting marker on stream %s: %w", p.StreamName, err)
	}
	return nil
}

// PostponeDelayedMessage ensures a pending delayed message for dedupKey is due no earlier than
// now + minDelay (refreshing payload/dedup TTLs when moved later), or heals/inserts it if the
// ZSET member or payload key is missing.
func (p *DelayedPublisherClient) PostponeDelayedMessage(ctx context.Context, data string, minDelay time.Duration, dedupKey string) (bool, error) {
	return p.runDelayedScript(ctx, postponeDelayedScript, data, minDelay, dedupKey)
}

// CancelDelayedMessage atomically removes a pending delayed message's ZSET member, payload key,
// and dedup key for dedupKey. It returns (true, nil) if any pending state was removed, or
// (false, nil) if nothing was pending.
func (p *DelayedPublisherClient) CancelDelayedMessage(ctx context.Context, dedupKey string) (bool, error) {
	if err := validateDedupKey(dedupKey); err != nil {
		return false, err
	}
	scripter, err := validateDelayedClient(p.Client, p.StreamName)
	if err != nil {
		return false, err
	}
	keys := []string{delayedZSetKey(p.StreamName), delayedPayloadKey(p.StreamName, dedupKey), delayedDedupKey(p.StreamName, dedupKey)}
	res, err := cancelDelayedScript.Run(ctx, scripter, keys, dedupKey).Int64()
	if err != nil {
		return false, fmt.Errorf("failed to cancel delayed message on stream %s: %w", p.StreamName, err)
	}
	return res == 1, nil
}

func (p *DelayedPublisherClient) runDelayedScript(ctx context.Context, script *redis.Script, data string, delay time.Duration, dedupKey string) (bool, error) {
	if err := validateDelayedInputs(data, delay, dedupKey); err != nil {
		return false, err
	}
	scripter, err := validateDelayedClient(p.Client, p.StreamName)
	if err != nil {
		return false, err
	}
	keys := []string{delayedZSetKey(p.StreamName), delayedPayloadKey(p.StreamName, dedupKey), delayedDedupKey(p.StreamName, dedupKey)}
	res, err := script.Run(ctx, scripter, keys, delay.Milliseconds(), dedupKey, data, delayedSafetyTTLSeconds).Int64()
	if err != nil {
		return false, fmt.Errorf("failed to schedule delayed message on stream %s: %w", p.StreamName, err)
	}
	return res == 1, nil
}

func validateDelayedClient(client Client, streamName string) (redis.Scripter, error) {
	if isNilDelayedClient(client) {
		return nil, errors.New("redis client is nil")
	}
	if streamName == "" {
		return nil, errors.New("stream name must not be empty")
	}
	scripter, ok := client.(redis.Scripter)
	if !ok {
		return nil, errors.New("redis client does not implement redis.Scripter")
	}
	return scripter, nil
}

func isNilDelayedClient(client Client) bool {
	if client == nil {
		return true
	}
	c, ok := client.(*redis.Client)
	return ok && c == nil
}

func validateDedupKey(dedupKey string) error {
	if dedupKey == "" {
		return errors.New("dedupKey must not be empty")
	}
	return nil
}

func validateDelayedInputs(data string, delay time.Duration, dedupKey string) error {
	if err := validateDedupKey(dedupKey); err != nil {
		return err
	}
	if delay < 0 {
		return errors.New("delay must not be negative")
	}
	if data == "" {
		return errors.New("data must not be empty")
	}
	return nil
}

func delayedZSetKey(stream string) string       { return "delayed:" + stream + ":zset" }
func delayedPayloadPrefix(stream string) string { return "delayed:" + stream + ":payload:" }
func delayedPayloadKey(stream, dedupKey string) string {
	return delayedPayloadPrefix(stream) + dedupKey
}
func delayedDedupPrefix(stream string) string        { return "delayed:" + stream + ":dedup:" }
func delayedDedupKey(stream, dedupKey string) string { return delayedDedupPrefix(stream) + dedupKey }
func delayedWaitingPrefix(stream string) string      { return "delayed:" + stream + ":waiting:" }
func delayedWaitingKey(stream, dedupKey string) string {
	return delayedWaitingPrefix(stream) + dedupKey
}
