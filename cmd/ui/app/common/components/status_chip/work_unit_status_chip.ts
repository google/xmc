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

import { WorkUnitStatus } from 'app/protos/experiment_state_server';

import { StatusOption } from './status_chip';

type KnownWorkUnitState =
  | 'WORK_UNIT_STATE_UNSPECIFIED'
  | 'INITIALIZING'
  | 'SCHEDULING'
  | 'STARTING'
  | 'RUNNING'
  | 'PARTIALLY_FAILED'
  | 'STOPPING'
  | 'RESTARTING'
  | 'STOPPED'
  | 'DESCHEDULING'
  | 'COMPLETED'
  | 'FAILED'
  | 'SCHEDULING_PAUSED';

const WORK_UNIT_STATUS_OPTIONS: Readonly<Record<KnownWorkUnitState, StatusOption>> = {
  WORK_UNIT_STATE_UNSPECIFIED: StatusOption.UNKNOWN,
  INITIALIZING: StatusOption.INITIALIZING,
  SCHEDULING: StatusOption.SCHEDULING,
  STARTING: StatusOption.STARTING,
  RUNNING: StatusOption.RUNNING,
  PARTIALLY_FAILED: StatusOption.FAILED,
  STOPPING: StatusOption.STOPPING,
  RESTARTING: StatusOption.RESTARTING,
  STOPPED: StatusOption.STOPPED,
  DESCHEDULING: StatusOption.DESCHEDULING,
  COMPLETED: StatusOption.COMPLETED,
  FAILED: StatusOption.FAILED,
  SCHEDULING_PAUSED: StatusOption.SCHEDULING_PAUSED,
};

const WORK_UNIT_STATUS_MAP: ReadonlyMap<string, StatusOption> = new Map(
  Object.entries(WORK_UNIT_STATUS_OPTIONS),
);

/**
 * Maps a WorkUnitState string to its StatusOption for xmc-status-chip rendering.
 *
 * Unknown, empty, or nullish states safely fall back to StatusOption.UNKNOWN without throwing.
 */
export function mapWorkUnitStateToStatusOption(
  state: WorkUnitStatus.WorkUnitState | null | undefined,
): StatusOption {
  if (!state) {
    return StatusOption.UNKNOWN;
  }
  return WORK_UNIT_STATUS_MAP.get(state) ?? StatusOption.UNKNOWN;
}
