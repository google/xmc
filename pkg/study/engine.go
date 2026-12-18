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

// Package study defines the StudyEngine abstraction and sentinel errors for study orchestration.
package study

import (
	"context"
	"errors"

	structpb "google.golang.org/protobuf/types/known/structpb"
	spb "xmanager_cloud/api/protos/experiment"
)

// ErrInvalidStudyConfig marks permanent study configuration or validation rejections that must not
// be retried across reconcile ticks.
var ErrInvalidStudyConfig = errors.New("invalid study config")

// Trial is a trial of a study as seen by the engine.
type Trial struct {
	// ID identifies the trial in its study. It is stored as the work unit trial_id.
	ID string
	// Parameters holds one value per study parameter, keyed by parameter ID.
	Parameters *structpb.Struct
	// Completed reports whether the engine has recorded the outcome of the trial.
	Completed bool
	// Active reports whether the trial is suggested and running in the engine, neither requested,
	// stopping, nor completed. SuggestTrials returns a client's active trials first.
	Active bool
}

// StudyEngine registers and orchestrates hyperparameter optimization studies in an external engine.
type StudyEngine interface {
	// CreateStudy idempotently registers the study identified by xid with cfg and returns the
	// backend study resource name.
	CreateStudy(ctx context.Context, xid int64, cfg *spb.StudyConfig) (string, error)
	// ListTrials returns every trial of the study identified by xid.
	ListTrials(ctx context.Context, xid int64) ([]Trial, error)
	// SuggestTrials returns up to count trials for clientID. Trials already suggested to clientID
	// that are not completed are returned first, so a repeated call returns them again.
	SuggestTrials(ctx context.Context, xid int64, count int, clientID string) ([]Trial, error)
	// CompleteTrial records the outcome of trial trialID. Completing a completed trial is not an
	// error.
	CompleteTrial(ctx context.Context, xid int64, trialID string, outcome TrialOutcome) error
	// CompleteStudy marks the study identified by xid completed in the engine. It is idempotent.
	CompleteStudy(ctx context.Context, xid int64) error
	// IsStudyCompleted reports whether the study identified by xid is completed in the engine, after
	// which it accepts no new trials.
	IsStudyCompleted(ctx context.Context, xid int64) (bool, error)
}

// TrialOutcome is the result of a trial that the engine records.
type TrialOutcome struct {
	// Infeasible marks a trial that failed to run or report its objective; the objective is ignored.
	Infeasible bool
	// InfeasibleReason explains why an infeasible trial failed.
	InfeasibleReason string
	// ObjectiveMetricID names the objective metric of the study.
	ObjectiveMetricID string
	// ObjectiveValue is the objective that a feasible trial reported.
	ObjectiveValue float64
}
