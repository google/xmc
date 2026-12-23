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
import { MatChipHarness } from '@angular/material/chips/testing';
import { MatProgressBarHarness } from '@angular/material/progress-bar/testing';

/** Harness for interacting with <xmc-study-budget-scorecard> in tests. */
export class StudyBudgetScorecardHarness extends ComponentHarness {
  static hostSelector =
    'xmc-study-budget-scorecard, [data-component-selector="xmc-study-budget-scorecard"]';

  private readonly _title = this.locatorFor('.scorecard-title');
  private readonly _lifecycleChip = this.locatorFor(MatChipHarness);
  private readonly _budgetRatio = this.locatorFor('.budget-ratio');
  private readonly _progressBar = this.locatorForOptional(MatProgressBarHarness);
  private readonly _bucketLabels = this.locatorForAll('.bucket-label');
  private readonly _bucketValues = this.locatorForAll('.bucket-value');
  private readonly _attributionNote = this.locatorFor('.attribution-note');

  async getTitle(): Promise<string> {
    return (await this._title()).text();
  }

  async getLifecycleLabel(): Promise<string> {
    return (await this._lifecycleChip()).getText();
  }

  async getBudgetRatioText(): Promise<string> {
    return (await this._budgetRatio()).text();
  }

  async hasProgressBar(): Promise<boolean> {
    return !!(await this._progressBar());
  }

  async getProgressValue(): Promise<number | null> {
    const bar = await this._progressBar();
    return bar ? bar.getValue() : null;
  }

  async getBucketCounts(): Promise<Record<string, string>> {
    const [labels, values] = await Promise.all([this._bucketLabels(), this._bucketValues()]);
    const result: Record<string, string> = {};
    for (let i = 0; i < labels.length; i++) {
      result[(await labels[i].text()).trim()] = (await values[i].text()).trim();
    }
    return result;
  }

  async getAttributionNote(): Promise<string> {
    return (await this._attributionNote()).text();
  }
}
