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

package experiment

import (
	"context"
	"fmt"
	"strconv"
	"unicode/utf8"

	"google.golang.org/protobuf/types/known/timestamppb"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/pkg/components/store"
)

const (
	// maxTrialBudgetParameter is the hpo component parameter that limits the trial budget of a study.
	maxTrialBudgetParameter = "maxTrialBudget"
	// defaultMaxTrialBudget limits the trial budget of a study when the hpo component does not set a
	// valid maxTrialBudget parameter.
	defaultMaxTrialBudget = 1000
	// maxParallelTrialsParameter is the hpo component parameter that limits the parallel trials of a study.
	maxParallelTrialsParameter = "maxParallelTrials"
	// defaultMaxParallelTrials limits the parallel trials of a study when the hpo component does not
	// set a valid maxParallelTrials parameter.
	defaultMaxParallelTrials = 100
	// maxLoggedParameterLen bounds how many bytes of an invalid parameter value are logged.
	maxLoggedParameterLen = 64
)

// clampStudyLimits caps the max_trial_budget and max_parallel_trials of a study exp at the limits
// of the hpo component among recs, attaching a WARNING status message for each lowered field.
// Experiments that are not studies are left unchanged.
func clampStudyLimits(ctx context.Context, exp *essmsgpb.Experiment, recs []*store.ComponentRecord) {
	cfg := exp.GetStudyConfig()
	if exp.GetExperimentType() != essmsgpb.Experiment_STUDY || cfg == nil {
		return
	}
	hpo := findComponentRecord(recs, hpoComponentName)
	clampStudyLimit(ctx, exp, hpo, "max_trial_budget", maxTrialBudgetParameter, defaultMaxTrialBudget, &cfg.MaxTrialBudget)
	clampStudyLimit(ctx, exp, hpo, "max_parallel_trials", maxParallelTrialsParameter, defaultMaxParallelTrials, &cfg.MaxParallelTrials)
}

// clampStudyLimit caps *target at the positive int32 parameter paramName of rec (falling back to
// defaultLimit), and attaches a distinct WARNING status message when it lowers *target.
func clampStudyLimit(ctx context.Context, exp *essmsgpb.Experiment, rec *store.ComponentRecord, fieldName, paramName string, defaultLimit int32, target *int32) {
	limit := positiveInt32Parameter(ctx, rec, paramName, defaultLimit)
	requested := *target
	if requested <= limit {
		return
	}
	*target = limit
	if exp.Status == nil {
		exp.Status = &essmsgpb.ExperimentStatus{}
	}
	text := fmt.Sprintf("%s %d exceeds the %s component limit; clamped to %d", fieldName, requested, hpoComponentName, limit)
	attachWarningMessage(exp.Status, &essmsgpb.StructuredMessage{
		Severity:       essmsgpb.StructuredMessage_WARNING,
		Source:         essmsgpb.StructuredMessage_XMANAGER_BACKEND,
		UserFacingText: text,
		CreateTime:     timestamppb.Now(),
	}, text)
}

// logStudyLimitClamps logs when the committed study config created holds a lower max_trial_budget
// or max_parallel_trials than the requested one. It runs once after the transaction commits,
// rather than once per transaction attempt.
func logStudyLimitClamps(ctx context.Context, requested, created *essmsgpb.StudyConfig) {
	if requested == nil || created == nil {
		return
	}
	if created.GetMaxTrialBudget() < requested.GetMaxTrialBudget() {
		logging.Warn(ctx, "Clamped study trial budget to the hpo component limit",
			"requested", requested.GetMaxTrialBudget(), "limit", created.GetMaxTrialBudget())
	}
	if created.GetMaxParallelTrials() < requested.GetMaxParallelTrials() {
		logging.Warn(ctx, "Clamped study parallel trials to the hpo component limit",
			"requested", requested.GetMaxParallelTrials(), "limit", created.GetMaxParallelTrials())
	}
}

// positiveInt32Parameter returns the positive int32 parameter paramName of the hpo record rec, or
// defaultLimit when rec is nil or the parameter is missing, malformed, or not positive. The
// fallback is logged on every transaction attempt that reads the record.
func positiveInt32Parameter(ctx context.Context, rec *store.ComponentRecord, paramName string, defaultLimit int32) int32 {
	var raw string
	if rec != nil {
		raw = rec.Spec.GetParameters()[paramName]
	}
	limit, err := strconv.ParseInt(raw, 10, 32)
	if err != nil || limit <= 0 {
		logging.Warn(ctx, "Missing or invalid hpo component parameter, using the default study limit",
			"parameter", paramName, "value", truncateForLog(raw), "default", defaultLimit)
		return defaultLimit
	}
	return int32(limit)
}

// findComponentRecord returns the record named name among recs, or nil.
func findComponentRecord(recs []*store.ComponentRecord, name string) *store.ComponentRecord {
	for _, rec := range recs {
		if rec.Name == name {
			return rec
		}
	}
	return nil
}

// truncateForLog quotes at most the first maxLoggedParameterLen bytes of value, cut on a rune
// boundary, so that a log line cannot be forged with control characters or grow unbounded.
func truncateForLog(value string) string {
	if len(value) > maxLoggedParameterLen {
		cut := maxLoggedParameterLen
		for cut > 0 && !utf8.RuneStart(value[cut]) {
			cut--
		}
		value = value[:cut]
	}
	return strconv.Quote(value)
}
