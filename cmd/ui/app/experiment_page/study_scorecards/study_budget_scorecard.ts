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

import { ChangeDetectionStrategy, Component, computed, input } from '@angular/core';
import { MatCardModule } from '@angular/material/card';
import { MatProgressBarModule } from '@angular/material/progress-bar';

import { Experiment } from 'app/protos/experiment_state_server';

import { deriveStudyProgress, StudyLifecycleTone } from './study_progress';

const LIFECYCLE_TONE_CLASSES: Readonly<Record<StudyLifecycleTone, string>> = {
  active: 'lifecycle-chip lifecycle-active',
  pending: 'lifecycle-chip lifecycle-pending',
  completed: 'lifecycle-chip lifecycle-completed',
  error: 'lifecycle-chip lifecycle-error',
  neutral: 'lifecycle-chip lifecycle-neutral',
};

const CORE_BUCKET_KEYS = ['completed', 'active', 'failed', 'stopped'] as const;
const BUCKET_LABELS: Readonly<Record<(typeof CORE_BUCKET_KEYS)[number] | 'other', string>> = {
  completed: 'Completed',
  active: 'Active',
  failed: 'Failed',
  stopped: 'Stopped',
  other: 'Other',
};

function formatBigIntOrUnknown(value: bigint | null): string {
  return value === null ? 'Unknown' : value.toLocaleString();
}

/** Displays trial budget progress, study lifecycle phase, and neutral work-unit state buckets. */
@Component({
  selector: 'xmc-study-budget-scorecard',
  standalone: true,
  imports: [MatCardModule, MatProgressBarModule],
  templateUrl: './study_budget_scorecard.ng.html',
  styleUrl: './study_budget_scorecard.scss',
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class StudyBudgetScorecard {
  readonly experiment = input.required<Experiment>();
  protected readonly progress = computed(() => deriveStudyProgress(this.experiment()));
  protected readonly lifecycleChipClass = computed(
    () => LIFECYCLE_TONE_CLASSES[this.progress().lifecycle.tone],
  );

  protected readonly budgetSummaryText = computed(() => {
    const { counts, budget } = this.progress();
    if (counts === null && budget === null) return 'Unknown';
    return `${formatBigIntOrUnknown(counts?.total ?? null)} / ${formatBigIntOrUnknown(budget)}`;
  });

  protected readonly bucketRows = computed(() => {
    const counts = this.progress().counts;
    const keys =
      counts === null || counts.other > 0n
        ? ([...CORE_BUCKET_KEYS, 'other'] as const)
        : CORE_BUCKET_KEYS;
    return keys.map((key) => ({
      key,
      label: BUCKET_LABELS[key],
      value: formatBigIntOrUnknown(counts ? counts[key] : null),
    }));
  });
}
