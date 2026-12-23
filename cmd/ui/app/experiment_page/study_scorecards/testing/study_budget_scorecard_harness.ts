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

import { ComponentHarness } from '@angular/cdk/testing';
import { MatProgressBarHarness } from '@angular/material/progress-bar/testing';

/** Harness for interacting with <xmc-study-budget-scorecard> in tests. */
export class StudyBudgetScorecardHarness extends ComponentHarness {
  static hostSelector = 'xmc-study-budget-scorecard';

  private readonly _title = this.locatorFor('.scorecard-title');
  private readonly _lifecycleChip = this.locatorFor('[data-testid="study-lifecycle-chip"]');
  private readonly _budgetValue = this.locatorFor('[data-testid="study-budget-value"]');
  private readonly _budgetPercent = this.locatorForOptional('[data-testid="study-budget-percent"]');
  private readonly _progressBar = this.locatorForOptional(MatProgressBarHarness);
  private readonly _attributionNote = this.locatorFor('[data-testid="study-attribution-note"]');

  async getTitle(): Promise<string> {
    return (await this._title()).text();
  }
  async getLifecycleLabel(): Promise<string> {
    return (await this._lifecycleChip()).text();
  }
  async getBudgetValue(): Promise<string> {
    return (await this._budgetValue()).text();
  }
  async getProgressPercentText(): Promise<string | null> {
    return (await this._budgetPercent())?.text() ?? null;
  }
  async getProgressBarValue(): Promise<number | null> {
    return (await this._progressBar())?.getValue() ?? null;
  }
  async hasBucket(key: string): Promise<boolean> {
    return !!(await this.locatorForOptional(`[data-testid="study-bucket-${key}"]`)());
  }
  async getBucketValue(key: string): Promise<string> {
    return (await this.locatorFor(`[data-testid="study-bucket-${key}"] .bucket-value`)()).text();
  }
  async getAttributionNote(): Promise<string> {
    return (await this._attributionNote()).text();
  }
}
