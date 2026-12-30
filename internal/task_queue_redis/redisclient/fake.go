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
package redisclient

import (
	"context"
	"sync"
	"time"
)

// FakeDelayedMessage records a delayed message stored in FakeClient.
type FakeDelayedMessage struct {
	Data     string
	Delay    time.Duration
	DedupKey string
}

// FakeClient is a fake implementation of Redis client for testing. It fits both Publisher and Consumer interfaces.
type FakeClient struct {
	mu              sync.Mutex
	Messages        []string
	DelayedMessages map[string]FakeDelayedMessage
	taskHandler     func(context.Context, string, string) TaskResult
	PingError       error
	AddMessageError error
	// AddMessagesErrors are the per-message errors returned by AddMessages; AddMessagesCalls counts
	// its invocations.
	AddMessagesErrors []error
	AddMessagesCalls  int
	// AddDelayedMessageError injects errors for AddDelayedMessage and PostponeDelayedMessage calls;
	// AddDelayedMessageCalls counts their invocations.
	AddDelayedMessageError error
	AddDelayedMessageCalls int
	// CancelDelayedMessageError injects errors for CancelDelayedMessage calls;
	// CancelDelayedMessageCalls counts its invocations.
	CancelDelayedMessageError error
	CancelDelayedMessageCalls int
	// WaitingKeys tracks active waiting markers in FakeClient; ClearWaitingError injects errors
	// and ClearWaitingCalls counts ClearWaiting invocations.
	WaitingKeys       map[string]bool
	ClearWaitingError error
	ClearWaitingCalls int
	// Backlog and BacklogError are returned by BacklogLength.
	Backlog      int64
	BacklogError error
	// BacklogGroup and BacklogThreshold record the last BacklogLength arguments.
	BacklogGroup     string
	BacklogThreshold int
	// ExtendClaimError is returned by ExtendClaim; ExtendClaimCalls counts its invocations.
	ExtendClaimError error
	ExtendClaimCalls int
}

// NewFakeClient creates a new FakeClient.
func NewFakeClient() *FakeClient {
	return &FakeClient{
		Messages:        []string{},
		DelayedMessages: map[string]FakeDelayedMessage{},
	}
}

// AddMessage adds a message to the fake client.
func (c *FakeClient) AddMessage(ctx context.Context, data string, failedAttempts string) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.AddMessageError != nil {
		return c.AddMessageError
	}
	c.Messages = append(c.Messages, data)
	return nil
}

// AddMessages records one call and adds data to the fake client. AddMessagesErrors, when set,
// supplies the per-message errors; messages with a nil error are added.
func (c *FakeClient) AddMessages(ctx context.Context, data []string) []error {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.AddMessagesCalls++
	errs := make([]error, len(data))
	for i, d := range data {
		if i < len(c.AddMessagesErrors) {
			errs[i] = c.AddMessagesErrors[i]
		}
		if errs[i] == nil {
			c.Messages = append(c.Messages, d)
		}
	}
	return errs
}

// BacklogLength records its arguments and returns the configured Backlog and BacklogError.
func (c *FakeClient) BacklogLength(ctx context.Context, group string, maxThreshold int) (int64, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.BacklogGroup = group
	c.BacklogThreshold = maxThreshold
	return c.Backlog, c.BacklogError
}

// GetStreamLen returns the number of messages added.
func (c *FakeClient) GetStreamLen(ctx context.Context, stream string) (int64, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	return int64(len(c.Messages)), nil
}

// InitializeClient is a fake implementation of RedisClient.InitializeClient.
func (c *FakeClient) InitializeClient(ctx context.Context) {}

// Reset is a fake implementation of RedisClient.Reset.
func (c *FakeClient) Reset(ctx context.Context) {}

// DeleteStream is a fake implementation of RedisClient.DeleteStream.
func (c *FakeClient) DeleteStream(ctx context.Context, streamName string) {}

// AckMessage is a fake implementation of RedisClient.AckMessage.
func (c *FakeClient) AckMessage(ctx context.Context, msgID string) {}

// StartWorker is a fake implementation of RedisClient.StartWorker.
func (c *FakeClient) StartWorker(ctx context.Context, workerID string) {}

