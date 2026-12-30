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
	"net"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/go-cmp/cmp"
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

func pollUntil(ctx context.Context, interval time.Duration, fn func() (bool, error)) error {
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		done, err := fn()
		if err != nil {
			return err
		}
		if done {
			return nil
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-ticker.C:
		}
	}
}

func waitForStreamDrain(ctx context.Context, t *testing.T, client *redis.Client, stream string, wantLen int64) {
	t.Helper()
	err := pollUntil(ctx, 20*time.Millisecond, func() (bool, error) {
		xlen, err := client.XLen(ctx, stream).Result()
		if err != nil {
			return false, err
		}
		zcard, err := client.ZCard(ctx, delayedZSetKey(stream)).Result()
		if err != nil {
			return false, err
		}
		return xlen >= wantLen && zcard == 0, nil
	})
	if err != nil {
		t.Fatalf("timed out waiting for stream %s to drain %d entries: %v", stream, wantLen, err)
	}
}

func assertExactStreamPayloads(ctx context.Context, t *testing.T, client *redis.Client, stream string, wantCounts map[string]int) {
	t.Helper()
	msgs, err := client.XRange(ctx, stream, "-", "+").Result()
	if err != nil {
		t.Fatalf("XRange(%s) error = %v", stream, err)
	}
	gotCounts := make(map[string]int, len(msgs))
	for _, msg := range msgs {
		data, _ := msg.Values["data"].(string)
		gotCounts[data]++
	}
	if diff := cmp.Diff(wantCounts, gotCounts); diff != "" {
		t.Fatalf("stream payload counts mismatch (-want +got):\n%s", diff)
	}
}

func scheduleIndexedMessages(ctx context.Context, t *testing.T, pub *DelayedPublisherClient, prefix string, count int, delayFn func(int) time.Duration) map[string]int {
	t.Helper()
	wantCounts := make(map[string]int, count)
	for i := 0; i < count; i++ {
		payload := fmt.Sprintf(`{"prefix":%q,"id":%d}`, prefix, i)
		dedupKey := fmt.Sprintf("%s-%04d", prefix, i)
		ok, err := pub.AddDelayedMessage(ctx, payload, delayFn(i), dedupKey)
		if err != nil || !ok {
			t.Fatalf("AddDelayedMessage(%s) = (%v, %v), want (true, nil)", dedupKey, ok, err)
		}
		wantCounts[payload] = 1
	}
	return wantCounts
}

func TestRealRedis_ConcurrentReplicaPromoters(t *testing.T) {
	client, stream := setupRealRedis(t)
	addr, _ := sharedRedisAddr()
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()

	const (
		numPromoters = 4
		totalEntries = 250
	)

	pub := NewDelayedPublisherWithClient(client, stream)
	wantCounts := scheduleIndexedMessages(ctx, t, pub, "replica", totalEntries, func(int) time.Duration {
		return 20 * time.Millisecond
	})

	promoters := make([]*DelayedPromoter, 0, numPromoters)
	for i := 0; i < numPromoters; i++ {
		replicaClient := redis.NewClient(&redis.Options{Addr: addr})
		t.Cleanup(func() { _ = replicaClient.Close() })
		p := NewDelayedPromoter(replicaClient, stream, DelayedPromoterConfig{
			PollInterval: 15 * time.Millisecond,
			BatchSize:    25,
		})
		p.Start(ctx)
		promoters = append(promoters, p)
	}
	t.Cleanup(func() {
		for _, p := range promoters {
			p.Stop()
		}
		for _, p := range promoters {
			p.Wait()
		}
	})

	waitForStreamDrain(ctx, t, client, stream, totalEntries)
	for _, p := range promoters {
		p.Stop()
	}
	for _, p := range promoters {
		p.Wait()
	}
	assertExactStreamPayloads(ctx, t, client, stream, wantCounts)
}

