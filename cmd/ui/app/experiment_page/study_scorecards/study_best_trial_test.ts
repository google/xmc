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
import { cleanState } from 'app/testing/test';

import {
  BestObservedTrial,
  compareWorkUnitIdsAsc,
  selectBestObservedTrial,
} from './study_best_trial';

const numAxis = (parameterId: string, scaleType: ParallelAxis['scaleType'] = 'LINEAR') => ({
  parameterId,
  scaleType,
  doubleRange: { minValue: 0, maxValue: 1 },
});
const catAxis = (parameterId: string, categoricalValues: string[]): ParallelAxis => ({
  parameterId,
  scaleType: 'SCALE_TYPE_UNSPECIFIED',
  categoricalValues,
});
const DEFAULT_AXES: ParallelAxis[] = [
  numAxis('lr', 'LOG'),
  catAxis('optimizer', ['', 'adam', 'sgd']),
  numAxis('dropout'),
];
const traj = (
  wid: string,
  objectiveValue?: number,
  extra: Partial<RunTrajectory> = {},
): RunTrajectory => ({
  wid,
  state: 'COMPLETED',
  numericValues: {},
  categoricalValues: {},
  ...(objectiveValue !== undefined ? { objectiveValue } : {}),
  ...extra,
});
const makeData = (overrides: Partial<ParallelCoordinatesData> = {}): ParallelCoordinatesData => ({
  axes: DEFAULT_AXES.map((a) => ({ ...a })),
  objective: { metricId: 'val_loss', goal: 'MINIMIZE', minValue: 0, maxValue: 1 },
  trajectories: [],
  ...overrides,
});
const expectOk = (data: ParallelCoordinatesData): BestObservedTrial => {
  const result = selectBestObservedTrial(data);
  expect(result.status).toBe('ok');
  if (result.status !== 'ok') throw new Error(`Expected ok, got ${result.status}`);
  return result.trial;
};

