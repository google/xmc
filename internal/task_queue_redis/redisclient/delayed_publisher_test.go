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
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

func TestDelayedPublisher_ValidationAndClientGuards(t *testing.T) {
	ctx := context.Background()
	scripterClient := NewClient(Config{Addr: "127.0.0.1:0"})
	defer scripterClient.Close()
	pub := NewDelayedPublisherWithClient(scripterClient, "test-stream")

	inputTests := []struct {
		name    string
		data    string
		delay   time.Duration
		dedup   string
		wantErr string
	}{
		{name: "empty dedupKey", data: `{"x":1}`, delay: time.Second, dedup: "", wantErr: "dedupKey must not be empty"},
		{name: "negative delay", data: `{"x":1}`, delay: -time.Millisecond, dedup: "42", wantErr: "delay must not be negative"},
		{name: "empty data", data: "", delay: time.Second, dedup: "42", wantErr: "data must not be empty"},
	}
	for _, tc := range inputTests {
		t.Run(tc.name, func(t *testing.T) {
			scheduled, err := pub.AddDelayedMessage(ctx, tc.data, tc.delay, tc.dedup)
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("AddDelayedMessage() error = %v, want substring %q", err, tc.wantErr)
			}
			if scheduled {
				t.Fatalf("AddDelayedMessage() scheduled = true, want false")
			}
		})
	}
	if _, err := pub.CancelDelayedMessage(ctx, ""); err == nil || !strings.Contains(err.Error(), "dedupKey must not be empty") {
		t.Fatalf("CancelDelayedMessage(empty) error = %v, want dedupKey must not be empty", err)
	}
	if _, err := pub.AddDelayedMessageIfIdle(ctx, `{"x":1}`, time.Second, "42", ""); err == nil || !strings.Contains(err.Error(), "lockKey must not be empty") {
		t.Fatalf("AddDelayedMessageIfIdle(empty lockKey) error = %v, want lockKey must not be empty", err)
	}
	if _, err := pub.AddDelayedMessageIfIdle(ctx, "", time.Second, "42", "lock:42"); err == nil || !strings.Contains(err.Error(), "data must not be empty") {
		t.Fatalf("AddDelayedMessageIfIdle(empty data) error = %v, want data must not be empty", err)
	}
	if err := pub.ClearWaiting(ctx, ""); err == nil || !strings.Contains(err.Error(), "dedupKey must not be empty") {
		t.Fatalf("ClearWaiting(empty) error = %v, want dedupKey must not be empty", err)
	}

	var typedNil *redis.Client
	guardTests := []struct {
		name    string
		client  Client
		stream  string
		wantErr string
	}{
		{name: "nil client", client: nil, stream: "test-stream", wantErr: "redis client is nil"},
		{name: "typed nil client", client: typedNil, stream: "test-stream", wantErr: "redis client is nil"},
		{name: "empty stream", client: scripterClient, stream: "", wantErr: "stream name must not be empty"},
		{name: "non-scripter client", client: &fakeRedisClient{}, stream: "test-stream", wantErr: "does not implement redis.Scripter"},
	}
	for _, tc := range guardTests {
		t.Run(tc.name, func(t *testing.T) {
			p := NewDelayedPublisherWithClient(tc.client, tc.stream)
			if _, err := p.AddDelayedMessage(ctx, "d", time.Second, "42"); err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("AddDelayedMessage() error = %v, want substring %q", err, tc.wantErr)
			}
			if _, err := p.AddDelayedMessageIfIdle(ctx, "d", time.Second, "42", "lock:42"); err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("AddDelayedMessageIfIdle() error = %v, want substring %q", err, tc.wantErr)
			}
			if _, err := p.PostponeDelayedMessage(ctx, "d", time.Second, "42"); err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("PostponeDelayedMessage() error = %v, want substring %q", err, tc.wantErr)
			}
			if _, err := p.CancelDelayedMessage(ctx, "42"); err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("CancelDelayedMessage() error = %v, want substring %q", err, tc.wantErr)
			}
			if tc.name != "non-scripter client" {
				if err := p.ClearWaiting(ctx, "42"); err == nil || !strings.Contains(err.Error(), tc.wantErr) {
					t.Fatalf("ClearWaiting() error = %v, want substring %q", err, tc.wantErr)
				}
			}
		})
	}
}

