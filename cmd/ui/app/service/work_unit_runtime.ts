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

import { WorkUnit, WorkUnitStatus } from 'app/protos/experiment_state_server';

/** Placeholder displayed when a WorkUnit runtime cannot be determined. */
export const RUNTIME_UNAVAILABLE_DISPLAY = '—';

const MS_PER_SECOND = 1000;
const SECONDS_PER_MINUTE = 60;
const SECONDS_PER_HOUR = 3600;
const SECONDS_PER_DAY = 86400;

/** Terminal WorkUnit states whose elapsed wall-time is bounded by `completeTime - createTime`. */
export const TERMINAL_WORK_UNIT_STATES: ReadonlySet<string> = new Set([
  'COMPLETED',
  'FAILED',
  'STOPPED',
]);

/** Non-terminal WorkUnit states whose elapsed wall-time is bounded by `nowMs - createTime`. */
export const NON_TERMINAL_WORK_UNIT_STATES: ReadonlySet<string> = new Set([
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

/** Accepted timestamp representations for WorkUnit create and complete times. */
export type WorkUnitTimestamp = string | number | Date | null | undefined;

/** Minimal fields needed to compute a Stage 2 WorkUnit elapsed wall-time runtime. */
export interface WorkUnitRuntimeInput {
  readonly state?: WorkUnitStatus.WorkUnitState | null;
  readonly createTime?: WorkUnitTimestamp;
  readonly completeTime?: WorkUnitTimestamp;
}

/** Returns whether `state` is a known terminal WorkUnit state (`COMPLETED`, `FAILED`, `STOPPED`). */
export function isTerminalWorkUnitState(
  state: WorkUnitStatus.WorkUnitState | null | undefined,
): boolean {
  return typeof state === 'string' && TERMINAL_WORK_UNIT_STATES.has(state);
}

/** Returns whether `state` is a known non-terminal WorkUnit state. */
export function isNonTerminalWorkUnitState(
  state: WorkUnitStatus.WorkUnitState | null | undefined,
): boolean {
  return typeof state === 'string' && NON_TERMINAL_WORK_UNIT_STATES.has(state);
}

/**
 * Extracts runtime calculation fields from a `WorkUnit` proto message.
 * Uses `workUnit.createTime` alongside the current execution's state and `completeTime`.
 */
export function extractWorkUnitRuntimeInput(
  workUnit: WorkUnit | null | undefined,
): WorkUnitRuntimeInput {
  return {
    state: workUnit?.currentWorkUnitExecution?.status?.state,
    createTime: workUnit?.createTime,
    completeTime: workUnit?.currentWorkUnitExecution?.completeTime,
  };
}

function toPositiveFiniteMs(ms: number): number | null {
  return Number.isFinite(ms) && ms > 0 ? ms : null;
}

/**
 * Parses a WorkUnit timestamp into positive epoch milliseconds (`> 0`), or `null` when
 * missing, unparseable, non-finite, or non-positive (such as Unix epoch or Go zero time).
 */
export function parsePositiveTimestampMs(value: WorkUnitTimestamp): number | null {
  if (value == null) return null;
  if (typeof value === 'number') return toPositiveFiniteMs(value);
  if (value instanceof Date) return toPositiveFiniteMs(value.getTime());
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  if (!trimmed) return null;
  return toPositiveFiniteMs(Date.parse(trimmed));
}

function computeTerminalRuntimeMs(input: WorkUnitRuntimeInput): number | null {
  const createMs = parsePositiveTimestampMs(input.createTime);
  const completeMs = parsePositiveTimestampMs(input.completeTime);
  if (createMs === null || completeMs === null || completeMs < createMs) {
    return null;
  }
  return completeMs - createMs;
}

function computeActiveRuntimeMs(input: WorkUnitRuntimeInput, nowMs: number): number | null {
  if (!Number.isFinite(nowMs)) return null;
  const createMs = parsePositiveTimestampMs(input.createTime);
  if (createMs === null || nowMs < createMs) {
    return null;
  }
  return nowMs - createMs;
}

/**
 * Computes elapsed wall-time runtime in milliseconds for a Stage 2 WorkUnit.
 *
 * - Terminal states (`COMPLETED`, `FAILED`, `STOPPED`): `completeTime - createTime`.
 * - Non-terminal states: `nowMs - createTime` using the caller-injected `nowMs`.
 * - Unspecified/unknown states, invalid/non-positive timestamps, or negative deltas: `null`.
 */
export function computeWorkUnitRuntimeMs(
  input: WorkUnitRuntimeInput | null | undefined,
  nowMs: number,
): number | null {
  if (!input?.state) return null;
  if (isTerminalWorkUnitState(input.state)) {
    return computeTerminalRuntimeMs(input);
  }
  if (isNonTerminalWorkUnitState(input.state)) {
    return computeActiveRuntimeMs(input, nowMs);
  }
  return null;
}

function formatCompoundUnit(
  major: number,
  majorUnit: string,
  minor: number,
  minorUnit: string,
): string {
  return minor > 0 ? `${major}${majorUnit} ${minor}${minorUnit}` : `${major}${majorUnit}`;
}

/**
 * Formats a non-negative duration in milliseconds concisely (e.g. `0s`, `45s`, `1m 30s`,
 * `2h 5m`, `4d 19h`). Returns `'—'` for `NaN`, non-finite, or negative inputs.
 */
export function formatRuntimeDuration(durationMs: number): string {
  if (!Number.isFinite(durationMs) || durationMs < 0) {
    return RUNTIME_UNAVAILABLE_DISPLAY;
  }
  const totalSeconds = Math.floor(durationMs / MS_PER_SECOND) || 0;
  if (totalSeconds < SECONDS_PER_MINUTE) {
    return `${totalSeconds}s`;
  }
  if (totalSeconds < SECONDS_PER_HOUR) {
    const minutes = Math.floor(totalSeconds / SECONDS_PER_MINUTE);
    const seconds = totalSeconds % SECONDS_PER_MINUTE;
    return formatCompoundUnit(minutes, 'm', seconds, 's');
  }
  if (totalSeconds < SECONDS_PER_DAY) {
    const hours = Math.floor(totalSeconds / SECONDS_PER_HOUR);
    const minutes = Math.floor((totalSeconds % SECONDS_PER_HOUR) / SECONDS_PER_MINUTE);
    return formatCompoundUnit(hours, 'h', minutes, 'm');
  }
  const days = Math.floor(totalSeconds / SECONDS_PER_DAY);
  const hours = Math.floor((totalSeconds % SECONDS_PER_DAY) / SECONDS_PER_HOUR);
  return formatCompoundUnit(days, 'd', hours, 'h');
}

/**
 * Computes and formats a Stage 2 WorkUnit's elapsed wall-time runtime concisely,
 * returning `'—'` when unavailable or invalid.
 */
export function formatWorkUnitRuntime(
  input: WorkUnitRuntimeInput | null | undefined,
  nowMs: number,
): string {
  const runtimeMs = computeWorkUnitRuntimeMs(input, nowMs);
  return runtimeMs === null ? RUNTIME_UNAVAILABLE_DISPLAY : formatRuntimeDuration(runtimeMs);
}
