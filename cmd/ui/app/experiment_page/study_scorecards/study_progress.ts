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

import { Experiment, ExperimentStatus, StudyConfig } from 'app/protos/experiment_state_server';

export interface StudyCountBuckets {
  readonly completed: bigint;
  readonly active: bigint;
  readonly failed: bigint;
  readonly stopped: bigint;
  readonly other: bigint;
}
export type StudyCounts =
  | { readonly kind: 'known'; readonly total: bigint; readonly buckets: StudyCountBuckets }
  | { readonly kind: 'unknown' };
export type StudyBudget =
  | { readonly kind: 'known'; readonly maxTrialBudget: bigint }
  | { readonly kind: 'unknown' };
export type StudyLifecycle =
  | 'launching'
  | 'draining_exhausted'
  | 'draining_completing'
  | 'finalizing'
  | 'completed'
  | 'failed'
  | 'inactive'
  | 'unknown';
export interface StudyProgressSummary {
  readonly counts: StudyCounts;
  readonly budget: StudyBudget;
  readonly progressPercent: number | null;
  readonly lifecycle: StudyLifecycle;
}

const DIGITS_RE = /^\d+$/;
const ZERO: StudyCountBuckets = { completed: 0n, active: 0n, failed: 0n, stopped: 0n, other: 0n };
const ACTIVE = new Set(
  'INITIALIZING SCHEDULING STARTING RUNNING PARTIALLY_FAILED STOPPING RESTARTING DESCHEDULING SCHEDULING_PAUSED'.split(
    ' ',
  ),
);

function parseWireCount(raw: unknown): bigint | null {
  if (typeof raw === 'string') return DIGITS_RE.test(raw) ? BigInt(raw) : null;
  return typeof raw === 'number' && Number.isSafeInteger(raw) && raw >= 0 ? BigInt(raw) : null;
}

function classifyBucket(state: string | undefined): keyof StudyCountBuckets {
  if (state === 'COMPLETED') return 'completed';
  if (state === 'FAILED') return 'failed';
  if (state === 'STOPPED') return 'stopped';
  return state && ACTIVE.has(state) ? 'active' : 'other';
}

function sumStateCounts(entries: readonly ExperimentStatus.StateCount[]): StudyCounts {
  const buckets: Record<keyof StudyCountBuckets, bigint> = { ...ZERO };
  let total = 0n;
  for (const entry of entries) {
    const count = entry && typeof entry === 'object' ? parseWireCount(entry.count) : null;
    if (count === null) return { kind: 'unknown' };
    buckets[classifyBucket(entry.state)] += count;
    total += count;
  }
  return { kind: 'known', total, buckets };
}

export function decodeStudyCounts(status: ExperimentStatus | null | undefined): StudyCounts {
  if (status == null) return { kind: 'unknown' };
  if (status.childStateCounts === undefined) {
    const known =
      (status.activeState && status.activeState !== 'ACTIVE_STATE_UNSPECIFIED') ||
      (status.launchState && status.launchState !== 'LAUNCH_STATE_UNSPECIFIED');
    return known ? { kind: 'known', total: 0n, buckets: ZERO } : { kind: 'unknown' };
  }
  return Array.isArray(status.childStateCounts)
    ? sumStateCounts(status.childStateCounts)
    : { kind: 'unknown' };
}

export function decodeStudyBudget(studyConfig: StudyConfig | null | undefined): StudyBudget {
  const raw = studyConfig?.maxTrialBudget;
  return typeof raw === 'number' && Number.isInteger(raw) && raw > 0
    ? { kind: 'known', maxTrialBudget: BigInt(raw) }
    : { kind: 'unknown' };
}

export function computeProgressPercent(counts: StudyCounts, budget: StudyBudget): number | null {
  if (counts.kind !== 'known' || budget.kind !== 'known') return null;
  if (counts.total >= budget.maxTrialBudget) return 100;
  return Number((counts.total * 100n) / budget.maxTrialBudget);
}

function deriveCompletedLifecycle(
  status: ExperimentStatus,
  counts: StudyCounts,
  budget: StudyBudget,
): StudyLifecycle {
  if (status.activeState === 'ACTIVE') {
    return counts.kind === 'known' &&
      budget.kind === 'known' &&
      counts.total >= budget.maxTrialBudget
      ? 'draining_exhausted'
      : 'draining_completing';
  }
  if (status.activeState === 'INACTIVE') {
    return status.studyFinalizationPending === true ? 'finalizing' : 'completed';
  }
  return 'unknown';
}

export function deriveStudyLifecycle(
  status: ExperimentStatus | null | undefined,
  counts: StudyCounts,
  budget: StudyBudget,
): StudyLifecycle {
  if (status == null) return 'unknown';
  if (status.launchState === 'FAILED') return 'failed';
  if (status.launchState === 'LAUNCHING' && status.activeState === 'ACTIVE') return 'launching';
  if (status.launchState === 'COMPLETED') return deriveCompletedLifecycle(status, counts, budget);
  return status.activeState === 'INACTIVE' ? 'inactive' : 'unknown';
}

export function decodeStudyProgress(
  experiment: Experiment | null | undefined,
): StudyProgressSummary {
  const counts = decodeStudyCounts(experiment?.status);
  const budget = decodeStudyBudget(experiment?.studyConfig);
  return {
    counts,
    budget,
    progressPercent: computeProgressPercent(counts, budget),
    lifecycle: deriveStudyLifecycle(experiment?.status, counts, budget),
  };
}
