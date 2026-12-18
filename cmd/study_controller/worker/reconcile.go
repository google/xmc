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

package worker

import (
	"context"
	"errors"
	"fmt"
	"strconv"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/proto"
	spb "xmanager_cloud/api/protos/experiment"
	taskpb "xmanager_cloud/api/protos/task_queue"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/validator"
	"xmanager_cloud/pkg/study"
)

const (
	defaultReconcileTickDelay  = 10 * time.Second
	fallbackReconcileTickDelay = 30 * time.Second
	scheduleTimeout            = 2 * time.Second
)

// ExperimentReader fetches an experiment from the Experiment State Server.
type ExperimentReader interface {
	GetExperiment(ctx context.Context, name string) (*spb.Experiment, error)
}

// StudyReconcileScheduler schedules, postpones, and cancels delayed study reconcile ticks.
type StudyReconcileScheduler interface {
	AddDelayedMessage(ctx context.Context, data string, delay time.Duration, dedupKey string) (scheduled bool, err error)
	PostponeDelayedMessage(ctx context.Context, data string, minDelay time.Duration, dedupKey string) (scheduled bool, err error)
	CancelDelayedMessage(ctx context.Context, dedupKey string) (cancelled bool, err error)
}

// NewESSReconciler returns a ReconcileFunc that re-reads each ticked experiment from ESS using
// ess, gates reconciliation on experiment_type == STUDY and status.active_state == ACTIVE,
// schedules the next periodic reconcile tick, idempotently registers active studies in engine, and
// advances the trials of studies that have a trial_template, reading their objectives through
// objectives.
func NewESSReconciler(ess StudyESS, objectives ObjectiveReader, engine study.StudyEngine, scheduler StudyReconcileScheduler) (ReconcileFunc, error) {
	if ess == nil {
		return nil, errors.New("experiment reader must not be nil")
	}
	if objectives == nil {
		return nil, errors.New("objective reader must not be nil")
	}
	if engine == nil {
		return nil, errors.New("study engine must not be nil")
	}
	if scheduler == nil {
		return nil, errors.New("study reconcile scheduler must not be nil")
	}
	loop := trialLoop{ess: ess, engine: engine, outcomes: trialOutcomeReader{objectives: objectives, now: time.Now}}
	return func(ctx context.Context, xid int64) (time.Duration, error) {
		name := validator.ConstructExperimentName(xid)
		exp, err := ess.GetExperiment(ctx, name)
		if s, ok := status.FromError(err); ok && s.Code() == codes.NotFound {
			logging.Info(ctx, "Skipping study reconcile tick: experiment not found")
			return 0, nil
		}
		if err != nil {
			return fallbackReconcileTickDelay, fmt.Errorf("get experiment %s: %w", name, err)
		}
		if exp == nil {
			return fallbackReconcileTickDelay, fmt.Errorf("get experiment %s: received nil experiment", name)
		}
		if exp.GetExperimentType() != spb.Experiment_STUDY {
			logging.Info(ctx, "Skipping study reconcile tick: experiment is not a STUDY",
				"experiment_type", exp.GetExperimentType().String())
			return 0, nil
		}
		if exp.GetStatus().GetActiveState() != spb.ExperimentStatus_ACTIVE {
			logging.Info(ctx, "Skipping study reconcile tick: study is not active",
				"active_state", exp.GetStatus().GetActiveState().String(),
				"launch_state", exp.GetStatus().GetLaunchState().String())
			return 0, nil
		}
		if err := scheduleReconcileTick(ctx, scheduler, name, xid, defaultReconcileTickDelay); err != nil {
			return defaultReconcileTickDelay, err
		}
		studyName, err := engine.CreateStudy(ctx, xid, exp.GetStudyConfig())
		if err != nil {
			return defaultReconcileTickDelay, err
		}
		logging.Info(ctx, "Registered active study in Vizier",
			"vizier_study", studyName,
			"launch_state", exp.GetStatus().GetLaunchState().String(),
			"max_trial_budget", exp.GetStudyConfig().GetMaxTrialBudget())
		studyCompleted, err := loop.reconcile(ctx, xid, exp)
		if err != nil {
			return defaultReconcileTickDelay, fmt.Errorf("reconcile trials of %s: %w", name, err)
		}
		if studyCompleted {
			// The study ends once its work units are terminal, which they are; drop the tick armed
			// above so the next one does not re-read a finished study.
			cancelReconcileTick(ctx, scheduler, xid)
			return 0, nil
		}
		return defaultReconcileTickDelay, nil
	}, nil
}

func cancelReconcileTick(ctx context.Context, scheduler StudyReconcileScheduler, xid int64) {
	cancelCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), scheduleTimeout)
	defer cancel()
	if _, err := scheduler.CancelDelayedMessage(cancelCtx, strconv.FormatInt(xid, 10)); err != nil {
		// Log only the Redis cancellation error; never log study config or payload contents.
		logging.Warn(ctx, "Failed to cancel pending study reconcile tick", "error", err)
	}
}

func scheduleReconcileTick(ctx context.Context, scheduler StudyReconcileScheduler, name string, xid int64, delay time.Duration) error {
	return scheduleReconcileTickWith(ctx, scheduler.AddDelayedMessage, name, xid, delay)
}

func scheduleReconcileTickWith(
	ctx context.Context,
	scheduleFn func(context.Context, string, time.Duration, string) (bool, error),
	name string,
	xid int64,
	delay time.Duration,
) error {
	payload, err := protojson.Marshal(&taskpb.StudyReconcilePayload{Experiment: proto.String(name)})
	if err != nil {
		return fmt.Errorf("encode study reconcile payload: %w", err)
	}
	schedCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), scheduleTimeout)
	defer cancel()
	if _, err := scheduleFn(schedCtx, string(payload), delay, strconv.FormatInt(xid, 10)); err != nil {
		return fmt.Errorf("schedule study reconcile tick: %w", err)
	}
	return nil
}
