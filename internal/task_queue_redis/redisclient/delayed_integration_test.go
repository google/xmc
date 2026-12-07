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
	"bytes"
	"context"
	"fmt"
	"log/slog"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
	"github.com/testcontainers/testcontainers-go"
	"github.com/testcontainers/testcontainers-go/wait"
	"xmanager_cloud/internal/logging"
)

const (
	redisTestAddrEnv = "REDIS_TEST_ADDR"
	redisImage       = "redis:6-alpine"
	redisPort        = "6379/tcp"
)

var sharedRedisAddr = sync.OnceValues(startRedisServer)

func startRedisServer() (string, error) {
	if addr := strings.TrimSpace(os.Getenv(redisTestAddrEnv)); addr != "" {
		return addr, nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()
	c, err := testcontainers.GenericContainer(ctx, testcontainers.GenericContainerRequest{
		ContainerRequest: testcontainers.ContainerRequest{
			Image:        redisImage,
			ExposedPorts: []string{redisPort},
			WaitingFor:   wait.ForLog("Ready to accept connections"),
		},
		Started: true,
	})
	if err != nil {
		return "", err
	}
	host, err := c.Host(ctx)
	if err != nil {
		return "", err
	}
	port, err := c.MappedPort(ctx, redisPort)
	if err != nil {
		return "", err
	}
	return fmt.Sprintf("%s:%s", host, port.Port()), nil
}

func setupRealRedis(t *testing.T) (*redis.Client, string) {
	t.Helper()
	addr, err := sharedRedisAddr()
	if err != nil {
		t.Fatalf("failed to start real-Redis container: %v", err)
	}
	client := redis.NewClient(&redis.Options{Addr: addr})
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := client.Ping(ctx).Err(); err != nil {
		_ = client.Close()
		t.Fatalf("ping real-Redis at %s failed: %v", addr, err)
	}
	stream := fmt.Sprintf("test-delayed-%s-%d", strings.ReplaceAll(t.Name(), "/", "-"), time.Now().UnixNano())
	t.Cleanup(func() {
		cleanupCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = client.Del(cleanupCtx, stream, delayedZSetKey(stream)).Err()
		_ = client.Close()
	})
	return client, stream
}

func TestRealRedis_DelayAccuracyAndKeyRelease(t *testing.T) {
	client, stream := setupRealRedis(t)
	ctx := context.Background()
	pub := NewDelayedPublisherWithClient(client, stream)
	promoter := NewDelayedPromoter(client, stream, DelayedPromoterConfig{PollInterval: 50 * time.Millisecond})

	// Schedule with 350ms delay.
	scheduled, err := pub.AddDelayedMessage(ctx, `{"tick":1}`, 350*time.Millisecond, "42")
	if err != nil || !scheduled {
		t.Fatalf("AddDelayedMessage() = (%v, %v), want (true, nil)", scheduled, err)
	}

	// Verify safety TTL (delay + 24h) on dedup and payload keys.
	for _, key := range []string{delayedDedupKey(stream, "42"), delayedPayloadKey(stream, "42")} {
		ttl, err := client.TTL(ctx, key).Result()
		if err != nil {
			t.Fatalf("TTL(%s) error = %v", key, err)
		}
		if ttl < 23*time.Hour || ttl > 25*time.Hour {
			t.Fatalf("TTL(%s) = %v, want ~24h", key, ttl)
		}
	}

	// Verify score is anchored to Redis server TIME.
	serverTime, err := client.Time(ctx).Result()
	if err != nil {
		t.Fatalf("TIME error = %v", err)
	}
	score, err := client.ZScore(ctx, delayedZSetKey(stream), "42").Result()
	if err != nil {
		t.Fatalf("ZScore() error = %v", err)
	}
	serverMs := float64(serverTime.UnixMilli())
	if score < serverMs-100 || score > serverMs+1000 {
		t.Fatalf("ZSET score = %v, expected near serverMs+350 (%v)", score, serverMs+350)
	}

	// Before due time, promotion moves nothing.
	promoted, err := promoter.promoteOnce(ctx)
	if err != nil || promoted != 0 {
		t.Fatalf("early promoteOnce() = (%d, %v), want (0, nil)", promoted, err)
	}

	// Wait past due time and promote.
	time.Sleep(450 * time.Millisecond)
	promoted, err = promoter.promoteOnce(ctx)
	if err != nil || promoted != 1 {
		t.Fatalf("due promoteOnce() = (%d, %v), want (1, nil)", promoted, err)
	}

	// Dedup key is released upon promotion, so re-adding succeeds.
	scheduled, err = pub.AddDelayedMessage(ctx, `{"tick":2}`, 10*time.Millisecond, "42")
	if err != nil || !scheduled {
		t.Fatalf("re-add after promotion = (%v, %v), want (true, nil)", scheduled, err)
	}
}

func TestRealRedis_FirstWinsDedupConcurrent(t *testing.T) {
	client, stream := setupRealRedis(t)
	ctx := context.Background()
	pub := NewDelayedPublisherWithClient(client, stream)

	const callers = 16
	var wg sync.WaitGroup
	var won atomic.Int32
	for i := 0; i < callers; i++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			ok, err := pub.AddDelayedMessage(ctx, fmt.Sprintf(`{"caller":%d}`, id), time.Second, "study-1")
			if err != nil {
				t.Errorf("caller %d AddDelayedMessage() error = %v", id, err)
				return
			}
			if ok {
				won.Add(1)
			}
		}(i)
	}
	wg.Wait()

	if got := won.Load(); got != 1 {
		t.Fatalf("concurrent callers won = %d, want exactly 1", got)
	}
}

