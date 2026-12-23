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
  decodeChildStateCounts,
  decodeEffectiveBudget,
  deriveStudyLifecycle,
  deriveStudyProgress,
  parseBigIntCount,
} from './study_progress';

describe('study_progress', () => {
  describe('parseBigIntCount', () => {
    it('parses canonical decimal strings including >53-bit integers', () => {
      expect(parseBigIntCount('0')).toBe(0n);
      expect(parseBigIntCount('42')).toBe(42n);
      expect(parseBigIntCount('9007199254740993')).toBe(9007199254740993n);
    });

    it('accepts non-negative safe integers for legacy mock fixtures', () => {
      expect(parseBigIntCount(0)).toBe(0n);
      expect(parseBigIntCount(15)).toBe(15n);
      expect(parseBigIntCount(Number.MAX_SAFE_INTEGER)).toBe(BigInt(Number.MAX_SAFE_INTEGER));
    });

    it('rejects malformed, negative, float, NaN, and unsafe integer inputs', () => {
      expect(parseBigIntCount('')).toBeNull();
      expect(parseBigIntCount('-1')).toBeNull();
      expect(parseBigIntCount('+1')).toBeNull();
      expect(parseBigIntCount('1.5')).toBeNull();
      expect(parseBigIntCount('1e3')).toBeNull();
      expect(parseBigIntCount('NaN')).toBeNull();
      expect(parseBigIntCount(' 1')).toBeNull();
      expect(parseBigIntCount(-1)).toBeNull();
      expect(parseBigIntCount(1.5)).toBeNull();
      expect(parseBigIntCount(Number.NaN)).toBeNull();
      expect(parseBigIntCount(Number.POSITIVE_INFINITY)).toBeNull();
      expect(parseBigIntCount(Number.MAX_SAFE_INTEGER + 1)).toBeNull();
      expect(parseBigIntCount(null)).toBeNull();
      expect(parseBigIntCount(undefined)).toBeNull();
      expect(parseBigIntCount({})).toBeNull();
    });
  });

  describe('decodeChildStateCounts', () => {
    it('returns null (unknown) when status is missing or unspecified without counts', () => {
      expect(decodeChildStateCounts(undefined)).toBeNull();
      expect(decodeChildStateCounts(null)).toBeNull();
      expect(decodeChildStateCounts({})).toBeNull();
      expect(
        decodeChildStateCounts({
          activeState: 'ACTIVE_STATE_UNSPECIFIED',
          launchState: 'LAUNCH_STATE_UNSPECIFIED',
        }),
      ).toBeNull();
    });

    it('returns 0n buckets when lifecycle is known and childStateCounts is omitted or empty', () => {
      const zero = {
        total: 0n,
        completed: 0n,
        active: 0n,
        failed: 0n,
        stopped: 0n,
        other: 0n,
      };
      expect(decodeChildStateCounts({ activeState: 'ACTIVE' })).toEqual(zero);
      expect(
        decodeChildStateCounts({ activeState: 'ACTIVE', childStateCounts: null as unknown as [] }),
      ).toEqual(zero);
      expect(decodeChildStateCounts({ launchState: 'LAUNCHING' })).toEqual(zero);
      expect(decodeChildStateCounts({ childStateCounts: [] })).toEqual(zero);
    });

    it('sums all 13 WorkUnitState values, unknown future states, and duplicate entries', () => {
      const result = decodeChildStateCounts({
        activeState: 'ACTIVE',
        childStateCounts: [
          { state: 'COMPLETED', count: '2' },
          { state: 'COMPLETED', count: '3' },
          { state: 'FAILED', count: '1' },
          { state: 'STOPPED', count: '4' },
          { state: 'INITIALIZING', count: '1' },
          { state: 'SCHEDULING', count: '1' },
          { state: 'STARTING', count: '1' },
          { state: 'RUNNING', count: '2' },
          { state: 'PARTIALLY_FAILED', count: '1' },
          { state: 'STOPPING', count: '1' },
          { state: 'RESTARTING', count: '1' },
          { state: 'DESCHEDULING', count: '1' },
          { state: 'SCHEDULING_PAUSED', count: '1' },
          { state: 'WORK_UNIT_STATE_UNSPECIFIED', count: '1' },
          { state: 'FUTURE_STATE', count: '2' },
        ],
      });

      expect(result).toEqual({
        total: 23n,
        completed: 5n,
        active: 10n,
        failed: 1n,
        stopped: 4n,
        other: 3n,
      });
    });

    it('preserves >53-bit precision without string concatenation', () => {
      const result = decodeChildStateCounts({
        activeState: 'ACTIVE',
        childStateCounts: [
          { state: 'COMPLETED', count: '9007199254740993' },
          { state: 'RUNNING', count: '7' },
        ],
      });

      expect(result?.total).toBe(9007199254741000n);
      expect(result?.completed).toBe(9007199254740993n);
      expect(result?.active).toBe(7n);
    });

    it('returns null when any entry is malformed or has invalid count', () => {
      expect(
        decodeChildStateCounts({
          activeState: 'ACTIVE',
          childStateCounts: [
            { state: 'COMPLETED', count: '2' },
            { state: 'FAILED', count: '-1' },
          ],
        }),
      ).toBeNull();
      expect(
        decodeChildStateCounts({
          activeState: 'ACTIVE',
          childStateCounts: [null as unknown as Record<string, unknown>],
        }),
      ).toBeNull();
    });
  });

  describe('decodeEffectiveBudget & computeProgressPercent', () => {
    it('extracts positive integer budgets and rejects non-positive or non-integer budgets', () => {
      expect(decodeEffectiveBudget({ studyConfig: { maxTrialBudget: 10 } })).toBe(10n);
      expect(decodeEffectiveBudget({ studyConfig: { maxTrialBudget: 0 } })).toBeNull();
      expect(decodeEffectiveBudget({ studyConfig: { maxTrialBudget: -5 } })).toBeNull();
      expect(decodeEffectiveBudget({ studyConfig: { maxTrialBudget: 2.5 } })).toBeNull();
      expect(decodeEffectiveBudget({})).toBeNull();
    });

    it('computes safe 0..100 percentages including >budget clamping and large bigints', () => {
      expect(computeProgressPercent(null, 10n)).toBeNull();
      expect(computeProgressPercent(5n, null)).toBeNull();
      expect(computeProgressPercent(0n, 10n)).toBe(0);
      expect(computeProgressPercent(3n, 10n)).toBe(30);
      expect(computeProgressPercent(15n, 10n)).toBe(100);
      expect(computeProgressPercent(9007199254740993n, 100n)).toBe(100);
    });
  });

  describe('deriveStudyLifecycle & deriveStudyProgress', () => {
    it('derives all study lifecycle phases without inferring exhaustion', () => {
      expect(deriveStudyLifecycle(undefined, null, null).phase).toBe('unknown');
      expect(
        deriveStudyLifecycle({ launchState: 'FAILED', activeState: 'INACTIVE' }, 0n, 10n).phase,
      ).toBe('failed');
      expect(
        deriveStudyLifecycle({ launchState: 'LAUNCHING', activeState: 'ACTIVE' }, 0n, 10n).phase,
      ).toBe('launching');
      expect(
        deriveStudyLifecycle({ launchState: 'LAUNCHING', activeState: 'ACTIVE' }, 3n, 10n).phase,
      ).toBe('launching');

      const drainingAtBudget = deriveStudyLifecycle(
        { launchState: 'COMPLETED', activeState: 'ACTIVE' },
        10n,
        10n,
      );
      expect(drainingAtBudget.phase).toBe('draining');
      expect(drainingAtBudget.label).toContain('Budget reached');

      const drainingBelowBudget = deriveStudyLifecycle(
        { launchState: 'COMPLETED', activeState: 'ACTIVE' },
        4n,
        10n,
      );
      expect(drainingBelowBudget.phase).toBe('draining');
      expect(drainingBelowBudget.label).not.toContain('exhaust');

      expect(
        deriveStudyLifecycle(
          { launchState: 'COMPLETED', activeState: 'INACTIVE', studyFinalizationPending: true },
          10n,
          10n,
        ).phase,
      ).toBe('finalizing');

      const completedBelowBudget = deriveStudyLifecycle(
        { launchState: 'COMPLETED', activeState: 'INACTIVE', studyFinalizationPending: false },
        4n,
        10n,
      );
      expect(completedBelowBudget.phase).toBe('completed');
      expect(completedBelowBudget.label).toBe('Completed');

      expect(deriveStudyLifecycle({ activeState: 'INACTIVE' }, 0n, 10n).phase).toBe('inactive');
    });

    it('aggregates full progress summary from an Experiment', () => {
      const study: Experiment = {
        experimentType: 'STUDY',
        studyConfig: { maxTrialBudget: 10 },
        status: {
          activeState: 'ACTIVE',
          launchState: 'LAUNCHING',
          childStateCounts: [
            { state: 'COMPLETED', count: '3' },
            { state: 'RUNNING', count: '2' },
            { state: 'STOPPED', count: '1' },
          ],
        },
      };

      const summary = deriveStudyProgress(study);
      expect(summary.budget).toBe(10n);
      expect(summary.progressPercent).toBe(60);
      expect(summary.lifecycle.phase).toBe('launching');
      expect(summary.counts).toEqual({
        total: 6n,
        completed: 3n,
        active: 2n,
        failed: 0n,
        stopped: 1n,
        other: 0n,
      });
    });
  });
});
