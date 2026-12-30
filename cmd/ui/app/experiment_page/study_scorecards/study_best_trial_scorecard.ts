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
import { RouterLink } from '@angular/router';

import { ParallelCoordinatesData, TrajectoryWorkUnitState } from 'app/service/dashboard_models';

import { selectBestObservedTrial, SupportedObjectiveGoal } from './study_best_trial';

const GOAL_LABELS: Readonly<Record<SupportedObjectiveGoal, string>> = {
  MINIMIZE: 'Minimize',
  MAXIMIZE: 'Maximize',
};

const NON_COMPLETED_BADGES: Readonly<
  Partial<Record<TrajectoryWorkUnitState, { readonly label: string; readonly cssClass: string }>>
> = {
  RUNNING: { label: 'Running (non-completed)', cssClass: 'chip chip-info' },
  STOPPED: { label: 'Stopped (non-completed)', cssClass: 'chip' },
  FAILED: { label: 'Failed (non-completed)', cssClass: 'chip chip-error' },
  PARTIALLY_FAILED: { label: 'Partially failed (non-completed)', cssClass: 'chip chip-error' },
};

/** Displays the study-wide best observed trial derived from unfiltered parallel-coordinates data. */
@Component({
  selector: 'xmc-study-best-trial-scorecard',
  standalone: true,
  imports: [MatCardModule, RouterLink],
  templateUrl: './study_best_trial_scorecard.ng.html',
  styleUrl: './study_best_trial_scorecard.scss',
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class StudyBestTrialScorecard {
  readonly xid = input.required<string>();
  readonly parallelData = input<ParallelCoordinatesData | null | undefined>(undefined);
  readonly loading = input<boolean>(false);
  readonly unavailableReason = input<string | null>(null);

  protected readonly selection = computed(() => {
    const data = this.parallelData();
    return data ? selectBestObservedTrial(data) : null;
  });
  protected readonly bestTrial = computed(() => {
    const result = this.selection();
    return result?.status === 'ok' ? result.trial : null;
  });
  protected readonly goalLabel = computed(() => {
    const trial = this.bestTrial();
    return trial ? GOAL_LABELS[trial.goal] : null;
  });
  protected readonly nonCompletedBadge = computed(() => {
    const trial = this.bestTrial();
    if (!trial?.isNonCompleted) return null;
    return (
      NON_COMPLETED_BADGES[trial.state] ?? {
        label: `${trial.state} (non-completed)`,
        cssClass: 'chip',
      }
    );
  });
  protected readonly emptyMessage = computed(() => {
    if (this.loading() && !this.parallelData()) return 'Loading best observed trial…';
    if (this.unavailableReason()) return this.unavailableReason()!;
    return this.selection()?.status === 'unsupported-goal'
      ? 'Objective goal is not specified.'
      : 'No measured trials yet.';
  });
  protected readonly formatParamValue = (value: number | string): string =>
    value === '' ? '""' : String(value);
}
