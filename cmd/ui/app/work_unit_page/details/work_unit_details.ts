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
import { CommonModule } from '@angular/common';
import { ChangeDetectionStrategy, Component, computed, inject, input } from '@angular/core';
import { MatCardModule } from '@angular/material/card';
import { MatChipsModule } from '@angular/material/chips';
import { MatDividerModule } from '@angular/material/divider';

import { Tag } from 'app/common/components/tag/tag';
import { type WorkUnit } from 'app/protos/experiment_state_server';
import { NOW_PROVIDER } from 'app/service/constants';
import {
  extractWorkUnitRuntimeInput,
  formatWorkUnitRuntime,
  parsePositiveTimestampMs,
} from 'app/service/work_unit_runtime';

/**
 * Work unit details component.
 */
@Component({
  selector: 'xmc-work-unit-details',
  standalone: true,
  templateUrl: './work_unit_details.ng.html',
  styleUrl: './work_unit_details.scss',
  imports: [
    // keep-sorted start
    CommonModule,
    MatCardModule,
    MatChipsModule,
    MatDividerModule,
    Tag,
    // keep-sorted end
  ],
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class WorkUnitDetails {
  readonly workUnit = input.required<WorkUnit>();
  private readonly nowProvider = inject(NOW_PROVIDER);

  protected readonly completeTime = computed<string | null>(() => {
    const raw = this.workUnit().currentWorkUnitExecution?.completeTime;
    return typeof raw === 'string' && parsePositiveTimestampMs(raw) !== null ? raw : null;
  });

  protected readonly runtime = computed<string>(() =>
    formatWorkUnitRuntime(extractWorkUnitRuntimeInput(this.workUnit()), this.nowProvider()),
  );
}
