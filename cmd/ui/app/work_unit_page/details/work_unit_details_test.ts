// Copyright 2025 Google LLC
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

import { DatePipe } from '@angular/common';
import { provideRouter } from '@angular/router';

import { WORK_UNIT_1 } from 'app/common/mock_data';
import { type WorkUnit } from 'app/protos/experiment_state_server';
import { NOW_PROVIDER } from 'app/service/constants';
import { RUNTIME_UNAVAILABLE_DISPLAY } from 'app/service/work_unit_runtime';
import { bootstrap, cleanState, getEl, getEls, setupModule } from 'app/testing/test';

import { WorkUnitDetails } from './work_unit_details';

const KEY_VALUE_PAIR_SELECTOR = '.key-value-pair';
const TERM_SELECTOR = 'dt';
const DEFINITION_SELECTOR = 'dd';
const NOTES_SELECTOR = '.work-unit-summary-notes p';

const VALID_CREATE_TIME = '2026-06-08T00:00:00Z';
const VALID_UPDATE_TIME = '2026-06-08T00:30:00Z';
const VALID_COMPLETE_TIME = '2026-06-08T01:45:00Z';
const FIXED_NOW_MS = Date.parse('2026-06-08T00:30:00Z');

function getMetadataMap(): Map<string, string> {
  const entries = new Map<string, string>();
  for (const row of getEls(KEY_VALUE_PAIR_SELECTOR)) {
    const label = row.querySelector(TERM_SELECTOR)?.textContent?.trim() ?? '';
    const value = row.querySelector(DEFINITION_SELECTOR)?.textContent?.trim() ?? '';
    entries.set(label, value);
  }
  return entries;
}

describe('WorkUnitDetails Component', () => {
  const state = cleanState(() => {
    const datePipe = new DatePipe('en-US');

    setupModule({
      imports: [WorkUnitDetails],
      providers: [provideRouter([]), { provide: NOW_PROVIDER, useValue: () => FIXED_NOW_MS }],
    });

    return { datePipe };
  }, beforeEach);

  it('should be created and preserve existing metadata fields', () => {
    const workUnit: WorkUnit = {
      ...WORK_UNIT_1,
      createTime: VALID_CREATE_TIME,
      updateTime: VALID_UPDATE_TIME,
      tags: ['tag-a', 'tag-b'],
      notes: 'Operational drill-down note',
      currentWorkUnitExecution: {
        status: { state: 'RUNNING' },
      },
    };

    const comp = bootstrap(WorkUnitDetails, { workUnit }) as WorkUnitDetails;
    expect(comp).toBeTruthy();
    expect(comp.workUnit()).toEqual(workUnit);

    const metadata = getMetadataMap();
    expect(metadata.get('Created')).toBe(state.datePipe.transform(VALID_CREATE_TIME, 'short'));
    expect(metadata.get('Last Updated')).toBe(state.datePipe.transform(VALID_UPDATE_TIME, 'short'));
    expect(metadata.has('Completed')).toBe(false);
    expect(metadata.get('Runtime')).toBe('30m');
    expect(metadata.get('Tags')).toContain('tag-a');
    expect(metadata.get('Tags')).toContain('tag-b');
    expect(getEl(NOTES_SELECTOR).textContent?.trim()).toBe('Operational drill-down note');
  });

  it('should display Completed timestamp and terminal Runtime when completeTime is valid', () => {
    const workUnit: WorkUnit = {
      ...WORK_UNIT_1,
      createTime: VALID_CREATE_TIME,
      updateTime: VALID_UPDATE_TIME,
      currentWorkUnitExecution: {
        ...WORK_UNIT_1.currentWorkUnitExecution,
        status: { state: 'COMPLETED' },
        completeTime: VALID_COMPLETE_TIME,
      },
    };

    bootstrap(WorkUnitDetails, { workUnit });

    const metadata = getMetadataMap();
    expect(metadata.get('Created')).toBe(state.datePipe.transform(VALID_CREATE_TIME, 'short'));
    expect(metadata.get('Last Updated')).toBe(state.datePipe.transform(VALID_UPDATE_TIME, 'short'));
    expect(metadata.get('Completed')).toBe(state.datePipe.transform(VALID_COMPLETE_TIME, 'short'));
    expect(metadata.get('Runtime')).toBe('1h 45m');
  });

  it.each([
    {
      description: 'currentWorkUnitExecution is missing',
      workUnit: {
        name: WORK_UNIT_1.name,
        createTime: VALID_CREATE_TIME,
      } as WorkUnit,
    },
    {
      description: 'completeTime is unset',
      workUnit: {
        ...WORK_UNIT_1,
        currentWorkUnitExecution: {},
      } as WorkUnit,
    },
    {
      description: 'completeTime is an empty string',
      workUnit: {
        ...WORK_UNIT_1,
        currentWorkUnitExecution: { completeTime: '' },
      } as WorkUnit,
    },
    {
      description: 'completeTime is Unix epoch zero',
      workUnit: {
        ...WORK_UNIT_1,
        currentWorkUnitExecution: { completeTime: '1970-01-01T00:00:00Z' },
      } as WorkUnit,
    },
    {
      description: 'completeTime is pre-epoch zero timestamp',
      workUnit: {
        ...WORK_UNIT_1,
        currentWorkUnitExecution: { completeTime: '0001-01-01T00:00:00Z' },
      } as WorkUnit,
    },
    {
      description: 'completeTime is malformed',
      workUnit: {
        ...WORK_UNIT_1,
        currentWorkUnitExecution: { completeTime: 'not-a-date' },
      } as WorkUnit,
    },
  ])('should omit Completed cleanly when $description', ({ workUnit }) => {
    bootstrap(WorkUnitDetails, { workUnit });

    const metadata = getMetadataMap();
    expect(metadata.has('Completed')).toBe(false);
    expect(metadata.get('Created')).toBe(state.datePipe.transform(VALID_CREATE_TIME, 'short'));
    expect(metadata.get('Runtime')).toBe(RUNTIME_UNAVAILABLE_DISPLAY);
  });

  it('should display em-dash for Runtime when terminal completeTime is missing or invalid', () => {
    const workUnit: WorkUnit = {
      ...WORK_UNIT_1,
      createTime: VALID_CREATE_TIME,
      currentWorkUnitExecution: {
        status: { state: 'FAILED' },
        completeTime: '',
      },
    };

    bootstrap(WorkUnitDetails, { workUnit });

    const metadata = getMetadataMap();
    expect(metadata.has('Completed')).toBe(false);
    expect(metadata.get('Runtime')).toBe(RUNTIME_UNAVAILABLE_DISPLAY);
  });
});
