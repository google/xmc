// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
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
  ParallelObjective,
  ParallelScaleType,
  RawParallelAxis,
  RawParallelCoordinatesData,
  RawParallelObjective,
  RawRunTrajectory,
  RunTrajectory,
  TrajectoryWorkUnitState,
} from './dashboard_models';

const SCALE_TYPES: readonly ParallelScaleType[] = [
  'SCALE_TYPE_UNSPECIFIED',
  'LINEAR',
  'LOG',
  'REVERSE_LOG',
];
const GOAL_TYPES: readonly ObjectiveGoalType[] = ['GOAL_TYPE_UNSPECIFIED', 'MAXIMIZE', 'MINIMIZE'];
const WU_STATES: readonly TrajectoryWorkUnitState[] = [
  'WORK_UNIT_STATE_UNSPECIFIED',
  'INITIALIZING',
  'SCHEDULING',
  'STARTING',
  'RUNNING',
  'PARTIALLY_FAILED',
  'STOPPING',
  'RESTARTING',
  'STOPPED',
  'DESCHEDULING',
  'COMPLETED',
  'FAILED',
  'SCHEDULING_PAUSED',
];

export function buildStudyChartName(xid: string): string {
  return `experiments/${xid}/charts/study-${xid}-parallel-coordinates`;
}

export function normalizeParallelCoordinatesData(
  raw?: RawParallelCoordinatesData,
): ParallelCoordinatesData | undefined {
  if (!raw) return undefined;
  return {
    axes: (raw.axes ?? []).map(normalizeAxis),
    objective: normalizeObjective(raw.objective),
    trajectories: (raw.trajectories ?? []).map(normalizeTrajectory),
  };
}

function normalizeAxis(raw: RawParallelAxis): ParallelAxis {
  const axis: ParallelAxis = {
    parameterId: String(pick(raw, 'parameterId', 'parameter_id') ?? ''),
    scaleType: toEnum(pick(raw, 'scaleType', 'scale_type'), SCALE_TYPES, 'SCALE_TYPE_UNSPECIFIED'),
  };
  const dbl = pick<Record<string, number>>(raw, 'doubleRange', 'double_range');
  if (dbl)
    axis.doubleRange = {
      minValue: pick(dbl, 'minValue', 'min_value') ?? 0,
      maxValue: pick(dbl, 'maxValue', 'max_value') ?? 0,
    };
  const intR = pick<Record<string, number | string>>(raw, 'integerRange', 'integer_range');
  if (intR)
    axis.integerRange = {
      minValue: toInt64(pick(intR, 'minValue', 'min_value')),
      maxValue: toInt64(pick(intR, 'maxValue', 'max_value')),
    };
  const cat = pick<{ values?: string[] }>(raw, 'categoricalValues', 'categorical_values');
  if (cat) axis.categoricalValues = [...(cat.values ?? [])];
  const disc = pick<{ values?: number[] }>(raw, 'discreteValues', 'discrete_values');
  if (disc) axis.discreteValues = [...(disc.values ?? [])];
  return axis;
}

function normalizeObjective(raw?: RawParallelObjective): ParallelObjective | undefined {
  if (!raw) return undefined;
  return {
    metricId: String(pick(raw, 'metricId', 'metric_id') ?? ''),
    goal: toEnum(raw.goal, GOAL_TYPES, 'GOAL_TYPE_UNSPECIFIED'),
    minValue: pick<number>(raw, 'minValue', 'min_value') ?? 0,
    maxValue: pick<number>(raw, 'maxValue', 'max_value') ?? 0,
  };
}

function normalizeTrajectory(raw: RawRunTrajectory): RunTrajectory {
  const trialId = normalizeTrialId(pick<unknown>(raw, 'trialId', 'trial_id'));
  const createTime = pick<string>(raw, 'createTime', 'create_time');
  const completeTime = pick<string>(raw, 'completeTime', 'complete_time');
  const objVal = pick<number | null>(raw, 'objectiveValue', 'objective_value');
  return {
    wid: toInt64(raw.wid),
    ...(trialId !== undefined ? { trialId } : {}),
    state: toEnum(raw.state, WU_STATES, 'WORK_UNIT_STATE_UNSPECIFIED'),
    ...(createTime ? { createTime } : {}),
    ...(completeTime ? { completeTime } : {}),
    numericValues: {
      ...(pick<Record<string, number>>(raw, 'numericValues', 'numeric_values') ?? {}),
    },
    categoricalValues: {
      ...(pick<Record<string, string>>(raw, 'categoricalValues', 'categorical_values') ?? {}),
    },
    ...(objVal !== undefined && objVal !== null ? { objectiveValue: objVal } : {}),
  };
}

function normalizeTrialId(raw: unknown): string | undefined {
  return typeof raw === 'string' && raw.length > 0 ? raw : undefined;
}

function pick<T>(obj: Record<string, unknown>, camel: string, snake: string): T | undefined {
  return (obj[camel] ?? obj[snake]) as T | undefined;
}

function toInt64(value?: number | string | null): string {
  return value === undefined || value === null || value === '' ? '0' : String(value);
}

function toEnum<T extends string>(raw: unknown, byTag: readonly T[], fallback: T): T {
  if (typeof raw === 'number') {
    return byTag[raw] ?? fallback;
  }
  if (typeof raw === 'string') {
    return byTag.includes(raw as T) ? (raw as T) : fallback;
  }
  return fallback;
}