func TestRealRedis_ConsumerRoundTrip(t *testing.T) {
	client, stream := setupRealRedis(t)
	addr, _ := sharedRedisAddr()
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()

	group := "test-group"
	dlq := stream + "-dlq"
	consumer := NewConsumer(Config{Addr: addr, ContextTimeoutEnabled: true}, stream, group, dlq, 3, 5*time.Second, 10*time.Second, 10)
	consumer.InitializeClient(ctx)

	received := make(chan string, 1)
	consumer.SetTaskHandler(func(_ context.Context, _ string, data string) TaskResult {
		select {
		case received <- data:
		default:
		}
		return TaskResult{WasRunSuccessful: true}
	})
	var workerWG sync.WaitGroup
	workerWG.Add(1)
	go func() {
		defer workerWG.Done()
		consumer.StartWorker(ctx, "worker-1")
	}()
	defer func() {
		cancel()
		workerWG.Wait()
		_ = consumer.Close(context.Background())
	}()

	pub := NewDelayedPublisherWithClient(client, stream)
	promoter := NewDelayedPromoter(client, stream, DelayedPromoterConfig{PollInterval: 30 * time.Millisecond})
	promoter.Start(ctx)
	defer func() {
		promoter.Stop()
		promoter.Wait()
	}()

	const wantPayload = `{"experiment":"experiments/42"}`
	scheduled, err := pub.AddDelayedMessage(ctx, wantPayload, 80*time.Millisecond, "42")
	if err != nil || !scheduled {
		t.Fatalf("AddDelayedMessage() = (%v, %v), want (true, nil)", scheduled, err)
	}

	select {
	case got := <-received:
		if got != wantPayload {
			t.Fatalf("consumed payload = %q, want %q", got, wantPayload)
		}
	case <-ctx.Done():
		t.Fatalf("timed out waiting for promoted message to be consumed")
	}
}

