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

import { getHarness } from '@angular/cdk/testing/catalyst/async';
import { MatChipHarness } from '@angular/material/chips/testing';
import { NoopAnimationsModule } from '@angular/platform-browser/animations';

import { bootstrap, cleanState, setupModule } from 'app/testing/test';

import { StatusChip, StatusOption } from './status_chip';
import { mapWorkUnitStateToStatusOption } from './work_unit_status_chip';

const EXPECTED_OPTIONS: ReadonlyArray<{
  readonly state: string;
  readonly expected: StatusOption;
}> = [
  { state: 'WORK_UNIT_STATE_UNSPECIFIED', expected: StatusOption.UNKNOWN },
  { state: 'INITIALIZING', expected: StatusOption.INITIALIZING },
  { state: 'SCHEDULING', expected: StatusOption.SCHEDULING },
  { state: 'STARTING', expected: StatusOption.STARTING },
  { state: 'RUNNING', expected: StatusOption.RUNNING },
  { state: 'PARTIALLY_FAILED', expected: StatusOption.FAILED },
  { state: 'STOPPING', expected: StatusOption.STOPPING },
  { state: 'RESTARTING', expected: StatusOption.RESTARTING },
  { state: 'STOPPED', expected: StatusOption.STOPPED },
  { state: 'DESCHEDULING', expected: StatusOption.DESCHEDULING },
  { state: 'COMPLETED', expected: StatusOption.COMPLETED },
  { state: 'FAILED', expected: StatusOption.FAILED },
  { state: 'SCHEDULING_PAUSED', expected: StatusOption.SCHEDULING_PAUSED },
];

const RENDERING_CASES: ReadonlyArray<{
  readonly state: string;
  readonly expectedText: string;
  readonly expectedClass: string;
}> = [
  { state: 'STOPPED', expectedText: 'Stopped', expectedClass: 'black' },
  { state: 'PARTIALLY_FAILED', expectedText: 'Failed', expectedClass: 'red' },
  { state: 'RESTARTING', expectedText: 'Restarting', expectedClass: 'yellow' },
  { state: 'COMPLETED', expectedText: 'Completed', expectedClass: 'green' },
  { state: 'FAILED', expectedText: 'Failed', expectedClass: 'red' },
  { state: 'UNRECOGNIZED', expectedText: 'Unknown', expectedClass: 'yellow' },
];

describe('work_unit_status_chip', () => {
  cleanState(() => {
    setupModule({
      imports: [StatusChip, NoopAnimationsModule],
    });
    return {};
  }, beforeEach);

  it('covers all 13 canonical WorkUnitState values', () => {
    expect(EXPECTED_OPTIONS).toHaveLength(13);
  });

  for (const { state, expected } of EXPECTED_OPTIONS) {
    it(`maps ${state} to ${expected}`, () => {
      expect(mapWorkUnitStateToStatusOption(state)).toBe(expected);
    });
  }

  it('explicitly maps PARTIALLY_FAILED rather than falling back to UNKNOWN', () => {
    const option = mapWorkUnitStateToStatusOption('PARTIALLY_FAILED');

    expect(option).toBe(StatusOption.FAILED);
    expect(option).not.toBe(StatusOption.UNKNOWN);
  });

  it('uses COMPLETED as terminal success and treats SUCCEEDED and PENDING as unknown', () => {
    expect(mapWorkUnitStateToStatusOption('COMPLETED')).toBe(StatusOption.COMPLETED);
    expect(mapWorkUnitStateToStatusOption('SUCCEEDED')).toBe(StatusOption.UNKNOWN);
    expect(mapWorkUnitStateToStatusOption('PENDING')).toBe(StatusOption.UNKNOWN);
  });

  it('keeps STOPPED neutral and distinct from FAILED, RESTARTING, PARTIALLY_FAILED, and UNKNOWN', () => {
    const stopped = mapWorkUnitStateToStatusOption('STOPPED');
    const failed = mapWorkUnitStateToStatusOption('FAILED');
    const restarting = mapWorkUnitStateToStatusOption('RESTARTING');
    const partiallyFailed = mapWorkUnitStateToStatusOption('PARTIALLY_FAILED');
    const unknown = mapWorkUnitStateToStatusOption('WORK_UNIT_STATE_UNSPECIFIED');

    expect(stopped).toBe(StatusOption.STOPPED);
    expect(stopped.toLowerCase()).not.toContain('early stopped');
    expect(stopped).not.toBe(failed);
    expect(stopped).not.toBe(restarting);
    expect(stopped).not.toBe(partiallyFailed);
    expect(stopped).not.toBe(unknown);
  });

  it('safely returns UNKNOWN for empty, nullish, unrecognized, and prototype-key inputs', () => {
    const invalidInputs: ReadonlyArray<string | null | undefined> = [
      '',
      '   ',
      'running',
      'FUTURE_WORK_UNIT_STATE',
      null,
      undefined,
      'toString',
      'constructor',
      '__proto__',
    ];

    for (const input of invalidInputs) {
      expect(() => mapWorkUnitStateToStatusOption(input)).not.toThrow();
      expect(mapWorkUnitStateToStatusOption(input)).toBe(StatusOption.UNKNOWN);
    }
  });

  for (const tc of RENDERING_CASES) {
    it(`renders mapped ${tc.state} state in StatusChip`, async () => {
      bootstrap(StatusChip, { status: mapWorkUnitStateToStatusOption(tc.state) });
      const chipHarness = await getHarness(MatChipHarness);
      const text = await chipHarness.getText();
      const host = await chipHarness.host();

      expect(text).toBe(tc.expectedText);
      expect(text.toLowerCase()).not.toContain('early stopped');
      expect(await host.hasClass(tc.expectedClass)).toBe(true);
    });
  }
});