func TestRealRedis_StoppedPromotersDrainWithoutLossOrDupes(t *testing.T) {
	client, stream := setupRealRedis(t)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()

	const (
		totalEntries = 120
		churnRounds  = 6
	)

	pub := NewDelayedPublisherWithClient(client, stream)
	wantCounts := scheduleIndexedMessages(ctx, t, pub, "churn", totalEntries, func(i int) time.Duration {
		return time.Duration(i%5) * 15 * time.Millisecond
	})

	for round := 0; round < churnRounds; round++ {
		roundCtx, cancelRound := context.WithCancel(ctx)
		p := NewDelayedPromoter(client, stream, DelayedPromoterConfig{
			PollInterval: 10 * time.Millisecond,
			BatchSize:    10,
		})
		p.Start(roundCtx)
		// Cancel mid-loop after a short window so promotions overlap with cancellation.
		select {
		case <-time.After(15 * time.Millisecond):
		case <-ctx.Done():
			cancelRound()
			t.Fatalf("test context expired during churn round %d: %v", round, ctx.Err())
		}
		cancelRound()
		p.Stop()
		p.Wait()
	}

	survivor := NewDelayedPromoter(client, stream, DelayedPromoterConfig{
		PollInterval: 15 * time.Millisecond,
		BatchSize:    25,
	})
	survivor.Start(ctx)
	defer func() {
		survivor.Stop()
		survivor.Wait()
	}()

	waitForStreamDrain(ctx, t, client, stream, totalEntries)
	survivor.Stop()
	survivor.Wait()
	assertExactStreamPayloads(ctx, t, client, stream, wantCounts)
}

func TestRealRedis_ScriptCacheFlushFallback(t *testing.T) {
	client, stream := setupRealRedis(t)
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()

	pub := NewDelayedPublisherWithClient(client, stream)
	promoter := NewDelayedPromoter(client, stream, DelayedPromoterConfig{})

	// Warm addDelayedScript, then flush script cache.
	if ok, err := pub.AddDelayedMessage(ctx, `{"k":"a"}`, time.Minute, "k-a"); err != nil || !ok {
		t.Fatalf("AddDelayedMessage(k-a) = (%v, %v), want (true, nil)", ok, err)
	}
	if err := client.ScriptFlush(ctx).Err(); err != nil {
		t.Fatalf("ScriptFlush() after add k-a error = %v", err)
	}

	// Add after SCRIPT FLUSH must fall back from EVALSHA to EVAL.
	if ok, err := pub.AddDelayedMessage(ctx, `{"k":"b"}`, 0, "k-b"); err != nil || !ok {
		t.Fatalf("AddDelayedMessage(k-b) after ScriptFlush = (%v, %v), want (true, nil)", ok, err)
	}
	if err := client.ScriptFlush(ctx).Err(); err != nil {
		t.Fatalf("ScriptFlush() after add k-b error = %v", err)
	}

	// Cancel after SCRIPT FLUSH must fall back from EVALSHA to EVAL.
	if cancelled, err := pub.CancelDelayedMessage(ctx, "k-a"); err != nil || !cancelled {
		t.Fatalf("CancelDelayedMessage(k-a) after ScriptFlush = (%v, %v), want (true, nil)", cancelled, err)
	}
	if err := client.ScriptFlush(ctx).Err(); err != nil {
		t.Fatalf("ScriptFlush() after cancel error = %v", err)
	}

	// Promote after SCRIPT FLUSH must fall back from EVALSHA to EVAL.
	promoted, err := promoter.promoteOnce(ctx)
	if err != nil || promoted != 1 {
		t.Fatalf("promoteOnce() after ScriptFlush = (%d, %v), want (1, nil)", promoted, err)
	}
	assertExactStreamPayloads(ctx, t, client, stream, map[string]int{`{"k":"b"}`: 1})
}

// dropEvalReplyConn forwards Redis writes (including EVAL/EVALSHA) to the real server,
// drains the server's reply so execution is guaranteed complete, and then returns a
// timeout error to the caller to simulate a lost reply after script execution.
type dropEvalReplyConn struct {
	net.Conn
	dropNext *atomic.Bool
	armed    bool
}

