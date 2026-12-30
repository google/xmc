// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package k8sclient

import (
	"context"
	"errors"
	"fmt"
	"strconv"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	esspb "xmanager_cloud/api/protos/experiment"
	actuatortaskpb "xmanager_cloud/api/protos/task_queue"
	"xmanager_cloud/cmd/actuator/actuationerrors"
	"xmanager_cloud/internal/grpcerr"
	constants "xmanager_cloud/internal/kubernetes/common/constants"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/validator"
)

// isCreateAllowedState is an allow-list, not a deny-list. UNSPECIFIED (which
// is also what a missing status reads as), PARTIALLY_FAILED, DESCHEDULING,
// SCHEDULING_PAUSED, and any state added to the enum later must not create a
// JobSet until someone deliberately adds them here.
func isCreateAllowedState(state esspb.WorkUnitStatus_WorkUnitState) bool {
	switch state {
	case esspb.WorkUnitStatus_INITIALIZING,
		esspb.WorkUnitStatus_SCHEDULING,
		esspb.WorkUnitStatus_STARTING,
		esspb.WorkUnitStatus_RUNNING,
		esspb.WorkUnitStatus_RESTARTING:
		return true
	default:
		return false
	}
}

// checkCreateWorkUnitAllowed reports whether a JobSet may be created for
// target. When it returns an ErrCreateSkipped error, the bool says whether
// phase-1 cleanup may delete an existing JobSet for the target: only when
// that JobSet can only be an orphan (the execution is stopping/stopped, was
// superseded, or is gone from storage). A COMPLETED or FAILED execution's
// JobSet is the finished workload, kept for its TTL; a duplicate CREATE
// arriving after completion must not delete it.
func (c *Client) checkCreateWorkUnitAllowed(ctx context.Context, target string) (bool, error) {
	if c.storage == nil {
		return false, fmt.Errorf("storage client is not initialized; refusing to create JobSet for target %q", target)
	}

	xid, wid, targetEID, err := validator.ValidateWorkUnitExecutionName(target)
	if err != nil {
		return false, fmt.Errorf("failed to parse target %q: %w", target, err)
	}

	wue, err := c.storage.FetchCurrentWorkUnitExecution(ctx, xid, wid)
	if err != nil {
		if errors.Is(err, grpcerr.ErrNotFound) || status.Code(err) == codes.NotFound {
			return true, actuationerrors.NewCreateSkippedError("work unit for target %q not found in storage", target)
		}
		return false, actuationerrors.MarkRetryable(fmt.Errorf("failed to fetch current work unit execution for %q: %w", target, err))
	}

	if wue == nil {
		return true, actuationerrors.NewCreateSkippedError("current work unit execution for target %q is missing in storage", target)
	}

	_, _, currentEID, err := validator.ValidateWorkUnitExecutionName(wue.GetName())
	if err != nil {
		return false, fmt.Errorf("failed to parse stored execution name %q for target %q: %w", wue.GetName(), target, err)
	}
	if currentEID != targetEID {
		return true, actuationerrors.NewCreateSkippedError(
			"target %q superseded by execution %d", target, currentEID,
		)
	}
	if state := wue.GetStatus().GetState(); !isCreateAllowedState(state) {
		cleanup := state == esspb.WorkUnitStatus_STOPPING || state == esspb.WorkUnitStatus_STOPPED
		return cleanup, actuationerrors.NewCreateSkippedError(
			"target %q is in state %s", target, state.String(),
		)
	}
	return false, nil
}

