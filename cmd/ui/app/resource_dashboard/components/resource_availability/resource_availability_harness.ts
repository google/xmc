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

import { ComponentHarness, TestElement } from '@angular/cdk/testing';

import { ErrorBannerHarness } from 'app/common/components/error_banner/error_banner_harness';

import { AvailabilitySortColumn } from './resource_availability';

/** Test harness for a single per-accelerator KPI summary card. */
export class AcceleratorCardHarness extends ComponentHarness {
  static hostSelector = '[data-testid="accelerator-card"]';

  private readonly titleEl = this.locatorFor('[data-testid="card-title"]');
  private readonly queuesEl = this.locatorFor('[data-testid="card-queues"]');
  private readonly allocatedEl = this.locatorFor('[data-testid="kpi-allocated"]');
  private readonly freeEl = this.locatorFor('[data-testid="kpi-free"]');
  private readonly totalEl = this.locatorFor('[data-testid="kpi-total"]');

  async getTitle(): Promise<string> {
    return this.getTrimmedText(this.titleEl);
  }

  async getQueuesText(): Promise<string> {
    return this.getTrimmedText(this.queuesEl);
  }

  async getAllocatedText(): Promise<string> {
    return this.getTrimmedText(this.allocatedEl);
  }

  async getFreeText(): Promise<string> {
    return this.getTrimmedText(this.freeEl);
  }

  async getTotalText(): Promise<string> {
    return this.getTrimmedText(this.totalEl);
  }

  async click(): Promise<void> {
    await (await this.host()).click();
  }

  async isSelected(): Promise<boolean> {
    return (await (await this.host()).getAttribute('aria-pressed')) === 'true';
  }

  async hasAvailableAccent(): Promise<boolean> {
    return (await this.host()).hasClass('kpi-card-available');
  }

  private async getTrimmedText(locator: () => Promise<TestElement>): Promise<string> {
    return (await (await locator()).text()).trim();
  }
}

/** Test harness for a single row in the accelerator quota & availability table. */
export class AvailabilityRowHarness extends ComponentHarness {
  static hostSelector = '[data-testid="availability-row"]';

  private readonly cells = this.locatorForAll('td');
  private readonly viewJobsBtn = this.locatorFor('[data-testid="view-queue-jobs-btn"]');
  private readonly allocatedBarFill = this.locatorFor('.allocated-bar-fill');

  /** Clicks the row's "View jobs & users" navigation action. */
  async clickViewJobs(): Promise<void> {
    await (await this.viewJobsBtn()).click();
  }

  /** Returns the trimmed text of all cells in the row. */
  async getCellTexts(): Promise<string[]> {
    const cellEls = await this.cells();
    return Promise.all(cellEls.map(async (cell) => (await cell.text()).trim()));
  }

  /** Returns the title attribute of each cell in the row. */
  async getCellTitles(): Promise<Array<string | null>> {
    const cellEls = await this.cells();
    return Promise.all(cellEls.map((cell) => cell.getAttribute('title')));
  }

  /** Returns the inline width percentage of the allocated progress bar fill. */
  async getAllocatedBarWidth(): Promise<string | null> {
    const style = await (await this.allocatedBarFill()).getAttribute('style');
    return style?.match(/width:\s*([^;]+)/)?.[1]?.trim() ?? null;
  }
}

const CLEAR_FILTER_BTN_SELECTOR = '[data-testid="clear-accelerator-filter-btn"]';

/** Test harness for ResourceAvailabilityComponent. */
export class ResourceAvailabilityHarness extends ComponentHarness {
  static hostSelector = 'xmc-rod-resource-availability';

  private readonly loadingEl = this.locatorForOptional('[data-testid="availability-loading"]');
  private readonly emptyEl = this.locatorForOptional('[data-testid="availability-empty"]');
  private readonly contentEl = this.locatorForOptional('[data-testid="availability-content"]');
  private readonly noMatchesEl = this.locatorForOptional('[data-testid="availability-no-matches"]');
  private readonly errorBanner = this.locatorForOptional(ErrorBannerHarness);
  private readonly lastUpdatedEl = this.locatorForOptional(
    '[data-testid="availability-last-updated"]',
  );
  private readonly refreshBtn = this.locatorFor('[data-testid="availability-refresh-btn"]');
  private readonly filterInput = this.locatorFor('[data-testid="availability-filter-input"]');
  private readonly resetFiltersBtn = this.locatorFor(
    '[data-testid="availability-reset-filters-btn"]',
  );
  private readonly optionalClearFilterBtn = this.locatorForOptional(CLEAR_FILTER_BTN_SELECTOR);
  private readonly clearFilterBtn = this.locatorFor(CLEAR_FILTER_BTN_SELECTOR);
  private readonly headerCells = this.locatorForAll('thead th');
  private readonly cards = this.locatorForAll(AcceleratorCardHarness);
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

  async hasNoMatches(): Promise<boolean> {
    return (await this.noMatchesEl()) !== null;
  }

  async getErrorText(): Promise<string | null> {
    const banner = await this.errorBanner();
    return banner ? banner.getMessage() : null;
  }

  async getLastUpdatedText(): Promise<string | null> {
    return this.getOptionalText(this.lastUpdatedEl);
  }

  private async getOptionalText(
    locator: () => Promise<TestElement | null>,
  ): Promise<string | null> {
    const el = await locator();
    return el ? (await el.text()).trim() : null;
  }

  async getAcceleratorCards(): Promise<AcceleratorCardHarness[]> {
    return this.cards();
  }

  async getTableRows(): Promise<AvailabilityRowHarness[]> {
    return this.rows();
  }

  async clickRefresh(): Promise<void> {
    await (await this.refreshBtn()).click();
  }

  async clickRetry(): Promise<void> {
    const banner = await this.errorBanner();
    if (!banner) {
      throw new Error('Error banner not found on ResourceAvailabilityComponent');
    }
    await banner.clickRetry();
  }

  async isRefreshDisabled(): Promise<boolean> {
    return (await (await this.refreshBtn()).getProperty<boolean>('disabled')) ?? false;
  }

  async clickSortColumn(column: AvailabilitySortColumn): Promise<void> {
    const btn = await this.locatorFor(`[data-testid="sort-col-${column}"]`)();
    await btn.click();
  }

  async getHeaderAriaSorts(): Promise<Array<string | null>> {
    const headers = await this.headerCells();
    return Promise.all(headers.map((header) => header.getAttribute('aria-sort')));
  }

  async setFilterQuery(value: string): Promise<void> {
    const input = await this.filterInput();
    await input.clear();
    if (value) {
      await input.sendKeys(value);
    }
    await input.dispatchEvent('input');
  }

  async clickResetFilters(): Promise<void> {
    await (await this.resetFiltersBtn()).click();
  }

  async hasClearFilterButton(): Promise<boolean> {
    return (await this.optionalClearFilterBtn()) !== null;
  }

  async clickClearFilter(): Promise<void> {
    await (await this.clearFilterBtn()).click();
  }
}