func (c *dropEvalReplyConn) Write(b []byte) (int, error) {
	if c.dropNext.Load() {
		lower := bytes.ToLower(b)
		if bytes.Contains(lower, []byte("\r\n$4\r\neval\r\n")) || bytes.Contains(lower, []byte("\r\n$7\r\nevalsha\r\n")) {
			c.armed = true
		}
	}
	return c.Conn.Write(b)
}

func (c *dropEvalReplyConn) Read(b []byte) (int, error) {
	if c.armed {
		c.armed = false
		c.dropNext.Store(false)
		// Read and discard the real server reply so Redis finishes the script before the client sees timeout.
		_, _ = c.Conn.Read(make([]byte, 4096))
		_ = c.Conn.Close()
		return 0, os.ErrDeadlineExceeded
	}
	return c.Conn.Read(b)
}

func TestRealRedis_LostReplyRetryConsistency(t *testing.T) {
	client, stream := setupRealRedis(t)
	addr, _ := sharedRedisAddr()
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()

	var dropNextEval atomic.Bool
	faultClient := redis.NewClient(&redis.Options{
		Addr:       addr,
		MaxRetries: -1,
		Dialer: func(dialCtx context.Context, network, dialAddr string) (net.Conn, error) {
			conn, err := (&net.Dialer{}).DialContext(dialCtx, network, dialAddr)
			if err != nil {
				return nil, err
			}
			return &dropEvalReplyConn{Conn: conn, dropNext: &dropNextEval}, nil
		},
	})
	defer func() { _ = faultClient.Close() }()
	if err := faultClient.Ping(ctx).Err(); err != nil {
		t.Fatalf("faultClient.Ping() error = %v", err)
	}

	pub := NewDelayedPublisherWithClient(client, stream)
	faultPub := NewDelayedPublisherWithClient(faultClient, stream)
	promoter := NewDelayedPromoter(client, stream, DelayedPromoterConfig{})
	faultPromoter := NewDelayedPromoter(faultClient, stream, DelayedPromoterConfig{})

	// Warm Lua scripts in Redis so EVALSHA executes directly instead of returning NOSCRIPT.
	if ok, err := pub.AddDelayedMessage(ctx, `{"msg":"warmup"}`, time.Minute, "warmup"); err != nil || !ok {
		t.Fatalf("warmup AddDelayedMessage() = (%v, %v), want (true, nil)", ok, err)
	}
	if _, err := pub.CancelDelayedMessage(ctx, "warmup"); err != nil {
		t.Fatalf("warmup CancelDelayedMessage() error = %v", err)
	}
	if _, err := promoter.promoteOnce(ctx); err != nil {
		t.Fatalf("warmup promoteOnce() error = %v", err)
	}

	// 1. Lost reply on AddDelayedMessage: server applied it, so retry honors first-wins.
	dropNextEval.Store(true)
	ok, err := faultPub.AddDelayedMessage(ctx, `{"msg":"lost-add"}`, time.Minute, "lost-add")
	if err == nil || ok {
		t.Fatalf("faulty AddDelayedMessage() = (%v, %v), want (false, non-nil error)", ok, err)
	}
	ok, err = pub.AddDelayedMessage(ctx, `{"msg":"lost-add-retry"}`, time.Minute, "lost-add")
	if err != nil || ok {
		t.Fatalf("retry AddDelayedMessage() = (%v, %v), want (false, nil) for first-wins", ok, err)
	}
	stored, err := client.Get(ctx, delayedPayloadKey(stream, "lost-add")).Result()
	if err != nil || stored != `{"msg":"lost-add"}` {
		t.Fatalf("stored payload = (%q, %v), want (%q, nil)", stored, err, `{"msg":"lost-add"}`)
	}
	if _, err := pub.CancelDelayedMessage(ctx, "lost-add"); err != nil {
		t.Fatalf("CancelDelayedMessage(lost-add) error = %v", err)
	}

	// 2. Lost reply on promoteOnce: server promoted it, so retry promotes 0 and stream has 1 copy.
	if ok, err := pub.AddDelayedMessage(ctx, `{"msg":"lost-promote"}`, 0, "lost-promote"); err != nil || !ok {
		t.Fatalf("AddDelayedMessage(lost-promote) = (%v, %v), want (true, nil)", ok, err)
	}
	dropNextEval.Store(true)
	promoted, err := faultPromoter.promoteOnce(ctx)
	if err == nil || promoted != 0 {
		t.Fatalf("faulty promoteOnce() = (%d, %v), want (0, non-nil error)", promoted, err)
	}
	promoted, err = promoter.promoteOnce(ctx)
	if err != nil || promoted != 0 {
		t.Fatalf("retry promoteOnce() = (%d, %v), want (0, nil)", promoted, err)
	}
	assertExactStreamPayloads(ctx, t, client, stream, map[string]int{`{"msg":"lost-promote"}`: 1})
}

