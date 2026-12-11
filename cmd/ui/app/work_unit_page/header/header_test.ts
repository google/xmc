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

import { MatChipHarness } from '@angular/material/chips/testing';
import { NoopAnimationsModule } from '@angular/platform-browser/animations';
import { RouterModule } from '@angular/router';
import { of } from 'rxjs';

import { ConfirmDialogService } from 'app/common/components/confirmation_dialog/confirmation_dialog_service';
import { EXPERIMENT_1, WORK_UNIT_1 } from 'app/common/mock_data';
import { ExperimentService } from 'app/service/experiment_service';
import { SnackbarService } from 'app/service/snackbar_service';
import { WorkUnitsService } from 'app/service/work_units_service';
import { bootstrap, getHarness, setupModule } from 'app/testing/test';

import { WorkUnitPageStore } from '../work_unit_page_store';
import { Header } from './header';

const STATUS_CHIP_SELECTOR = 'xmc-status-chip';

describe('WorkUnitHeader Component', () => {
  let workUnitsServiceSpy: jasmine.SpyObj<WorkUnitsService>;
  let experimentServiceSpy: jasmine.SpyObj<ExperimentService>;
  let snackbarServiceSpy: jasmine.SpyObj<SnackbarService>;
  let confirmDialogServiceSpy: jasmine.SpyObj<ConfirmDialogService>;
  let workUnitPageStoreSpy: jasmine.SpyObj<WorkUnitPageStore>;

  beforeEach(() => {
    workUnitsServiceSpy = jasmine.createSpyObj<WorkUnitsService>('workUnitsService', [
      'stopWorkUnit',
      'restartWorkUnit',
    ]);
    experimentServiceSpy = jasmine.createSpyObj<ExperimentService>('experimentService', [
      'getExperiment',
    ]);
    snackbarServiceSpy = jasmine.createSpyObj<SnackbarService>('snackbarService', ['open']);
    confirmDialogServiceSpy = jasmine.createSpyObj<ConfirmDialogService>('confirmDialogService', {
      open: of(true),
    });
    workUnitPageStoreSpy = jasmine.createSpyObj<WorkUnitPageStore>('workUnitPageStore', [
      'fetchWorkUnitPageData',
    ]);

    setupModule({
      imports: [
        NoopAnimationsModule, // This makes test faster and more stable.
        RouterModule.forRoot([]),
      ],
      providers: [
        { provide: WorkUnitsService, useValue: workUnitsServiceSpy },
        { provide: ExperimentService, useValue: experimentServiceSpy },
        { provide: SnackbarService, useValue: snackbarServiceSpy },
        { provide: ConfirmDialogService, useValue: confirmDialogServiceSpy },
        { provide: WorkUnitPageStore, useValue: workUnitPageStoreSpy },
      ],
    });
  });

  it('should be created', () => {
    const comp = bootstrap(Header, {
      workUnit: WORK_UNIT_1,
      experiment: EXPERIMENT_1,
    });
    expect(comp).toBeTruthy();
  });

  it('should call stopWorkUnit and fetchWorkUnitPageData when stop is confirmed', () => {
    const comp = bootstrap(Header, {
      workUnit: WORK_UNIT_1,
      experiment: EXPERIMENT_1,
    }) as Header;

    workUnitsServiceSpy.stopWorkUnit.and.returnValue(of({}));

    comp.stop();

    expect(workUnitsServiceSpy.stopWorkUnit).toHaveBeenCalledWith({
      xid: '1',
      wid: '1',
    });
    expect(workUnitPageStoreSpy.fetchWorkUnitPageData).toHaveBeenCalled();
  });

  it('should call restartWorkUnit and fetchWorkUnitPageData when restart is confirmed', () => {
    const comp = bootstrap(Header, {
      workUnit: WORK_UNIT_1,
      experiment: EXPERIMENT_1,
    }) as Header;

    workUnitsServiceSpy.restartWorkUnit.and.returnValue(of({}));

    comp.restart();

    expect(workUnitsServiceSpy.restartWorkUnit).toHaveBeenCalledWith({
      xid: '1',
      wid: '1',
    });
    expect(workUnitPageStoreSpy.fetchWorkUnitPageData).toHaveBeenCalled();
  });

  const expectedStatusChips: ReadonlyArray<{ state?: string; expected: string }> = [
    { state: 'RUNNING', expected: 'Running' },
    { state: 'DESCHEDULING', expected: 'Descheduling' },
    { state: 'STARTING', expected: 'Starting' },
    { state: 'SCHEDULING', expected: 'Scheduling' },
    { state: 'INITIALIZING', expected: 'Initializing' },
    { state: 'STOPPED', expected: 'Not Running' },
    { state: undefined, expected: 'Unknown' },
  ];

  for (const tc of expectedStatusChips) {
    it(`should show the ${tc.expected} status chip for state ${tc.state}`, async () => {
      bootstrap(Header, {
        workUnit: {
          ...WORK_UNIT_1,
          currentWorkUnitExecution: {
            ...WORK_UNIT_1.currentWorkUnitExecution,
            status: { state: tc.state },
          },
        },
        experiment: EXPERIMENT_1,
      });

      const chip = await getHarness(MatChipHarness.with({ ancestor: STATUS_CHIP_SELECTOR }));
      expect(await chip.getText()).toBe(tc.expected);
    });
  }
});