func TestRealRedis_ExpiredPayloadIsDroppedAndDedupReleased(t *testing.T) {
	client, stream := setupRealRedis(t)
	var logBuf bytes.Buffer
	logger := slog.New(slog.NewTextHandler(&logBuf, &slog.HandlerOptions{Level: slog.LevelWarn}))
	ctx := logging.WithLogger(context.Background(), logger)

	pub := NewDelayedPublisherWithClient(client, stream)
	promoter := NewDelayedPromoter(client, stream, DelayedPromoterConfig{})

	const payload = `{"secret_payload":"do_not_log"}`
	scheduled, err := pub.AddDelayedMessage(ctx, payload, 50*time.Millisecond, "expired-42")
	if err != nil || !scheduled {
		t.Fatalf("AddDelayedMessage() = (%v, %v), want (true, nil)", scheduled, err)
	}
	// Simulate payload key expiration while ZSET member and dedup key remain.
	if err := client.Del(ctx, delayedPayloadKey(stream, "expired-42")).Err(); err != nil {
		t.Fatalf("Del(payload) error = %v", err)
	}

	time.Sleep(100 * time.Millisecond)
	promoted, err := promoter.promoteOnce(ctx)
	if err != nil || promoted != 0 {
		t.Fatalf("promoteOnce() = (%d, %v), want (0, nil)", promoted, err)
	}

	if n, err := client.ZCard(ctx, delayedZSetKey(stream)).Result(); err != nil || n != 0 {
		t.Fatalf("ZCard = (%d, %v), want (0, nil)", n, err)
	}
	if exists, err := client.Exists(ctx, delayedDedupKey(stream, "expired-42")).Result(); err != nil || exists != 0 {
		t.Fatalf("dedup key Exists = (%d, %v), want (0, nil)", exists, err)
	}
	if n, err := client.XLen(ctx, stream).Result(); err != nil || n != 0 {
		t.Fatalf("XLen = (%d, %v), want (0, nil)", n, err)
	}
	logs := logBuf.String()
	if !strings.Contains(logs, "expired-42") {
		t.Fatalf("warning logs %q missing member id", logs)
	}
	if strings.Contains(logs, "do_not_log") {
		t.Fatalf("warning logs %q leaked payload", logs)
	}
}