func TestFakeClient_DelayedScheduling(t *testing.T) {
	ctx := context.Background()
	fake := NewFakeClient()

	if _, err := fake.AddDelayedMessage(ctx, "", time.Second, "1"); err == nil {
		t.Fatal("AddDelayedMessage(empty data) error = nil, want error")
	}

	// First-wins scheduling.
	scheduled, err := fake.AddDelayedMessage(ctx, "first", 10*time.Second, "42")
	if err != nil || !scheduled {
		t.Fatalf("first AddDelayedMessage() = (%v, %v), want (true, nil)", scheduled, err)
	}
	scheduled, err = fake.AddDelayedMessage(ctx, "second", 5*time.Second, "42")
	if err != nil || scheduled {
		t.Fatalf("duplicate AddDelayedMessage() = (%v, %v), want (false, nil)", scheduled, err)
	}
	if got := fake.DelayedMessages["42"].Data; got != "first" {
		t.Fatalf("stored Data = %q, want %q", got, "first")
	}

	// Postpone moves pending entry later, never earlier, and schedules if missing.
	if ok, err := fake.PostponeDelayedMessage(ctx, "first", 5*time.Second, "42"); err != nil || ok {
		t.Fatalf("shorter PostponeDelayedMessage() = (%v, %v), want (false, nil)", ok, err)
	}
	if ok, err := fake.PostponeDelayedMessage(ctx, "first", 75*time.Second, "42"); err != nil || !ok {
		t.Fatalf("longer PostponeDelayedMessage() = (%v, %v), want (true, nil)", ok, err)
	}
	if got := fake.DelayedMessages["42"].Delay; got != 75*time.Second {
		t.Fatalf("postponed Delay = %v, want 75s", got)
	}
	if ok, err := fake.PostponeDelayedMessage(ctx, "new", 20*time.Second, "99"); err != nil || !ok {
		t.Fatalf("missing PostponeDelayedMessage() = (%v, %v), want (true, nil)", ok, err)
	}

	// Cancelled ctx is honored.
	cancelledCtx, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := fake.AddDelayedMessage(cancelledCtx, "d", time.Second, "42"); !errors.Is(err, context.Canceled) {
		t.Fatalf("AddDelayedMessage(cancelled) error = %v, want context.Canceled", err)
	}
	if _, err := fake.PostponeDelayedMessage(cancelledCtx, "d", time.Second, "42"); !errors.Is(err, context.Canceled) {
		t.Fatalf("PostponeDelayedMessage(cancelled) error = %v, want context.Canceled", err)
	}

	// Error injection path.
	errInjected := errors.New("redis unavailable")
	fake.AddDelayedMessageError = errInjected
	if _, err := fake.AddDelayedMessage(ctx, "d", time.Second, "42"); !errors.Is(err, errInjected) {
		t.Fatalf("AddDelayedMessage() error = %v, want %v", err, errInjected)
	}
	if _, err := fake.PostponeDelayedMessage(ctx, "d", time.Second, "42"); !errors.Is(err, errInjected) {
		t.Fatalf("PostponeDelayedMessage() error = %v, want %v", err, errInjected)
	}

	// CancelDelayedMessage removes pending entry, returns false when missing, and honors ctx/error.
	if _, err := fake.CancelDelayedMessage(ctx, ""); err == nil {
		t.Fatal("fake.CancelDelayedMessage(empty) error = nil, want error")
	}
	if cancelled, err := fake.CancelDelayedMessage(ctx, "42"); err != nil || !cancelled {
		t.Fatalf("CancelDelayedMessage(pending) = (%v, %v), want (true, nil)", cancelled, err)
	}
	if cancelled, err := fake.CancelDelayedMessage(ctx, "42"); err != nil || cancelled {
		t.Fatalf("CancelDelayedMessage(missing) = (%v, %v), want (false, nil)", cancelled, err)
	}
	if _, err := fake.CancelDelayedMessage(cancelledCtx, "99"); !errors.Is(err, context.Canceled) {
		t.Fatalf("CancelDelayedMessage(cancelled) error = %v, want context.Canceled", err)
	}
	fake.CancelDelayedMessageError = errInjected
	if _, err := fake.CancelDelayedMessage(ctx, "99"); !errors.Is(err, errInjected) {
		t.Fatalf("CancelDelayedMessage(injected error) error = %v, want %v", err, errInjected)
	}

	// ClearWaiting validates dedupKey, removes active waiting marker, and honors ctx/error.
	fake.WaitingKeys = map[string]bool{"42": true}
	if err := fake.ClearWaiting(ctx, ""); err == nil {
		t.Fatal("fake.ClearWaiting(empty) error = nil, want error")
	}
	if err := fake.ClearWaiting(ctx, "42"); err != nil {
		t.Fatalf("fake.ClearWaiting(42) error = %v, want nil", err)
	}
	if fake.WaitingKeys["42"] {
		t.Fatal("fake.WaitingKeys[42] still true after ClearWaiting")
	}
	if err := fake.ClearWaiting(cancelledCtx, "42"); !errors.Is(err, context.Canceled) {
		t.Fatalf("ClearWaiting(cancelled) error = %v, want context.Canceled", err)
	}
	fake.ClearWaitingError = errInjected
	if err := fake.ClearWaiting(ctx, "42"); !errors.Is(err, errInjected) {
		t.Fatalf("ClearWaiting(injected error) error = %v, want %v", err, errInjected)
	}
}