func (c *Client) findJobSetForCleanup(ctx context.Context, payload *actuatortaskpb.ActuatorPayload) (*unstructured.Unstructured, error) {
	target := payload.GetTarget()
	if namespace := getNamespaceFromWorkUnit(payload.GetWorkUnit()); namespace != "" {
		return c.getJobSetByTargetAndNamespace(ctx, target, namespace)
	}

	// No queue/namespace is known, so list by name across namespaces. The
	// name only encodes xid/wid, so another namespace can hold a same-named
	// JobSet that is not this execution's; keep only exact ownership matches
	// instead of failing (and retrying forever) on the extra copy.
	xid, wid, targetEID, err := validator.ValidateWorkUnitExecutionName(target)
	if err != nil {
		return nil, fmt.Errorf("failed to parse target %q: %w", target, err)
	}
	jobSetName := buildJobSetName(target)
	jobSets, err := c.dynamicClient.Resource(JobSetGVR).List(ctx, metav1.ListOptions{
		FieldSelector: fmt.Sprintf("metadata.name=%s", jobSetName),
	})
	if err != nil {
		return nil, fmt.Errorf("failed to list JobSets for cleanup of %q: %w", target, err)
	}
	var matches []*unstructured.Unstructured
	for i := range jobSets.Items {
		if isOwnedJobSetForExecution(&jobSets.Items[i], xid, wid, targetEID) {
			matches = append(matches, &jobSets.Items[i])
		}
	}
	if len(matches) == 0 {
		return nil, nil
	}
	if len(matches) > 1 {
		return nil, fmt.Errorf("multiple JobSets found for %q during cleanup", jobSetName)
	}
	return matches[0], nil
}

// isOwnedJobSetForExecution requires every identity label the JobSet builder
// sets to match the target. Checking the execution ID alone let cleanup
// delete a same-named JobSet belonging to a different experiment/work unit.
func isOwnedJobSetForExecution(jobSet *unstructured.Unstructured, xid, wid, targetEID int64) bool {
	if jobSet == nil || jobSet.GetDeletionTimestamp() != nil {
		return false
	}
	labels := jobSet.GetLabels()
	if labels[constants.ManagedByLabel] != constants.XmcLabelValue {
		return false
	}
	if labels[constants.ExperimentIDLabel] != strconv.FormatInt(xid, 10) ||
		labels[constants.WorkUnitIDLabel] != strconv.FormatInt(wid, 10) {
		return false
	}
	eidStr := strconv.FormatInt(targetEID, 10)
	return labels[constants.ExecutionIDLabel] == eidStr ||
		jobSet.GetAnnotations()[constants.ExecutionIDLabel] == eidStr
}

func cleanupJobSetNamespace(jobSet *unstructured.Unstructured, workUnit *esspb.WorkUnit) string {
	if ns := jobSet.GetNamespace(); ns != "" {
		return ns
	}
	return getNamespaceFromWorkUnit(workUnit)
}

func (c *Client) cleanupSkippedJobSet(ctx context.Context, payload *actuatortaskpb.ActuatorPayload) error {
	target := payload.GetTarget()
	xid, wid, targetEID, err := validator.ValidateWorkUnitExecutionName(target)
	if err != nil {
		return nil
	}

	jobSet, err := c.findJobSetForCleanup(ctx, payload)
	if err != nil {
		return actuationerrors.MarkRetryable(fmt.Errorf("failed to query JobSet for cleanup of skipped target %q: %w", target, err))
	}
	if !isOwnedJobSetForExecution(jobSet, xid, wid, targetEID) {
		return nil
	}

	ns := cleanupJobSetNamespace(jobSet, payload.GetWorkUnit())
	if delErr := c.deleteJobSetByUID(ctx, ns, jobSet.GetName(), jobSet.GetUID()); delErr != nil {
		return actuationerrors.MarkRetryable(fmt.Errorf("failed to delete orphaned JobSet for skipped target %q: %w", target, delErr))
	}
	return nil
}

func (c *Client) createOrFindJobSet(ctx context.Context, payload *actuatortaskpb.ActuatorPayload) (*unstructured.Unstructured, error) {
	act := payload.GetAction().GetCreate()
	priorities := Priorities{
		WorkUnitPriority:   payload.GetWorkUnit().GetPriority(),
		ExperimentPriority: act.GetExperimentPriority(),
	}

	jobSet, err := c.createJobSet(ctx, payload.GetWorkUnit(), payload.GetTarget(), act.GetAuthor(), payload.GetCreateTime().AsTime(), priorities)
	if err == nil {
		return jobSet, nil
	}
	if !apierrors.IsAlreadyExists(err) {
		return nil, err
	}

	existing, vErr := c.verifyDuplicateJobSet(ctx, payload)
	if vErr != nil {
		return nil, vErr
	}
	logging.Info(ctx, "JobSet already exists for target and matches execution ID, treating as duplicate success", "target", payload.GetTarget())
	return existing, nil
}