func TestRealRedis_FailoverRecovery(t *testing.T) {
	adminClient, stream := setupRealRedis(t)
	addr, _ := sharedRedisAddr()
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()

	promoterClient := redis.NewClient(&redis.Options{
		Addr:     addr,
		PoolSize: 1,
	})
	defer func() { _ = promoterClient.Close() }()

	// Pin the promoter client connection ID so CLIENT KILL targets only this client.
	connID, err := promoterClient.ClientID(ctx).Result()
	if err != nil {
		t.Fatalf("ClientID() error = %v", err)
	}

	pub := NewDelayedPublisherWithClient(adminClient, stream)
	wantCounts := scheduleIndexedMessages(ctx, t, pub, "failover", 20, func(i int) time.Duration {
		if i < 10 {
			return 0
		}
		return 120 * time.Millisecond
	})

	promoter := NewDelayedPromoter(promoterClient, stream, DelayedPromoterConfig{
		PollInterval: 20 * time.Millisecond,
		BatchSize:    5,
	})
	promoter.Start(ctx)
	defer func() {
		promoter.Stop()
		promoter.Wait()
	}()

	// Wait until the promoter has promoted at least one entry, then kill its connection.
	if err := pollUntil(ctx, 10*time.Millisecond, func() (bool, error) {
		n, err := adminClient.XLen(ctx, stream).Result()
		return n > 0, err
	}); err != nil {
		t.Fatalf("timed out waiting for initial promotion before CLIENT KILL: %v", err)
	}
	if err := adminClient.Do(ctx, "CLIENT", "KILL", "ID", strconv.FormatInt(connID, 10)).Err(); err != nil {
		t.Fatalf("CLIENT KILL ID %d error = %v", connID, err)
	}

	waitForStreamDrain(ctx, t, adminClient, stream, 20)
	promoter.Stop()
	promoter.Wait()
	assertExactStreamPayloads(ctx, t, adminClient, stream, wantCounts)
}

func TestRealRedis_DeadlineBoundary(t *testing.T) {
	client, stream := setupRealRedis(t)
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()

	pub := NewDelayedPublisherWithClient(client, stream)
	promoter := NewDelayedPromoter(client, stream, DelayedPromoterConfig{})

	// 1. Entry due at server TIME (delay = 0) is promoted immediately.
	if ok, err := pub.AddDelayedMessage(ctx, `{"boundary":"due-now"}`, 0, "due-now"); err != nil || !ok {
		t.Fatalf("AddDelayedMessage(due-now) = (%v, %v), want (true, nil)", ok, err)
	}
	if promoted, err := promoter.promoteOnce(ctx); err != nil || promoted != 1 {
		t.Fatalf("promoteOnce(due-now) = (%d, %v), want (1, nil)", promoted, err)
	}

	// 2. Entry 1ms in the future is NOT promoted while server TIME stays in the same millisecond,
	//    and IS promoted once server TIME advances past the deadline.
	var futureKey string
	confirmedNotDue := false
	for attempt := 0; attempt < 25; attempt++ {
		key := fmt.Sprintf("future-1ms-%d", attempt)
		t0, err := client.Time(ctx).Result()
		if err != nil {
			t.Fatalf("Time(t0) error = %v", err)
		}
		if ok, err := pub.AddDelayedMessage(ctx, `{"boundary":"future-1ms"}`, time.Millisecond, key); err != nil || !ok {
			t.Fatalf("AddDelayedMessage(%s) = (%v, %v), want (true, nil)", key, ok, err)
		}
		promoted, err := promoter.promoteOnce(ctx)
		if err != nil {
			t.Fatalf("promoteOnce(%s) error = %v", key, err)
		}
		t1, err := client.Time(ctx).Result()
		if err != nil {
			t.Fatalf("Time(t1) error = %v", err)
		}
		if t1.UnixMilli() == t0.UnixMilli() {
			if promoted != 0 {
				t.Fatalf("promoteOnce(%s) promoted %d entries at t0=t1=%d, want 0", key, promoted, t0.UnixMilli())
			}
			futureKey = key
			confirmedNotDue = true
			break
		}
		// Millisecond boundary crossed during RTT; clean up this attempt and retry.
		_, _ = pub.CancelDelayedMessage(ctx, key)
	}
	if !confirmedNotDue {
		t.Fatalf("could not observe same-millisecond window across 25 attempts")
	}

	if err := pollUntil(ctx, 2*time.Millisecond, func() (bool, error) {
		promoted, err := promoter.promoteOnce(ctx)
		if err != nil {
			return false, err
		}
		return promoted == 1, nil
	}); err != nil {
		t.Fatalf("timed out waiting for %s to become due and promote: %v", futureKey, err)
	}
}