// RunCleanup is a fake implementation of RedisClient.RunCleanup.
func (c *FakeClient) RunCleanup(ctx context.Context, workerID string) {}

// GetPendingCount is a fake implementation of RedisClient.GetPendingCount.
func (c *FakeClient) GetPendingCount(ctx context.Context) (int, error) {
	return 0, nil
}

// SetTaskHandler sets the task handler function for the fake client.
func (c *FakeClient) SetTaskHandler(taskHandler func(context.Context, string, string) TaskResult) {
	c.taskHandler = taskHandler
}

// Ping is a fake implementation of RedisClient.Ping.
func (c *FakeClient) Ping(ctx context.Context) error {
	return c.PingError
}

// ExtendClaim is a fake implementation of Consumer.ExtendClaim.
func (c *FakeClient) ExtendClaim(ctx context.Context) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.ExtendClaimCalls++
	return c.ExtendClaimError
}

// AddDelayedMessage validates inputs, applies first-wins dedup, and stores the delayed message.
func (c *FakeClient) AddDelayedMessage(ctx context.Context, data string, delay time.Duration, dedupKey string) (bool, error) {
	if err := ctx.Err(); err != nil {
		return false, err
	}
	if err := validateDelayedInputs(data, delay, dedupKey); err != nil {
		return false, err
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.AddDelayedMessageCalls++
	msg := FakeDelayedMessage{Data: data, Delay: delay, DedupKey: dedupKey}
	if c.AddDelayedMessageError != nil {
		return false, c.AddDelayedMessageError
	}
	if c.DelayedMessages == nil {
		c.DelayedMessages = map[string]FakeDelayedMessage{}
	}
	if _, exists := c.DelayedMessages[dedupKey]; exists {
		return false, nil
	}
	c.DelayedMessages[dedupKey] = msg
	return true, nil
}

// PostponeDelayedMessage moves an existing pending message later if minDelay exceeds its current
// delay, or schedules it if absent.
func (c *FakeClient) PostponeDelayedMessage(ctx context.Context, data string, minDelay time.Duration, dedupKey string) (bool, error) {
	if err := ctx.Err(); err != nil {
		return false, err
	}
	if err := validateDelayedInputs(data, minDelay, dedupKey); err != nil {
		return false, err
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.AddDelayedMessageCalls++
	msg := FakeDelayedMessage{Data: data, Delay: minDelay, DedupKey: dedupKey}
	if c.AddDelayedMessageError != nil {
		return false, c.AddDelayedMessageError
	}
	if c.DelayedMessages == nil {
		c.DelayedMessages = map[string]FakeDelayedMessage{}
	}
	if existing, exists := c.DelayedMessages[dedupKey]; exists {
		if minDelay <= existing.Delay {
			return false, nil
		}
		existing.Delay = minDelay
		c.DelayedMessages[dedupKey] = existing
		return true, nil
	}
	c.DelayedMessages[dedupKey] = msg
	return true, nil
}

// CancelDelayedMessage validates dedupKey and removes any pending delayed message for dedupKey.
func (c *FakeClient) CancelDelayedMessage(ctx context.Context, dedupKey string) (bool, error) {
	if err := ctx.Err(); err != nil {
		return false, err
	}
	if err := validateDedupKey(dedupKey); err != nil {
		return false, err
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.CancelDelayedMessageCalls++
	if c.CancelDelayedMessageError != nil {
		return false, c.CancelDelayedMessageError
	}
	if _, exists := c.DelayedMessages[dedupKey]; !exists {
		return false, nil
	}
	delete(c.DelayedMessages, dedupKey)
	return true, nil
}

// ClearWaiting validates dedupKey and removes any waiting marker for dedupKey.
func (c *FakeClient) ClearWaiting(ctx context.Context, dedupKey string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if err := validateDedupKey(dedupKey); err != nil {
		return err
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.ClearWaitingCalls++
	if c.ClearWaitingError != nil {
		return c.ClearWaitingError
	}
	delete(c.WaitingKeys, dedupKey)
	return nil
}

// Close is a fake implementation of RedisClient.Close.
func (c *FakeClient) Close(ctx context.Context) error {
	return nil
}
