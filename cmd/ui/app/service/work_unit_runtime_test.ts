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

import { WorkUnit } from 'app/protos/experiment_state_server';
import { cleanState } from 'app/testing/test';

import {
  computeWorkUnitRuntimeMs,
  extractWorkUnitRuntimeInput,
  formatRuntimeDuration,
  formatWorkUnitRuntime,
  isNonTerminalWorkUnitState,
  isTerminalWorkUnitState,
  NON_TERMINAL_WORK_UNIT_STATES,
  parsePositiveTimestampMs,
  RUNTIME_UNAVAILABLE_DISPLAY,
  TERMINAL_WORK_UNIT_STATES,
  WorkUnitTimestamp,
} from './work_unit_runtime';

const BASE_CREATE_TIME = '2026-06-01T10:00:00Z';
const BASE_CREATE_MS = Date.parse(BASE_CREATE_TIME);
const BASE_NOW_MS = Date.parse('2026-06-01T12:05:30Z'); // 2h 5m 30s after createTime

const EXPECTED_TERMINAL_STATES = ['COMPLETED', 'FAILED', 'STOPPED'] as const;
const EXPECTED_NON_TERMINAL_STATES = [
  'INITIALIZING',
  'SCHEDULING',
  'STARTING',
  'RUNNING',
  'PARTIALLY_FAILED',
  'STOPPING',
  'RESTARTING',
  'DESCHEDULING',
  'SCHEDULING_PAUSED',
] as const;

interface RuntimeTestState {
  readonly createTime: string;
  readonly createMs: number;
  readonly nowMs: number;
}