func TestRealRedis_WaitingMarkerSetOnPromoteAndCleared(t *testing.T) {
	client, stream := setupRealRedis(t)
	ctx := context.Background()
	pub := NewDelayedPublisherWithClient(client, stream)
	promoter := NewDelayedPromoter(client, stream, DelayedPromoterConfig{WaitingTTL: 30 * time.Second})

	// 1. Promoting a valid payload atomically sets waiting key with PX TTL and removes dedup key.
	if ok, err := pub.AddDelayedMessage(ctx, `{"xid":42}`, 0, "42"); err != nil || !ok {
		t.Fatalf("AddDelayedMessage(42) = (%v, %v), want (true, nil)", ok, err)
	}
	if promoted, err := promoter.promoteOnce(ctx); err != nil || promoted != 1 {
		t.Fatalf("promoteOnce(42) = (%d, %v), want (1, nil)", promoted, err)
	}
	waitKey := delayedWaitingKey(stream, "42")
	if pttl, err := client.PTTL(ctx, waitKey).Result(); err != nil || pttl <= 0 || pttl > 30*time.Second {
		t.Fatalf("PTTL(%s) = (%v, %v), want (0, 30s]", waitKey, pttl, err)
	}

	// 2. Controller self-rescheduling (AddDelayedMessage) is NOT blocked by waiting marker.
	if ok, err := pub.AddDelayedMessage(ctx, `{"xid":42,"next":true}`, 10*time.Second, "42"); err != nil || !ok {
		t.Fatalf("AddDelayedMessage while waiting = (%v, %v), want (true, nil)", ok, err)
	}
	_, _ = pub.CancelDelayedMessage(ctx, "42")

	// 3. ClearWaiting removes the waiting marker.
	if err := pub.ClearWaiting(ctx, "42"); err != nil {
		t.Fatalf("ClearWaiting(42) error = %v", err)
	}
	if exists, err := client.Exists(ctx, waitKey).Result(); err != nil || exists != 0 {
		t.Fatalf("Exists(%s) after ClearWaiting = (%d, %v), want (0, nil)", waitKey, exists, err)
	}

	// 4. Expired payload does NOT set the waiting marker.
	if ok, err := pub.AddDelayedMessage(ctx, `{"xid":99}`, 0, "99"); err != nil || !ok {
		t.Fatalf("AddDelayedMessage(99) = (%v, %v), want (true, nil)", ok, err)
	}
	_ = client.Del(ctx, delayedPayloadKey(stream, "99")).Err()
	if promoted, err := promoter.promoteOnce(ctx); err != nil || promoted != 0 {
		t.Fatalf("promoteOnce(expired 99) = (%d, %v), want (0, nil)", promoted, err)
	}
	if exists, err := client.Exists(ctx, delayedWaitingKey(stream, "99")).Result(); err != nil || exists != 0 {
		t.Fatalf("Exists(waiting 99) = (%d, %v), want (0, nil)", exists, err)
	}
}