// restartWorkUnitWithStateGuard applies the CREATE storage guard to RESTART.
// A restart creates a JobSet for the new execution in the payload, so that
// execution is what storage must still show as current and active. Without
// this, a RESTART delivered after the user stopped the work unit (or after a
// further restart superseded it) recreated a JobSet for a dead execution.
func (c *Client) restartWorkUnitWithStateGuard(ctx context.Context, payload *actuatortaskpb.ActuatorPayload) error {
	newTarget := payload.GetWorkUnit().GetCurrentWorkUnitExecution().GetName()
	if newTarget == "" {
		return fmt.Errorf("restart payload for target %q has no new execution", payload.GetTarget())
	}
	// Cleanup and duplicate checks key off the execution being created.
	guardPayload := proto.Clone(payload).(*actuatortaskpb.ActuatorPayload)
	guardPayload.Target = proto.String(newTarget)

	if cleanup, err := c.checkCreateWorkUnitAllowed(ctx, newTarget); err != nil {
		if cleanup && errors.Is(err, actuationerrors.ErrCreateSkipped) {
			if cleanupErr := c.cleanupSkippedJobSet(ctx, guardPayload); cleanupErr != nil {
				return cleanupErr
			}
		}
		return err
	}

	act := payload.GetAction().GetRestart()
	priorities := Priorities{
		WorkUnitPriority:   payload.GetWorkUnit().GetPriority(),
		ExperimentPriority: act.GetExperimentPriority(),
	}
	jobSet, err := c.restartJobSet(ctx, payload.GetWorkUnit(), payload.GetTarget(), act.GetAuthor(), payload.GetCreateTime().AsTime(), priorities)
	if err != nil {
		return err
	}
	if jobSet == nil {
		// Discarded by the preconditions validator; nothing was created.
		return nil
	}

	_, recheckErr := c.checkCreateWorkUnitAllowed(ctx, newTarget)
	if recheckErr == nil {
		return nil
	}
	if !errors.Is(recheckErr, actuationerrors.ErrCreateSkipped) {
		return recheckErr
	}
	ns := cleanupJobSetNamespace(jobSet, payload.GetWorkUnit())
	if delErr := c.deleteJobSetByUID(ctx, ns, jobSet.GetName(), jobSet.GetUID()); delErr != nil {
		return actuationerrors.MarkRetryable(fmt.Errorf(
			"work unit %q became ineligible after JobSet creation during restart (%v), and cleanup failed: %w",
			newTarget, recheckErr, delErr,
		))
	}
	return recheckErr
}

func (c *Client) createWorkUnitWithStateGuard(ctx context.Context, payload *actuatortaskpb.ActuatorPayload) error {
	target := payload.GetTarget()
	if cleanup, err := c.checkCreateWorkUnitAllowed(ctx, target); err != nil {
		if cleanup && errors.Is(err, actuationerrors.ErrCreateSkipped) {
			if cleanupErr := c.cleanupSkippedJobSet(ctx, payload); cleanupErr != nil {
				return cleanupErr
			}
		}
		return err
	}

	jobSet, err := c.createOrFindJobSet(ctx, payload)
	if err != nil {
		return err
	}
	if jobSet == nil {
		return fmt.Errorf("createOrFindJobSet returned nil JobSet for target %q", target)
	}

	_, recheckErr := c.checkCreateWorkUnitAllowed(ctx, target)
	if recheckErr == nil {
		return nil
	}
	if !errors.Is(recheckErr, actuationerrors.ErrCreateSkipped) {
		return recheckErr
	}

	ns := cleanupJobSetNamespace(jobSet, payload.GetWorkUnit())
	if delErr := c.deleteJobSetByUID(ctx, ns, jobSet.GetName(), jobSet.GetUID()); delErr != nil {
		return actuationerrors.MarkRetryable(fmt.Errorf(
			"work unit %q became ineligible after JobSet creation (%v), and cleanup failed: %w",
			target, recheckErr, delErr,
		))
	}
	return recheckErr
}
