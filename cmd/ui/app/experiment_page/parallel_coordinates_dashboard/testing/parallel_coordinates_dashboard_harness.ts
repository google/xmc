// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

import { ComponentHarness } from '@angular/cdk/testing';
import { MatRowHarness, MatTableHarness } from '@angular/material/table/testing';

import { ErrorBannerHarness } from 'app/common/components/error_banner/error_banner_harness';
import { LoadingBarHarness } from 'app/common/components/loading_bar/testing/loading_bar_harness';
import { WorkUnitsTableHarness } from 'app/experiment_page/work_units_table/testing/work_units_table_harness';

/** Harness for interacting with <xmc-parallel-coordinates-dashboard> in tests. */
export class ParallelCoordinatesDashboardHarness extends ComponentHarness {
  static hostSelector =
    'xmc-parallel-coordinates-dashboard, [data-component-selector="xmc-parallel-coordinates-dashboard"]';

  private readonly _loadingBar = this.locatorForOptional(LoadingBarHarness);
  private readonly _errorBanner = this.locatorForOptional(ErrorBannerHarness);
  private readonly _disabledNotice = this.locatorForOptional(
    '[data-testid="study-dashboard-disabled-notice"]',
  );
  private readonly _canvas = this.locatorForOptional('[data-testid="parallel-coordinates-canvas"]');
  private readonly _table = this.locatorForOptional(
    MatTableHarness.with({ selector: '.trajectories-table' }),
  );
  private readonly _workUnitsTable = this.locatorForOptional(WorkUnitsTableHarness);

  async hasLoadingBar(): Promise<boolean> {
    return !!(await this._loadingBar());
  }

  async hasCanvas(): Promise<boolean> {
    return !!(await this._canvas());
  }

  async getDisabledNoticeText(): Promise<string | null> {
    const el = await this._disabledNotice();
    return el ? (await el.text()).trim() : null;
  }

  async getErrorBanner(): Promise<ErrorBannerHarness | null> {
    return this._errorBanner();
  }

  async hasWorkUnitsTableFallback(): Promise<boolean> {
    return !!(await this._workUnitsTable());
  }

  async getRows(): Promise<MatRowHarness[]> {
    const table = await this._table();
    return table ? table.getRows() : [];
  }

  async getCellText(rowIndex: number, columnName: string): Promise<string | null> {
    const rows = await this.getRows();
    const row = rows[rowIndex];
    if (!row) return null;
    const cells = await row.getCells({ columnName });
    return cells[0] ? (await cells[0].getText()).trim() : null;
  }

  async getWidLinkHref(rowIndex: number): Promise<string | null> {
    const rows = await this.getRows();
    const row = rows[rowIndex];
    if (!row) return null;
    const cells = await row.getCells({ columnName: 'wid' });
    if (!cells[0]) return null;
    const link = await (await cells[0].host()).getAttribute('href');
    if (link) return link;
    const anchor = await this.locatorForOptional(
      `[data-testid="trajectory-row"]:nth-of-type(${rowIndex + 1}) .work-unit-link`,
    )();
    return anchor ? anchor.getAttribute('href') : null;
  }
}