func TestRealRedis_PostponeDelayedMessage(t *testing.T) {
	client, stream := setupRealRedis(t)
	ctx := context.Background()
	pub := NewDelayedPublisherWithClient(client, stream)
	promoter := NewDelayedPromoter(client, stream, DelayedPromoterConfig{})

	// 1. Schedule initial 100ms tick, then postpone to 450ms: ZSCORE increases and TTLs refresh.
	if ok, err := pub.AddDelayedMessage(ctx, `{"tick":1}`, 100*time.Millisecond, "42"); err != nil || !ok {
		t.Fatalf("AddDelayedMessage() = (%v, %v), want (true, nil)", ok, err)
	}
	scoreBefore, err := client.ZScore(ctx, delayedZSetKey(stream), "42").Result()
	if err != nil {
		t.Fatalf("ZScore before error = %v", err)
	}
	if ok, err := pub.PostponeDelayedMessage(ctx, `{"tick":1}`, 450*time.Millisecond, "42"); err != nil || !ok {
		t.Fatalf("PostponeDelayedMessage(longer) = (%v, %v), want (true, nil)", ok, err)
	}
	scoreAfter, err := client.ZScore(ctx, delayedZSetKey(stream), "42").Result()
	if err != nil {
		t.Fatalf("ZScore after error = %v", err)
	}
	if scoreAfter <= scoreBefore {
		t.Fatalf("ZScore did not increase: before=%v after=%v", scoreBefore, scoreAfter)
	}
	for _, key := range []string{delayedDedupKey(stream, "42"), delayedPayloadKey(stream, "42")} {
		ttl, err := client.TTL(ctx, key).Result()
		if err != nil || ttl < 23*time.Hour {
			t.Fatalf("TTL(%s) = (%v, %v), want >= 23h", key, ttl, err)
		}
	}

	// 2. Postponing with a shorter delay never moves the due time earlier and never shrinks TTLs.
	dedupPTTLBefore, err := client.PTTL(ctx, delayedDedupKey(stream, "42")).Result()
	if err != nil {
		t.Fatalf("PTTL(dedup) before error = %v", err)
	}
	payloadPTTLBefore, err := client.PTTL(ctx, delayedPayloadKey(stream, "42")).Result()
	if err != nil {
		t.Fatalf("PTTL(payload) before error = %v", err)
	}
	time.Sleep(50 * time.Millisecond)
	if ok, err := pub.PostponeDelayedMessage(ctx, `{"tick":1}`, 50*time.Millisecond, "42"); err != nil || ok {
		t.Fatalf("PostponeDelayedMessage(shorter) = (%v, %v), want (false, nil)", ok, err)
	}
	scoreKept, err := client.ZScore(ctx, delayedZSetKey(stream), "42").Result()
	if err != nil || scoreKept != scoreAfter {
		t.Fatalf("ZScore changed on shorter postpone: got=%v want=%v (err=%v)", scoreKept, scoreAfter, err)
	}
	dedupPTTLAfter, err := client.PTTL(ctx, delayedDedupKey(stream, "42")).Result()
	if err != nil || dedupPTTLAfter > dedupPTTLBefore {
		t.Fatalf("dedup PTTL should not be refreshed on shorter postpone: before=%v after=%v (err=%v)", dedupPTTLBefore, dedupPTTLAfter, err)
	}
	payloadPTTLAfter, err := client.PTTL(ctx, delayedPayloadKey(stream, "42")).Result()
	if err != nil || payloadPTTLAfter > payloadPTTLBefore {
		t.Fatalf("payload PTTL should not be refreshed on shorter postpone: before=%v after=%v (err=%v)", payloadPTTLBefore, payloadPTTLAfter, err)
	}

	// 3. Not yet due at original 100ms, then promoted at the postponed time and dedup released.
	time.Sleep(100 * time.Millisecond)
	if promoted, err := promoter.promoteOnce(ctx); err != nil || promoted != 0 {
		t.Fatalf("early promoteOnce() = (%d, %v), want (0, nil)", promoted, err)
	}
	time.Sleep(350 * time.Millisecond)
	if promoted, err := promoter.promoteOnce(ctx); err != nil || promoted != 1 {
		t.Fatalf("due promoteOnce() = (%d, %v), want (1, nil)", promoted, err)
	}
	if exists, err := client.Exists(ctx, delayedDedupKey(stream, "42")).Result(); err != nil || exists != 0 {
		t.Fatalf("dedup key Exists after promote = (%d, %v), want (0, nil)", exists, err)
	}

	// 4. Orphaned dedup key (ZSET member missing) is healed by PostponeDelayedMessage and delivered.
	if err := client.Set(ctx, delayedDedupKey(stream, "orphan"), "1", time.Minute).Err(); err != nil {
		t.Fatalf("Set(orphan dedup) error = %v", err)
	}
	if ok, err := pub.PostponeDelayedMessage(ctx, `{"tick":"orphan"}`, 50*time.Millisecond, "orphan"); err != nil || !ok {
		t.Fatalf("PostponeDelayedMessage(orphan) = (%v, %v), want (true, nil)", ok, err)
	}
	time.Sleep(80 * time.Millisecond)
	if promoted, err := promoter.promoteOnce(ctx); err != nil || promoted != 1 {
		t.Fatalf("promoteOnce(orphan) = (%d, %v), want (1, nil)", promoted, err)
	}

	// 5. Missing payload with ZSET member present is healed by PostponeDelayedMessage and delivered.
	if ok, err := pub.AddDelayedMessage(ctx, `{"tick":"orig"}`, time.Second, "lost-payload"); err != nil || !ok {
		t.Fatalf("AddDelayedMessage(lost-payload) = (%v, %v), want (true, nil)", ok, err)
	}
	if err := client.Del(ctx, delayedPayloadKey(stream, "lost-payload")).Err(); err != nil {
		t.Fatalf("Del(lost-payload) error = %v", err)
	}
	if ok, err := pub.PostponeDelayedMessage(ctx, `{"tick":"healed"}`, 50*time.Millisecond, "lost-payload"); err != nil || !ok {
		t.Fatalf("PostponeDelayedMessage(lost-payload) = (%v, %v), want (true, nil)", ok, err)
	}
	time.Sleep(80 * time.Millisecond)
	if promoted, err := promoter.promoteOnce(ctx); err != nil || promoted != 1 {
		t.Fatalf("promoteOnce(lost-payload) = (%d, %v), want (1, nil)", promoted, err)
	}
}

