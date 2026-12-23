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
import { ComponentHarness } from '@angular/cdk/testing';
import { MatButtonHarness } from '@angular/material/button/testing';
import { MatTabGroupHarness } from '@angular/material/tabs/testing';

import { LoadingBarHarness } from 'app/common/components/loading_bar/testing/loading_bar_harness';
import { ParallelCoordinatesDashboardHarness } from 'app/experiment_page/parallel_coordinates_dashboard/testing/parallel_coordinates_dashboard_harness';
import { WorkUnitsTableHarness } from 'app/experiment_page/work_units_table/testing/work_units_table_harness';

/** Harness for interacting with <xmc-experiment-page> in tests. */
export class ExperimentPageHarness extends ComponentHarness {
  static hostSelector = 'xmc-experiment-page, [data-component-selector="xmc-experiment-page"]';

  private readonly _loadingBar = this.locatorForOptional(LoadingBarHarness);
  private readonly _title = this.locatorForOptional('.experiment-title');
  private readonly _stopButton = this.locatorForOptional(
    MatButtonHarness.with({ text: /Stop Experiment/ }),
  );
  private readonly _restartButton = this.locatorFor(
    MatButtonHarness.with({ text: /Restart Experiment/ }),
  );
  private readonly _editButton = this.locatorFor(
    MatButtonHarness.with({ text: /Edit Experiment/ }),
  );
  private readonly _tabGroup = this.locatorFor(MatTabGroupHarness);
  private readonly _parallelDashboard = this.locatorForOptional(
    ParallelCoordinatesDashboardHarness,
  );
  private readonly _workUnitsTable = this.locatorForOptional(WorkUnitsTableHarness);

  async hasLoadingBar(): Promise<boolean> {
    return !!(await this._loadingBar());
  }

  async isLoading(): Promise<boolean> {
    const loadingBar = await this._loadingBar();
    if (!loadingBar) return false;
    return !(await loadingBar.isRefreshing());
  }

  async isRefreshing(): Promise<boolean> {
    const loadingBar = await this._loadingBar();
    if (!loadingBar) return false;
    return loadingBar.isRefreshing();
  }

  async hasTitle(): Promise<boolean> {
    return !!(await this._title());
  }

  async clickStopExperiment(): Promise<void> {
    const button = await this._stopButton();
    if (!button) {
      throw new Error('Stop Experiment button not found.');
    }
    await button.click();
  }

  async clickRestartExperiment(): Promise<void> {
    const button = await this._restartButton();
    await button.click();
  }

  async clickEditExperiment(): Promise<void> {
    const button = await this._editButton();
    await button.click();
  }

  async hasStatusHistoryTab(): Promise<boolean> {
    const tabGroup = await this._tabGroup();
    const tabs = await tabGroup.getTabs({ label: 'Status History' });
    return tabs.length > 0;
  }

  async hasParallelCoordinatesDashboard(): Promise<boolean> {
    return !!(await this._parallelDashboard());
  }

  async hasWorkUnitsTable(): Promise<boolean> {
    return !!(await this._workUnitsTable());
  }
}
