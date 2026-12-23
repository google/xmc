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
import { MatChipsModule } from '@angular/material/chips';
import { MatProgressBarModule } from '@angular/material/progress-bar';

import { Experiment } from 'app/protos/experiment_state_server';

import { decodeStudyProgress, StudyCounts, StudyLifecycle } from './study_progress';

const UNKNOWN = 'Unknown';
const LIFECYCLE_MAP: Readonly<Record<StudyLifecycle, { label: string; cls: string }>> = {
  launching: { label: 'Launching', cls: 'chip-active' },
  draining_exhausted: { label: 'Draining (budget reached)', cls: 'chip-active' },
  draining_completing: { label: 'Draining', cls: 'chip-active' },
  finalizing: { label: 'Finalizing', cls: 'chip-pending' },
  completed: { label: 'Completed', cls: 'chip-completed' },
  failed: { label: 'Launch failed', cls: 'chip-failed' },
  inactive: { label: 'Inactive', cls: 'chip-neutral' },
  unknown: { label: UNKNOWN, cls: 'chip-neutral' },
};
const BUCKETS = ['completed', 'active', 'failed', 'stopped'] as const;

function buildBucketRows(counts: StudyCounts) {
  const keys =
    counts.kind === 'unknown' || counts.buckets.other > 0n
      ? ([...BUCKETS, 'other'] as const)
      : BUCKETS;
  return keys.map((key) => ({
    key,
    label: key[0].toUpperCase() + key.slice(1),
    value: counts.kind === 'known' ? counts.buckets[key].toLocaleString() : UNKNOWN,
  }));
}

/** Displays trial budget progress, lifecycle state, and neutral work-unit counts for a STUDY. */
@Component({
  selector: 'xmc-study-budget-scorecard',
  standalone: true,
  imports: [MatCardModule, MatChipsModule, MatProgressBarModule],
  templateUrl: './study_budget_scorecard.ng.html',
  styleUrl: './study_budget_scorecard.scss',
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class StudyBudgetScorecard {
  readonly experiment = input.required<Experiment>();
  protected readonly summary = computed(() => decodeStudyProgress(this.experiment()));
  protected readonly lifecycleView = computed(() => LIFECYCLE_MAP[this.summary().lifecycle]);
  protected readonly budgetRatioText = computed(() => {
    const { counts, budget } = this.summary();
    if (counts.kind === 'unknown' && budget.kind === 'unknown') return UNKNOWN;
    const dispatched = counts.kind === 'known' ? counts.total.toLocaleString() : UNKNOWN;
    const maxBudget = budget.kind === 'known' ? budget.maxTrialBudget.toLocaleString() : UNKNOWN;
    return `${dispatched} / ${maxBudget}`;
  });
  protected readonly bucketRows = computed(() => buildBucketRows(this.summary().counts));
}