func TestRealRedis_CancelDelayedMessage(t *testing.T) {
	client, stream := setupRealRedis(t)
	ctx := context.Background()
	pub := NewDelayedPublisherWithClient(client, stream)
	promoter := NewDelayedPromoter(client, stream, DelayedPromoterConfig{})

	// 1. Cancel pending message -> returns true, removes ZSET/payload/dedup, and re-add succeeds.
	if ok, err := pub.AddDelayedMessage(ctx, `{"tick":1}`, time.Minute, "42"); err != nil || !ok {
		t.Fatalf("AddDelayedMessage() = (%v, %v), want (true, nil)", ok, err)
	}
	if cancelled, err := pub.CancelDelayedMessage(ctx, "42"); err != nil || !cancelled {
		t.Fatalf("CancelDelayedMessage(pending) = (%v, %v), want (true, nil)", cancelled, err)
	}
	if count, err := client.Exists(ctx, delayedDedupKey(stream, "42"), delayedPayloadKey(stream, "42")).Result(); err != nil || count != 0 {
		t.Fatalf("Exists(dedup, payload) after cancel = (%d, %v), want (0, nil)", count, err)
	}
	if _, err := client.ZScore(ctx, delayedZSetKey(stream), "42").Result(); err != redis.Nil {
		t.Fatalf("ZScore after cancel = %v, want redis.Nil", err)
	}
	if ok, err := pub.AddDelayedMessage(ctx, `{"tick":2}`, time.Minute, "42"); err != nil || !ok {
		t.Fatalf("AddDelayedMessage(re-add) = (%v, %v), want (true, nil)", ok, err)
	}

	// 2. Cancel missing dedupKey -> returns false, nil.
	if cancelled, err := pub.CancelDelayedMessage(ctx, "missing"); err != nil || cancelled {
		t.Fatalf("CancelDelayedMessage(missing) = (%v, %v), want (false, nil)", cancelled, err)
	}

	// 3. Cancel after promotion -> returns false, nil.
	if ok, err := pub.AddDelayedMessage(ctx, `{"tick":3}`, 20*time.Millisecond, "99"); err != nil || !ok {
		t.Fatalf("AddDelayedMessage(99) = (%v, %v), want (true, nil)", ok, err)
	}
	time.Sleep(50 * time.Millisecond)
	if promoted, err := promoter.promoteOnce(ctx); err != nil || promoted != 1 {
		t.Fatalf("promoteOnce(99) = (%d, %v), want (1, nil)", promoted, err)
	}
	if cancelled, err := pub.CancelDelayedMessage(ctx, "99"); err != nil || cancelled {
		t.Fatalf("CancelDelayedMessage(promoted) = (%v, %v), want (false, nil)", cancelled, err)
	}

	// 4. Orphaned dedup key (no ZSET member, no payload) is cleaned up -> returns true, nil.
	if err := client.Set(ctx, delayedDedupKey(stream, "orphan-dedup"), "1", time.Minute).Err(); err != nil {
		t.Fatalf("Set(orphan-dedup) error = %v", err)
	}
	if cancelled, err := pub.CancelDelayedMessage(ctx, "orphan-dedup"); err != nil || !cancelled {
		t.Fatalf("CancelDelayedMessage(orphan-dedup) = (%v, %v), want (true, nil)", cancelled, err)
	}
	if count, err := client.Exists(ctx, delayedDedupKey(stream, "orphan-dedup")).Result(); err != nil || count != 0 {
		t.Fatalf("Exists(orphan-dedup) after cancel = (%d, %v), want (0, nil)", count, err)
	}

	// 5. Orphaned payload key (no ZSET member, no dedup) is cleaned up -> returns true, nil.
	if err := client.Set(ctx, delayedPayloadKey(stream, "orphan-payload"), `{"tick":4}`, time.Minute).Err(); err != nil {
		t.Fatalf("Set(orphan-payload) error = %v", err)
	}
	if cancelled, err := pub.CancelDelayedMessage(ctx, "orphan-payload"); err != nil || !cancelled {
		t.Fatalf("CancelDelayedMessage(orphan-payload) = (%v, %v), want (true, nil)", cancelled, err)
	}
	if count, err := client.Exists(ctx, delayedPayloadKey(stream, "orphan-payload")).Result(); err != nil || count != 0 {
		t.Fatalf("Exists(orphan-payload) after cancel = (%d, %v), want (0, nil)", count, err)
	}
}
