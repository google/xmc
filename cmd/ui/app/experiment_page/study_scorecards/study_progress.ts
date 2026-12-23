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

import { Experiment, ExperimentStatus } from 'app/protos/experiment_state_server';

const DECIMAL_DIGITS_PATTERN = /^\d+$/;
const ACTIVE_WORK_UNIT_STATES = new Set([
  'INITIALIZING',
  'SCHEDULING',
  'STARTING',
  'RUNNING',
  'PARTIALLY_FAILED',
  'STOPPING',
  'RESTARTING',
  'DESCHEDULING',
  'SCHEDULING_PAUSED',
]);

export interface StudyCountBuckets {
  readonly total: bigint;
  readonly completed: bigint;
  readonly active: bigint;
  readonly failed: bigint;
  readonly stopped: bigint;
  readonly other: bigint;
}
export type StudyLifecyclePhase =
  | 'launching'
  | 'draining'
  | 'finalizing'
  | 'completed'
  | 'failed'
  | 'inactive'
  | 'unknown';
export type StudyLifecycleTone = 'active' | 'pending' | 'completed' | 'error' | 'neutral';
export interface StudyLifecycleState {
  readonly phase: StudyLifecyclePhase;
  readonly label: string;
  readonly tone: StudyLifecycleTone;
}
export interface StudyProgressSummary {
  readonly counts: StudyCountBuckets | null;
  readonly budget: bigint | null;
  readonly progressPercent: number | null;
  readonly lifecycle: StudyLifecycleState;
}
type CountBucketKey = 'completed' | 'active' | 'failed' | 'stopped' | 'other';
const ZERO_BUCKETS: StudyCountBuckets = {
  total: 0n,
  completed: 0n,
  active: 0n,
  failed: 0n,
  stopped: 0n,
  other: 0n,
};

/** Parses a proto int64 count (decimal string or non-negative safe integer) into bigint. */
export function parseBigIntCount(raw: unknown): bigint | null {
  if (typeof raw === 'string') return DECIMAL_DIGITS_PATTERN.test(raw) ? BigInt(raw) : null;
  if (typeof raw === 'number') return Number.isSafeInteger(raw) && raw >= 0 ? BigInt(raw) : null;
  return null;
}

function classifyWorkUnitState(state: string | undefined): CountBucketKey {
  if (state === 'COMPLETED') return 'completed';
  if (state === 'FAILED') return 'failed';
  if (state === 'STOPPED') return 'stopped';
  return state !== undefined && ACTIVE_WORK_UNIT_STATES.has(state) ? 'active' : 'other';
}

function sumStateCounts(
  entries: ReadonlyArray<ExperimentStatus.StateCount>,
): StudyCountBuckets | null {
  const totals = { ...ZERO_BUCKETS };
  for (const entry of entries) {
    if (entry == null || typeof entry !== 'object') return null;
    const parsed = parseBigIntCount(entry.count);
    if (parsed === null) return null;
    totals[classifyWorkUnitState(entry.state)] += parsed;
  }
  totals.total = totals.completed + totals.active + totals.failed + totals.stopped + totals.other;
  return totals;
}

/** Decodes `ExperimentStatus.childStateCounts` into bigint buckets, or null when unknown. */
export function decodeChildStateCounts(
  status: ExperimentStatus | null | undefined,
): StudyCountBuckets | null {
  if (status == null) return null;
  if (status.childStateCounts === undefined) {
    const known =
      (status.activeState && status.activeState !== 'ACTIVE_STATE_UNSPECIFIED') ||
      (status.launchState && status.launchState !== 'LAUNCH_STATE_UNSPECIFIED');
    return known ? ZERO_BUCKETS : null;
  }
  return Array.isArray(status.childStateCounts) ? sumStateCounts(status.childStateCounts) : null;
}

/** Extracts the positive effective trial budget from `studyConfig.maxTrialBudget`. */
export function decodeEffectiveBudget(experiment: Experiment | null | undefined): bigint | null {
  const raw = experiment?.studyConfig?.maxTrialBudget;
  return typeof raw === 'number' && Number.isInteger(raw) && raw > 0 ? BigInt(raw) : null;
}

/** Computes a clamped 0..100 progress percentage using bigint arithmetic. */
export function computeProgressPercent(
  dispatched: bigint | null,
  budget: bigint | null,
): number | null {
  if (dispatched === null || budget === null || budget <= 0n) return null;
  if (dispatched >= budget) return 100;
  return dispatched <= 0n ? 0 : Number((dispatched * 100n) / budget);
}

const UNKNOWN_LIFECYCLE: StudyLifecycleState = {
  phase: 'unknown',
  label: 'Unknown',
  tone: 'neutral',
};

function deriveCompletedLaunchLifecycle(
  status: ExperimentStatus,
  dispatched: bigint | null,
  budget: bigint | null,
): StudyLifecycleState {
  if (status.activeState === 'ACTIVE') {
    const atBudget = dispatched !== null && budget !== null && dispatched >= budget;
    return {
      phase: 'draining',
      label: atBudget ? 'Budget reached — draining' : 'Completing — draining',
      tone: 'active',
    };
  }
  if (status.activeState === 'INACTIVE') {
    return status.studyFinalizationPending === true
      ? { phase: 'finalizing', label: 'Finalizing study', tone: 'pending' }
      : { phase: 'completed', label: 'Completed', tone: 'completed' };
  }
  return UNKNOWN_LIFECYCLE;
}

/** Derives the study lifecycle phase and display label from status and budget state. */
export function deriveStudyLifecycle(
  status: ExperimentStatus | null | undefined,
  dispatched: bigint | null,
  budget: bigint | null,
): StudyLifecycleState {
  if (status == null) return UNKNOWN_LIFECYCLE;
  if (status.launchState === 'FAILED')
    return { phase: 'failed', label: 'Launch failed', tone: 'error' };
  if (status.launchState === 'LAUNCHING' && status.activeState === 'ACTIVE') {
    return { phase: 'launching', label: 'Launching', tone: 'active' };
  }
  if (status.launchState === 'COMPLETED')
    return deriveCompletedLaunchLifecycle(status, dispatched, budget);
  return status.activeState === 'INACTIVE'
    ? { phase: 'inactive', label: 'Inactive', tone: 'neutral' }
    : UNKNOWN_LIFECYCLE;
}

/** Derives the complete trial budget and lifecycle summary for a STUDY experiment. */
export function deriveStudyProgress(
  experiment: Experiment | null | undefined,
): StudyProgressSummary {
  const counts = decodeChildStateCounts(experiment?.status);
  const budget = decodeEffectiveBudget(experiment);
  const dispatched = counts?.total ?? null;
  return {
    counts,
    budget,
    progressPercent: computeProgressPercent(dispatched, budget),
    lifecycle: deriveStudyLifecycle(experiment?.status, dispatched, budget),
  };
}
