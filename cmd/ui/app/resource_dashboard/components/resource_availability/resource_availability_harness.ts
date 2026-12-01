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

/** Test harness for a single row in the accelerator quota & availability table. */
export class AvailabilityRowHarness extends ComponentHarness {
  static hostSelector = '[data-testid="availability-row"]';

  private readonly cells = this.locatorForAll('td');

  /** Returns the trimmed text of all cells in the row. */
  async getCellTexts(): Promise<string[]> {
    const cellEls = await this.cells();
    return Promise.all(cellEls.map(async (cell) => (await cell.text()).trim()));
  }
}

/** Test harness for ResourceAvailabilityComponent. */
export class ResourceAvailabilityHarness extends ComponentHarness {
  static hostSelector = 'xmc-rod-resource-availability';

  private readonly loadingEl = this.locatorForOptional('[data-testid="availability-loading"]');
  private readonly emptyEl = this.locatorForOptional('[data-testid="availability-empty"]');
  private readonly contentEl = this.locatorForOptional('[data-testid="availability-content"]');
  private readonly refreshBtn = this.locatorFor('[data-testid="availability-refresh-btn"]');
  private readonly rows = this.locatorForAll(AvailabilityRowHarness);

  async isLoading(): Promise<boolean> {
    return (await this.loadingEl()) !== null;
  }

  async isEmpty(): Promise<boolean> {
    return (await this.emptyEl()) !== null;
  }

  async hasContent(): Promise<boolean> {
    return (await this.contentEl()) !== null;
  }

  async getTableRows(): Promise<AvailabilityRowHarness[]> {
    return this.rows();
  }

  async clickRefresh(): Promise<void> {
    await (await this.refreshBtn()).click();
  }

  async isRefreshDisabled(): Promise<boolean> {
    return (await (await this.refreshBtn()).getProperty<boolean>('disabled')) ?? false;
  }
}