describe('study_best_trial', () => {
  const state: { baselineData: ParallelCoordinatesData } = cleanState(
    () => ({
      baselineData: makeData({
        trajectories: [
          traj('10', 0.42, {
            trialId: 'trial-10',
            numericValues: { lr: 0.01, dropout: 0.2 },
            categoricalValues: { optimizer: 'sgd' },
          }),
          traj('2', 0.15, {
            trialId: 'trial-2',
            numericValues: { lr: 0.001, dropout: 0.1 },
            categoricalValues: { optimizer: 'adam' },
          }),
          traj('3', 0.85, {
            numericValues: { lr: 0.05, dropout: 0.4 },
            categoricalValues: { optimizer: 'sgd' },
          }),
        ],
      }),
    }),
    beforeEach,
  );

  it('compares unsigned decimal wids via BigInt (>53-bit & leading zeros) with lexicographical fallback', () => {
    const cases: Array<[string, string, number]> = [
      ['2', '10', -1],
      ['10', '2', 1],
      ['42', '42', 0],
      ['9007199254740992', '9007199254740993', -1],
      ['9007199254740993', '9007199254740992', 1],
      ['18446744073709551615', '18446744073709551616', -1],
      ['01', '1', -1],
      ['1', '01', 1],
      ['trial-a', 'trial-b', -1],
      ['trial-b', 'trial-a', 1],
      ['-1', '2', -1],
      ['10', 'abc', -1],
      ['abc', '10', 1],
      [' 2', '10', -1],
    ];
    for (const [a, b, expected] of cases) expect(compareWorkUnitIdsAsc(a, b)).toBe(expected);
  });

  it('returns unsupported-goal for missing/unspecified/unknown goal and no-measurements for unmeasured data', () => {
    const sample = [traj('1', 0.5)];
    expect(
      selectBestObservedTrial(makeData({ objective: undefined, trajectories: sample })),
    ).toEqual({ status: 'unsupported-goal', goal: undefined });
    const badGoals: ObjectiveGoalType[] = [
      'GOAL_TYPE_UNSPECIFIED',
      'TARGET' as unknown as ObjectiveGoalType,
    ];
    for (const goal of badGoals) {
      expect(
        selectBestObservedTrial(
          makeData({
            objective: { metricId: 'loss', goal, minValue: 0, maxValue: 1 },
            trajectories: sample,
          }),
        ),
      ).toEqual({ status: 'unsupported-goal', goal });
    }
    expect(selectBestObservedTrial(makeData({ trajectories: [] }))).toEqual({
      status: 'no-measurements',
    });
    expect(
      selectBestObservedTrial(
        makeData({
          trajectories: [
            traj('1'),
            traj('2', Number.NaN),
            traj('3', Number.POSITIVE_INFINITY),
            traj('4', Number.NEGATIVE_INFINITY),
            traj('5', null as unknown as number),
          ],
        }),
      ),
    ).toEqual({ status: 'no-measurements' });
  });

  it('selects MINIMIZE and MAXIMIZE extrema without mutating input and omits absent trialId', () => {
    const originalOrder = state.baselineData.trajectories.map((t) => t.wid);
    expect(selectBestObservedTrial(state.baselineData)).toEqual({
      status: 'ok',
      trial: {
        wid: '2',
        trialId: 'trial-2',
        objectiveValue: 0.15,
        metricId: 'val_loss',
        goal: 'MINIMIZE',
        tiedCount: 1,
        state: 'COMPLETED',
        isNonCompleted: false,
        parameters: [
          { name: 'lr', value: 0.001 },
          { name: 'optimizer', value: 'adam' },
          { name: 'dropout', value: 0.1 },
        ],
      },
    });
    expect(state.baselineData.trajectories.map((t) => t.wid)).toEqual(originalOrder);

    const maxTrial = expectOk(
      makeData({
        objective: { metricId: 'accuracy', goal: 'MAXIMIZE', minValue: 0, maxValue: 1 },
        trajectories: state.baselineData.trajectories,
      }),
    );
    expect([
      maxTrial.wid,
      maxTrial.objectiveValue,
      maxTrial.metricId,
      maxTrial.goal,
      maxTrial.tiedCount,
    ]).toEqual(['3', 0.85, 'accuracy', 'MAXIMIZE', 1]);
    expect('trialId' in maxTrial).toBe(false);
  });

  it('preserves genuine 0 and negative objectives while ignoring undefined and non-finite values', () => {
    const maxObj = { metricId: 'reward', goal: 'MAXIMIZE' as const, minValue: -10, maxValue: 2 };
    const minZero = expectOk(
      makeData({
        trajectories: [
          traj('1'),
          traj('2', Number.NaN),
          traj('3', Number.NEGATIVE_INFINITY),
          traj('4', 0.25),
          traj('5', 0),
        ],
      }),
    );
    expect([minZero.wid, minZero.objectiveValue]).toEqual(['5', 0]);
    const maxZero = expectOk(
      makeData({
        objective: maxObj,
        trajectories: [
          traj('1', Number.POSITIVE_INFINITY),
          traj('2', -5.5),
          traj('3', 0),
          traj('4', -0.01),
        ],
      }),
    );
    expect([maxZero.wid, maxZero.objectiveValue]).toEqual(['3', 0]);
    const maxPos = expectOk(
      makeData({ objective: maxObj, trajectories: [traj('1', 0), traj('2', 1.25)] }),
    );
    expect([maxPos.wid, maxPos.objectiveValue]).toEqual(['2', 1.25]);
    const minNeg = expectOk(
      makeData({ trajectories: [traj('1', 0), traj('2', -3.5), traj('3', -1.2)] }),
    );
    expect([minNeg.wid, minNeg.objectiveValue]).toEqual(['2', -3.5]);
  });

  it('breaks ties via >53-bit BigInt wid or lexicographical fallback and keys strictly by raw wid', () => {
    const tied = expectOk(
      makeData({
        trajectories: [
          traj('9007199254740999', 0.5),
          traj('9007199254740998', 0.5),
          traj('9007199254740993', 0.1, { trialId: 't-high' }),
          traj('9007199254740995', 0.1),
          traj('9007199254740992', 0.1, { trialId: 't-low' }),
        ],
      }),
    );
    expect([tied.wid, tied.trialId, tied.objectiveValue, tied.tiedCount]).toEqual([
      '9007199254740992',
      't-low',
      0.1,
      3,
    ]);
    const nonDecimal = expectOk(
      makeData({
        objective: { metricId: 'score', goal: 'MAXIMIZE', minValue: 0, maxValue: 1 },
        trajectories: [traj('run-b', 0.9), traj('run-a', 0.9)],
      }),
    );
    expect([nonDecimal.wid, nonDecimal.tiedCount]).toEqual(['run-a', 2]);
    const shared = {
      numericValues: { lr: 0.001, dropout: 0 },
      categoricalValues: { optimizer: '' },
    };
    const near = expectOk(
      makeData({
        trajectories: [traj('100', 0.10000002, shared), traj('200', 0.10000001, shared)],
      }),
    );
    expect([near.wid, near.tiedCount]).toEqual(['200', 1]);
    expect(near.parameters).toEqual([
      { name: 'lr', value: 0.001 },
      { name: 'optimizer', value: '' },
      { name: 'dropout', value: 0 },
    ]);
  });

  it.each<TrajectoryWorkUnitState>(['RUNNING', 'STOPPED', 'FAILED', 'INITIALIZING'])(
    'flags isNonCompleted=true and preserves state when winner is %s',
    (winnerState) => {
      const trial = expectOk(
        makeData({ trajectories: [traj('1', 0.5), traj('2', 0.1, { state: winnerState })] }),
      );
      expect([trial.wid, trial.state, trial.isNonCompleted]).toEqual(['2', winnerState, true]);
    },
  );

  it('orders parameters by data.axes preserving 0 and "" while omitting absent/non-finite/prototype keys', () => {
    const trial = expectOk(
      makeData({
        axes: [
          catAxis('optimizer', ['', 'adam']),
          numAxis('absent_num'),
          numAxis('dropout'),
          catAxis('absent_cat', ['a']),
          numAxis('nan_num'),
          numAxis('toString'),
        ],
        trajectories: [
          traj('7', 0.2, {
            trialId: '',
            numericValues: { dropout: 0, nan_num: Number.NaN, extra_unlisted: 99 },
            categoricalValues: { optimizer: '' },
          }),
        ],
      }),
    );
    expect('trialId' in trial).toBe(false);
    expect(trial.parameters).toEqual([
      { name: 'optimizer', value: '' },
      { name: 'dropout', value: 0 },
    ]);
  });
});
