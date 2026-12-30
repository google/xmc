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

import {
  ObjectiveGoalType,
  ParallelAxis,
  ParallelCoordinatesData,
  RunTrajectory,
  TrajectoryWorkUnitState,
} from 'app/service/dashboard_models';

const UNSIGNED_DECIMAL_PATTERN = /^\d+$/;

export type SupportedObjectiveGoal = 'MINIMIZE' | 'MAXIMIZE';

export interface BestObservedParameter {
  readonly name: string;
  readonly value: number | string;
}

export interface BestObservedTrial {
  readonly wid: string;
  readonly trialId?: string;
  readonly objectiveValue: number;
  readonly metricId: string;
  readonly goal: SupportedObjectiveGoal;
  readonly tiedCount: number;
  readonly state: TrajectoryWorkUnitState;
  readonly isNonCompleted: boolean;
  readonly parameters: readonly BestObservedParameter[];
}

export type BestObservedTrialResult =
  | { readonly status: 'ok'; readonly trial: BestObservedTrial }
  | { readonly status: 'no-measurements' }
  | { readonly status: 'unsupported-goal'; readonly goal: ObjectiveGoalType | undefined };

type MeasuredTrajectory = RunTrajectory & { readonly objectiveValue: number };

/** Compares raw string work-unit IDs numerically via BigInt, falling back to UTF-16 order. */
export function compareWorkUnitIdsAsc(a: string, b: string): number {
  if (a === b) return 0;
  if (UNSIGNED_DECIMAL_PATTERN.test(a) && UNSIGNED_DECIMAL_PATTERN.test(b)) {
    const [left, right] = [BigInt(a), BigInt(b)];
    if (left !== right) return left < right ? -1 : 1;
  }
  return a < b ? -1 : 1;
}

const isSupportedGoal = (goal: ObjectiveGoalType | undefined): goal is SupportedObjectiveGoal =>
  goal === 'MINIMIZE' || goal === 'MAXIMIZE';

const hasFiniteObjective = (trajectory: RunTrajectory): trajectory is MeasuredTrajectory =>
  typeof trajectory.objectiveValue === 'number' && Number.isFinite(trajectory.objectiveValue);

const isBetterObjective = (
  candidate: number,
  current: number,
  goal: SupportedObjectiveGoal,
): boolean => (goal === 'MINIMIZE' ? candidate < current : candidate > current);

function findBestTrajectory(
  measured: readonly MeasuredTrajectory[],
  goal: SupportedObjectiveGoal,
): { readonly winner: MeasuredTrajectory; readonly tiedCount: number } {
  let winner = measured[0];
  let tiedCount = 0;
  for (const candidate of measured) {
    if (isBetterObjective(candidate.objectiveValue, winner.objectiveValue, goal)) {
      winner = candidate;
      tiedCount = 1;
      continue;
    }
    if (candidate.objectiveValue !== winner.objectiveValue) continue;
    tiedCount += 1;
    if (compareWorkUnitIdsAsc(candidate.wid, winner.wid) < 0) winner = candidate;
  }
  return { winner, tiedCount };
}

function readAxisValue(t: RunTrajectory, axis: ParallelAxis): number | string | undefined {
  if (axis.categoricalValues != null) {
    const map = t.categoricalValues;
    if (!map || !Object.hasOwn(map, axis.parameterId)) return undefined;
    return typeof map[axis.parameterId] === 'string' ? map[axis.parameterId] : undefined;
  }
  const map = t.numericValues;
  if (!map || !Object.hasOwn(map, axis.parameterId)) return undefined;
  const val = map[axis.parameterId];
  return typeof val === 'number' && Number.isFinite(val) ? val : undefined;
}

function buildOrderedParameters(
  trajectory: RunTrajectory,
  axes: readonly ParallelAxis[],
): readonly BestObservedParameter[] {
  const parameters: BestObservedParameter[] = [];
  for (const axis of axes) {
    const value = readAxisValue(trajectory, axis);
    if (value !== undefined) parameters.push({ name: axis.parameterId, value });
  }
  return parameters;
}

/** Selects the best observed trial across full, unfiltered parallel-coordinates data. */
export function selectBestObservedTrial(data: ParallelCoordinatesData): BestObservedTrialResult {
  const goal = data.objective?.goal;
  if (!isSupportedGoal(goal)) return { status: 'unsupported-goal', goal };
  const measured = (data.trajectories ?? []).filter(hasFiniteObjective);
  if (measured.length === 0) return { status: 'no-measurements' };
  const { winner, tiedCount } = findBestTrajectory(measured, goal);
  return {
    status: 'ok',
    trial: {
      wid: winner.wid,
      ...(winner.trialId ? { trialId: winner.trialId } : {}),
      objectiveValue: winner.objectiveValue,
      metricId: data.objective!.metricId,
      goal,
      tiedCount,
      state: winner.state,
      isNonCompleted: winner.state !== 'COMPLETED',
      parameters: buildOrderedParameters(winner, data.axes ?? []),
    },
  };
}