describe('work_unit_runtime', () => {
  const state: RuntimeTestState = cleanState(
    () => ({
      createTime: BASE_CREATE_TIME,
      createMs: BASE_CREATE_MS,
      nowMs: BASE_NOW_MS,
    }),
    beforeEach,
  );

  describe('state classification', () => {
    it('classifies all terminal states accurately and disjointly', () => {
      expect(TERMINAL_WORK_UNIT_STATES.size).toBe(EXPECTED_TERMINAL_STATES.length);
      for (const s of EXPECTED_TERMINAL_STATES) {
        expect(isTerminalWorkUnitState(s)).toBe(true);
        expect(isNonTerminalWorkUnitState(s)).toBe(false);
      }
    });

    it('classifies all non-terminal states accurately and disjointly', () => {
      expect(NON_TERMINAL_WORK_UNIT_STATES.size).toBe(EXPECTED_NON_TERMINAL_STATES.length);
      for (const s of EXPECTED_NON_TERMINAL_STATES) {
        expect(isNonTerminalWorkUnitState(s)).toBe(true);
        expect(isTerminalWorkUnitState(s)).toBe(false);
      }
    });

    it('returns false for unspecified, missing, lowercase, or unrecognized states', () => {
      const unknownStates = [
        'WORK_UNIT_STATE_UNSPECIFIED',
        '',
        'UNKNOWN_FUTURE_STATE',
        'running',
        'completed',
        null,
        undefined,
      ];
      for (const s of unknownStates) {
        expect(isTerminalWorkUnitState(s)).toBe(false);
        expect(isNonTerminalWorkUnitState(s)).toBe(false);
      }
    });
  });

  describe('parsePositiveTimestampMs', () => {
    it('parses RFC 3339 strings, Date instances, and positive epoch-ms numbers', () => {
      expect(parsePositiveTimestampMs(state.createTime)).toBe(state.createMs);
      expect(parsePositiveTimestampMs(`  ${state.createTime}  `)).toBe(state.createMs);
      expect(parsePositiveTimestampMs('2026-06-01T10:00:00.123456789Z')).toBe(state.createMs + 123);
      expect(parsePositiveTimestampMs(new Date(state.createMs))).toBe(state.createMs);
      expect(parsePositiveTimestampMs(state.createMs)).toBe(state.createMs);
      expect(parsePositiveTimestampMs(1)).toBe(1);
    });

    it('returns null for missing, invalid, non-finite, or non-positive timestamps', () => {
      const invalidTimestamps: ReadonlyArray<WorkUnitTimestamp> = [
        undefined,
        null,
        '',
        '   ',
        'not-a-timestamp',
        '1970-01-01T00:00:00Z',
        '0001-01-01T00:00:00Z',
        '1969-12-31T23:59:59Z',
        0,
        -0,
        -1000,
        Number.NaN,
        Number.POSITIVE_INFINITY,
        Number.NEGATIVE_INFINITY,
        new Date(0),
        new Date(-1000),
        new Date('invalid'),
        {} as unknown as WorkUnitTimestamp,
      ];
      for (const ts of invalidTimestamps) {
        expect(parsePositiveTimestampMs(ts)).toBeNull();
      }
    });
  });

  describe('extractWorkUnitRuntimeInput', () => {
    it('extracts state, createTime, and completeTime from a WorkUnit proto', () => {
      const workUnit: WorkUnit = {
        name: 'experiments/1/workUnits/7',
        createTime: state.createTime,
        currentWorkUnitExecution: {
          status: { state: 'COMPLETED' },
          completeTime: '2026-06-01T10:45:00Z',
        },
      };
      expect(extractWorkUnitRuntimeInput(workUnit)).toEqual({
        state: 'COMPLETED',
        createTime: state.createTime,
        completeTime: '2026-06-01T10:45:00Z',
      });
    });

    it('handles null, undefined, and partial WorkUnit structures safely', () => {
      expect(extractWorkUnitRuntimeInput(null)).toEqual({
        state: undefined,
        createTime: undefined,
        completeTime: undefined,
      });
      expect(extractWorkUnitRuntimeInput(undefined)).toEqual({
        state: undefined,
        createTime: undefined,
        completeTime: undefined,
      });
      expect(extractWorkUnitRuntimeInput({ createTime: state.createTime })).toEqual({
        state: undefined,
        createTime: state.createTime,
        completeTime: undefined,
      });
    });
  });

  describe('formatRuntimeDuration', () => {
    const validCases: ReadonlyArray<{ readonly ms: number; readonly expected: string }> = [
      { ms: 0, expected: '0s' },
      { ms: -0, expected: '0s' },
      { ms: 500, expected: '0s' },
      { ms: 999, expected: '0s' },
      { ms: 1_000, expected: '1s' },
      { ms: 45_000, expected: '45s' },
      { ms: 59_999, expected: '59s' },
      { ms: 60_000, expected: '1m' },
      { ms: 90_000, expected: '1m 30s' },
      { ms: 300_000, expected: '5m' },
      { ms: 3_599_000, expected: '59m 59s' },
      { ms: 3_600_000, expected: '1h' },
      { ms: 7_200_000, expected: '2h' },
      { ms: 7_500_000, expected: '2h 5m' },
      { ms: 7_559_999, expected: '2h 5m' },
      { ms: 86_399_000, expected: '23h 59m' },
      { ms: 86_400_000, expected: '1d' },
      { ms: 259_200_000, expected: '3d' },
      { ms: 414_000_000, expected: '4d 19h' },
      { ms: 417_599_000, expected: '4d 19h' },
      { ms: 2_635_200_000, expected: '30d 12h' },
    ];

    for (const tc of validCases) {
      it(`formats ${tc.ms}ms as "${tc.expected}"`, () => {
        expect(formatRuntimeDuration(tc.ms)).toBe(tc.expected);
      });
    }

    it('returns em-dash for NaN, Infinity, -Infinity, and negative durations', () => {
      const invalidDurations = [
        -1,
        -0.001,
        -60_000,
        Number.NaN,
        Number.POSITIVE_INFINITY,
        Number.NEGATIVE_INFINITY,
      ];
      for (const durationMs of invalidDurations) {
        expect(formatRuntimeDuration(durationMs)).toBe(RUNTIME_UNAVAILABLE_DISPLAY);
      }
    });
  });

  describe('terminal states (COMPLETED, FAILED, STOPPED)', () => {
    for (const terminalState of EXPECTED_TERMINAL_STATES) {
      it(`computes and formats completeTime - createTime for ${terminalState}`, () => {
        const input = {
          state: terminalState,
          createTime: state.createTime,
          completeTime: '2026-06-01T10:01:30Z',
        };
        expect(computeWorkUnitRuntimeMs(input, state.nowMs)).toBe(90_000);
        expect(formatWorkUnitRuntime(input, state.nowMs)).toBe('1m 30s');
      });

      it(`returns 0s when createTime equals completeTime for ${terminalState}`, () => {
        const input = {
          state: terminalState,
          createTime: state.createTime,
          completeTime: state.createTime,
        };
        expect(computeWorkUnitRuntimeMs(input, state.nowMs)).toBe(0);
        expect(formatWorkUnitRuntime(input, state.nowMs)).toBe('0s');
      });

      it(`returns em-dash when completeTime is missing, invalid, non-positive, or earlier than createTime for ${terminalState}`, () => {
        const invalidCompleteTimes: ReadonlyArray<WorkUnitTimestamp> = [
          undefined,
          null,
          '',
          'invalid-date',
          '1970-01-01T00:00:00Z',
          '0001-01-01T00:00:00Z',
          0,
          -5000,
          '2026-06-01T09:59:59Z',
        ];
        for (const completeTime of invalidCompleteTimes) {
          const input = { state: terminalState, createTime: state.createTime, completeTime };
          expect(computeWorkUnitRuntimeMs(input, state.nowMs)).toBeNull();
          expect(formatWorkUnitRuntime(input, state.nowMs)).toBe(RUNTIME_UNAVAILABLE_DISPLAY);
        }
      });

      it(`returns em-dash when createTime is missing, invalid, or non-positive for ${terminalState}`, () => {
        const invalidCreateTimes: ReadonlyArray<WorkUnitTimestamp> = [
          undefined,
          null,
          '',
          'invalid-date',
          '1970-01-01T00:00:00Z',
          '0001-01-01T00:00:00Z',
          0,
          -5000,
        ];
        for (const createTime of invalidCreateTimes) {
          const input = {
            state: terminalState,
            createTime,
            completeTime: '2026-06-01T11:00:00Z',
          };
          expect(computeWorkUnitRuntimeMs(input, state.nowMs)).toBeNull();
          expect(formatWorkUnitRuntime(input, state.nowMs)).toBe(RUNTIME_UNAVAILABLE_DISPLAY);
        }
      });
    }

    it('ignores nowMs for terminal states even when nowMs is earlier or NaN', () => {
      const input = {
        state: 'COMPLETED',
        createTime: state.createTime,
        completeTime: '2026-06-06T05:00:00Z', // 4d 19h
      };
      expect(formatWorkUnitRuntime(input, state.createMs - 60_000)).toBe('4d 19h');
      expect(formatWorkUnitRuntime(input, Number.NaN)).toBe('4d 19h');
    });
  });

  describe('non-terminal states', () => {
    for (const activeState of EXPECTED_NON_TERMINAL_STATES) {
      it(`computes and formats nowMs - createTime for ${activeState}`, () => {
        const input = { state: activeState, createTime: state.createTime };
        expect(computeWorkUnitRuntimeMs(input, state.nowMs)).toBe(7_530_000);
        expect(formatWorkUnitRuntime(input, state.nowMs)).toBe('2h 5m');
      });

      it(`returns 0s when nowMs equals createTime for ${activeState}`, () => {
        const input = { state: activeState, createTime: state.createTime };
        expect(computeWorkUnitRuntimeMs(input, state.createMs)).toBe(0);
        expect(formatWorkUnitRuntime(input, state.createMs)).toBe('0s');
      });

      it(`returns em-dash on clock skew (nowMs < createTime) for ${activeState}`, () => {
        const input = { state: activeState, createTime: state.createTime };
        expect(computeWorkUnitRuntimeMs(input, state.createMs - 1)).toBeNull();
        expect(formatWorkUnitRuntime(input, state.createMs - 1)).toBe(RUNTIME_UNAVAILABLE_DISPLAY);
      });
    }

    it('returns em-dash when createTime is missing, invalid, or non-positive', () => {
      const invalidCreateTimes: ReadonlyArray<WorkUnitTimestamp> = [
        undefined,
        null,
        '',
        'bad-date',
        '1970-01-01T00:00:00Z',
        '0001-01-01T00:00:00Z',
        0,
        -1000,
      ];
      for (const createTime of invalidCreateTimes) {
        const input = { state: 'RUNNING', createTime };
        expect(computeWorkUnitRuntimeMs(input, state.nowMs)).toBeNull();
        expect(formatWorkUnitRuntime(input, state.nowMs)).toBe(RUNTIME_UNAVAILABLE_DISPLAY);
      }
    });

    it('returns em-dash when nowMs is NaN, Infinity, -Infinity, or non-positive', () => {
      const invalidNowValues = [
        Number.NaN,
        Number.POSITIVE_INFINITY,
        Number.NEGATIVE_INFINITY,
        0,
        -1000,
      ];
      for (const invalidNow of invalidNowValues) {
        const input = { state: 'RUNNING', createTime: state.createTime };
        expect(computeWorkUnitRuntimeMs(input, invalidNow)).toBeNull();
        expect(formatWorkUnitRuntime(input, invalidNow)).toBe(RUNTIME_UNAVAILABLE_DISPLAY);
      }
    });

    it('ignores stale completeTime on non-terminal states and uses nowMs', () => {
      const input = {
        state: 'RESTARTING',
        createTime: state.createTime,
        completeTime: '2026-06-01T10:00:45Z',
      };
      expect(formatWorkUnitRuntime(input, state.createMs + 45_000)).toBe('45s');
      expect(formatWorkUnitRuntime(input, state.nowMs)).toBe('2h 5m');
    });
  });

  describe('unspecified, missing, and unknown states', () => {
    it('returns em-dash for WORK_UNIT_STATE_UNSPECIFIED, unknown strings, and nullish inputs', () => {
      const invalidInputs = [
        null,
        undefined,
        {},
        {
          state: 'WORK_UNIT_STATE_UNSPECIFIED',
          createTime: state.createTime,
          completeTime: '2026-06-01T11:00:00Z',
        },
        {
          state: 'UNRECOGNIZED_STATE',
          createTime: state.createTime,
          completeTime: '2026-06-01T11:00:00Z',
        },
        {
          state: 'running',
          createTime: state.createTime,
        },
        {
          state: '',
          createTime: state.createTime,
        },
      ];
      for (const input of invalidInputs) {
        expect(computeWorkUnitRuntimeMs(input, state.nowMs)).toBeNull();
        expect(formatWorkUnitRuntime(input, state.nowMs)).toBe(RUNTIME_UNAVAILABLE_DISPLAY);
      }
    });
  });

  describe('Date.now isolation', () => {
    it('does not invoke Date.now when computing or formatting runtimes', () => {
      const dateNowSpy = vi.spyOn(Date, 'now');
      try {
        expect(
          formatWorkUnitRuntime({ state: 'RUNNING', createTime: state.createTime }, state.nowMs),
        ).toBe('2h 5m');
        expect(
          formatWorkUnitRuntime(
            {
              state: 'COMPLETED',
              createTime: state.createTime,
              completeTime: '2026-06-01T10:00:45Z',
            },
            state.nowMs,
          ),
        ).toBe('45s');
        expect(dateNowSpy).not.toHaveBeenCalled();
      } finally {
        dateNowSpy.mockRestore();
      }
    });
  });
});