func TestRealRedis_AddDelayedMessageIfIdle(t *testing.T) {
	client, stream := setupRealRedis(t)
	ctx := context.Background()
	pub := NewDelayedPublisherWithClient(client, stream)
	promoter := NewDelayedPromoter(client, stream, DelayedPromoterConfig{WaitingTTL: 250 * time.Millisecond})

	const dedupKey, lockKey, payload = "77", "xmc:study-reconcile-lock:77", `{"experiment":"experiments/77"}`
	assertIfIdle := func(label string, want DelayedEnqueueStatus) {
		t.Helper()
		if st, err := pub.AddDelayedMessageIfIdle(ctx, payload, 0, dedupKey, lockKey); err != nil || st != want {
			t.Fatalf("AddDelayedMessageIfIdle(%s) = (%q, %v), want (%q, nil)", label, st, err, want)
		}
	}

	// 1. Locked takes precedence and does not enqueue.
	if err := client.Set(ctx, lockKey, "tok", 30*time.Second).Err(); err != nil {
		t.Fatalf("SET lockKey error = %v", err)
	}
	assertIfIdle("locked", DelayedEnqueueLocked)
	_ = client.Del(ctx, lockKey).Err()

	// 2. Pending 75s postponed tick returns already_delayed and preserves ZSET score.
	if ok, err := pub.PostponeDelayedMessage(ctx, payload, 75*time.Second, dedupKey); err != nil || !ok {
		t.Fatalf("PostponeDelayedMessage(75s) = (%v, %v), want (true, nil)", ok, err)
	}
	origScore, err := client.ZScore(ctx, delayedZSetKey(stream), dedupKey).Result()
	if err != nil {
		t.Fatalf("ZScore() error = %v", err)
	}
	assertIfIdle("postponed", DelayedEnqueueAlreadyDelayed)
	if afterScore, err := client.ZScore(ctx, delayedZSetKey(stream), dedupKey).Result(); err != nil || afterScore != origScore {
		t.Fatalf("ZScore() after = (%v, %v), want (%v, nil)", afterScore, err, origScore)
	}
	_, _ = pub.CancelDelayedMessage(ctx, dedupKey)

	// 3. Idle enqueue succeeds; promotion sets waiting marker so subsequent calls see waiting.
	assertIfIdle("idle", DelayedEnqueueEnqueued)
	if promoted, err := promoter.promoteOnce(ctx); err != nil || promoted != 1 {
		t.Fatalf("promoteOnce() = (%d, %v), want (1, nil)", promoted, err)
	}
	assertIfIdle("waiting", DelayedEnqueueAlreadyWaiting)

	// 4. After waiting marker expires, 3 concurrent callers enqueue atomically at most once.
	if err := pollUntil(ctx, 10*time.Millisecond, func() (bool, error) {
		n, err := client.Exists(ctx, delayedWaitingKey(stream, dedupKey)).Result()
		return n == 0, err
	}); err != nil {
		t.Fatalf("timed out waiting for marker expiry: %v", err)
	}
	var wg sync.WaitGroup
	results := make(chan DelayedEnqueueStatus, 3)
	for range 3 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			st, err := pub.AddDelayedMessageIfIdle(ctx, payload, 0, dedupKey, lockKey)
			if err != nil {
				t.Errorf("concurrent AddDelayedMessageIfIdle() error = %v", err)
				return
			}
			results <- st
		}()
	}
	wg.Wait()
	close(results)
	counts := map[DelayedEnqueueStatus]int{}
	for st := range results {
		counts[st]++
	}
	if diff := cmp.Diff(map[DelayedEnqueueStatus]int{DelayedEnqueueEnqueued: 1, DelayedEnqueueAlreadyDelayed: 2}, counts); diff != "" {
		t.Fatalf("concurrent status counts mismatch (-want +got):\n%s", diff)
	}
}
