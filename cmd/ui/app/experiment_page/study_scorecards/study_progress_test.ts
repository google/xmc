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

import { Experiment } from 'app/protos/experiment_state_server';

import {
  computeProgressPercent,
  decodeStudyBudget,
  decodeStudyCounts,
  decodeStudyProgress,
  deriveStudyLifecycle,
} from './study_progress';

describe('study_progress', () => {
  it('handles unknown vs zero counts across status/childStateCounts combinations', () => {
    const zero = {
      kind: 'known',
      total: 0n,
      buckets: { completed: 0n, active: 0n, failed: 0n, stopped: 0n, other: 0n },
    };
    expect(decodeStudyCounts(undefined)).toEqual({ kind: 'unknown' });
    expect(decodeStudyCounts(null)).toEqual({ kind: 'unknown' });
    expect(decodeStudyCounts({})).toEqual({ kind: 'unknown' });
    expect(
      decodeStudyCounts({
        activeState: 'ACTIVE_STATE_UNSPECIFIED',
        launchState: 'LAUNCH_STATE_UNSPECIFIED',
      }),
    ).toEqual({ kind: 'unknown' });
    expect(decodeStudyCounts({ activeState: 'ACTIVE' })).toEqual(zero);
    expect(decodeStudyCounts({ activeState: 'ACTIVE', childStateCounts: null as never })).toEqual(
      zero,
    );
    expect(decodeStudyCounts({ childStateCounts: null as never })).toEqual({ kind: 'unknown' });
    expect(decodeStudyCounts({ launchState: 'LAUNCHING' })).toEqual(zero);
    expect(decodeStudyCounts({ childStateCounts: [] })).toEqual(zero);
  });

  it('parses >53-bit BigInt strings, safe integers, duplicates, and all 13 WorkUnitState values', () => {
    expect(
      decodeStudyCounts({
        childStateCounts: [
          { state: 'COMPLETED', count: '9007199254740993' },
          { state: 'RUNNING', count: 2 },
        ],
      }),
    ).toEqual({
      kind: 'known',
      total: 9007199254740995n,
      buckets: { completed: 9007199254740993n, active: 2n, failed: 0n, stopped: 0n, other: 0n },
    });

    const allStates = decodeStudyCounts({
      childStateCounts: [
        { state: 'FAILED', count: '2' },
        { state: 'RUNNING', count: '3' },
        { state: 'COMPLETED', count: '4' },
        { state: 'STOPPED', count: '5' },
        { state: 'INITIALIZING', count: '1' },
        { state: 'SCHEDULING', count: '1' },
        { state: 'STARTING', count: '1' },
        { state: 'PARTIALLY_FAILED', count: '1' },
        { state: 'STOPPING', count: '1' },
        { state: 'RESTARTING', count: '1' },
        { state: 'DESCHEDULING', count: '1' },
        { state: 'SCHEDULING_PAUSED', count: '1' },
        { state: 'WORK_UNIT_STATE_UNSPECIFIED', count: '2' },
        { state: 'COMPLETED', count: '6' },
        { state: 'FUTURE_NEW_STATE', count: '3' },
      ],
    });
    expect(allStates).toEqual({
      kind: 'known',
      total: 33n,
      buckets: { completed: 10n, active: 11n, failed: 2n, stopped: 5n, other: 5n },
    });
  });

  it.each(['-1', '1.5', 'NaN', '12abc', '', -1, 1.5, Number.NaN, null, undefined])(
    'returns unknown when any count is malformed (%s)',
    (badCount) => {
      expect(
        decodeStudyCounts({
          childStateCounts: [
            { state: 'COMPLETED', count: '5' },
            { state: 'RUNNING', count: badCount as string },
          ],
        }),
      ).toEqual({ kind: 'unknown' });
    },
  );

  it('decodes budget and clamps progress percentage at 100', () => {
    const budget = decodeStudyBudget({ maxTrialBudget: 10 });
    expect(budget).toEqual({ kind: 'known', maxTrialBudget: 10n });
    expect(decodeStudyBudget({ maxTrialBudget: 0 })).toEqual({ kind: 'unknown' });
    expect(decodeStudyBudget({ maxTrialBudget: -3 })).toEqual({ kind: 'unknown' });
    expect(decodeStudyBudget({ maxTrialBudget: 2.5 })).toEqual({ kind: 'unknown' });
    expect(decodeStudyBudget(undefined)).toEqual({ kind: 'unknown' });

    const partial = decodeStudyCounts({ childStateCounts: [{ state: 'COMPLETED', count: '3' }] });
    const over = decodeStudyCounts({ childStateCounts: [{ state: 'COMPLETED', count: '15' }] });
    expect(computeProgressPercent(partial, budget)).toBe(30);
    expect(computeProgressPercent(over, budget)).toBe(100);
    expect(computeProgressPercent({ kind: 'unknown' }, budget)).toBeNull();
    expect(computeProgressPercent(partial, { kind: 'unknown' })).toBeNull();
  });

  it('derives all study lifecycle states and decodes full Experiment summary', () => {
    const budget = decodeStudyBudget({ maxTrialBudget: 10 });
    const zero = decodeStudyCounts({ activeState: 'ACTIVE' });
    const partial = decodeStudyCounts({ childStateCounts: [{ state: 'RUNNING', count: '4' }] });
    const full = decodeStudyCounts({ childStateCounts: [{ state: 'COMPLETED', count: '10' }] });

    expect(
      deriveStudyLifecycle({ launchState: 'LAUNCHING', activeState: 'ACTIVE' }, zero, budget),
    ).toBe('launching');
    expect(
      deriveStudyLifecycle({ launchState: 'COMPLETED', activeState: 'ACTIVE' }, partial, budget),
    ).toBe('draining_completing');
    expect(
      deriveStudyLifecycle({ launchState: 'COMPLETED', activeState: 'ACTIVE' }, full, budget),
    ).toBe('draining_exhausted');
    expect(
      deriveStudyLifecycle(
        { launchState: 'COMPLETED', activeState: 'INACTIVE', studyFinalizationPending: true },
        partial,
        budget,
      ),
    ).toBe('finalizing');
    expect(
      deriveStudyLifecycle(
        { launchState: 'COMPLETED', activeState: 'INACTIVE', studyFinalizationPending: false },
        partial,
        budget,
      ),
    ).toBe('completed');
    expect(
      deriveStudyLifecycle({ launchState: 'FAILED', activeState: 'INACTIVE' }, zero, budget),
    ).toBe('failed');
    expect(
      deriveStudyLifecycle(
        { launchState: 'LAUNCH_STATE_UNSPECIFIED', activeState: 'INACTIVE' },
        zero,
        budget,
      ),
    ).toBe('inactive');
    expect(deriveStudyLifecycle(undefined, { kind: 'unknown' }, budget)).toBe('unknown');

    const experiment: Experiment = {
      experimentType: 'STUDY',
      studyConfig: { maxTrialBudget: 10 },
      status: {
        launchState: 'COMPLETED',
        activeState: 'ACTIVE',
        childStateCounts: [
          { state: 'COMPLETED', count: '3' },
          { state: 'RUNNING', count: '2' },
          { state: 'STOPPED', count: '1' },
        ],
      },
    };
    expect(decodeStudyProgress(experiment)).toEqual({
      counts: {
        kind: 'known',
        total: 6n,
        buckets: { completed: 3n, active: 2n, failed: 0n, stopped: 1n, other: 0n },
      },
      budget: { kind: 'known', maxTrialBudget: 10n },
      progressPercent: 60,
      lifecycle: 'draining_completing',
    });
  });
});
