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

/** Harness for interacting with <xmc-study-best-trial-scorecard> in tests. */
export class StudyBestTrialScorecardHarness extends ComponentHarness {
  static hostSelector = 'xmc-study-best-trial-scorecard';

  private readonly _title = this.locatorFor('.scorecard-title');
  private readonly _widLink = this.locatorForOptional('[data-testid="study-best-trial-wid-link"]');
  private readonly _params = this.locatorForAll('[data-testid="study-best-trial-param"]');

  private async readTestId(id: string): Promise<string | null> {
    return (
      (await this.locatorForOptional(`[data-testid="study-best-trial-${id}"]`)())?.text() ?? null
    );
  }

  getTitle = async (): Promise<string> => (await this._title()).text();
  getGoal = (): Promise<string | null> => this.readTestId('goal');
  getObjective = (): Promise<string | null> => this.readTestId('objective');
  getMetric = (): Promise<string | null> => this.readTestId('metric');
  getWidText = async (): Promise<string | null> => (await this._widLink())?.text() ?? null;
  getWidHref = async (): Promise<string | null> =>
    (await this._widLink())?.getAttribute('href') ?? null;
  getTrialId = (): Promise<string | null> => this.readTestId('trial-id');
  getTieNote = (): Promise<string | null> => this.readTestId('tie-note');
  getNonCompletedLabel = (): Promise<string | null> => this.readTestId('non-completed');
  getEmptyMessage = (): Promise<string | null> => this.readTestId('empty');
  getParameters = async (): Promise<string[]> =>
    Promise.all((await this._params()).map((el) => el.text()));
}
