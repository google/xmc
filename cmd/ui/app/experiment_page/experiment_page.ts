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
import { CommonModule } from '@angular/common';
import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  inject,
  signal,
  viewChild,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { MatButtonModule } from '@angular/material/button';
import { MatCardModule } from '@angular/material/card';
import { MatChipsModule } from '@angular/material/chips';
import { MatDividerModule } from '@angular/material/divider';
import { MatIconModule } from '@angular/material/icon';
import { MatTabsModule } from '@angular/material/tabs';
import { MatTooltipModule } from '@angular/material/tooltip';
import { ActivatedRoute, Router } from '@angular/router';
import { BehaviorSubject, defer, EMPTY, Observable } from 'rxjs';
import {
  catchError,
  distinctUntilChanged,
  filter,
  finalize,
  map,
  shareReplay,
  startWith,
  switchMap,
  tap,
  withLatestFrom,
} from 'rxjs/operators';

import { ArtifactsList } from 'app/common/components/artifacts_list/artifacts_list';
import {
  AutoReloadService,
  ReloaderControl,
} from 'app/common/components/autoreloader/autoreloader_service';
import { ConfirmDialogService } from 'app/common/components/confirmation_dialog/confirmation_dialog_service';
import { LoadingBar } from 'app/common/components/loading_bar/loading_bar';
import { PriorityChip } from 'app/common/components/priority_chip/priority_chip';
import { StatusChip, StatusOption } from 'app/common/components/status_chip/status_chip';
import { StatusMessage } from 'app/common/components/status_message/status_message';
import { StatusMessagesList } from 'app/common/components/status_messages_list/status_messages_list';
import { Tag } from 'app/common/components/tag/tag';
import { UrlsWidget } from 'app/common/components/urls_widget/urls_widget';
import { WorkUnitsStatusBar } from 'app/common/components/work_units_status_bar/work_units_status_bar';
import { XidBadge } from 'app/common/components/xid_badge/xid_badge';
import { ProcessedUrl, processUrls } from 'app/common/url/url_processor';
import { Experiment } from 'app/protos/experiment_state_server';
import { ExperimentService } from 'app/service/experiment_service';
import { SnackbarService } from 'app/service/snackbar_service';
import { WorkUnitsService } from 'app/service/work_units_service';
import { EditExperimentFormData } from 'app/side_panel/contents/edit_experiment_form/edit_experiment_form';
import { SidePanelService } from 'app/side_panel/side_panel_service';

import { ParallelCoordinatesDashboard } from './parallel_coordinates_dashboard/parallel_coordinates_dashboard';
import { StudyAlgorithmScorecard } from './study_scorecards/study_algorithm_scorecard';
import { StudyBestTrialScorecard } from './study_scorecards/study_best_trial_scorecard';
import { StudyBudgetScorecard } from './study_scorecards/study_budget_scorecard';
import { StudyConfigSummary } from './study_scorecards/study_config_summary';
import { StudySearchSpaceScorecard } from './study_scorecards/study_search_space_scorecard';
import { WorkUnitsTable } from './work_units_table/work_units_table';

const STOP_COPY = {
  standard: [
    'stop experiment',
    'Stop Experiment',
    'Are you sure you want to stop all of the work units in this experiment?',
    'Stopping experiment.',
  ],
  study: [
    'stop current trials',
    'Stop Current Trials',
    'This stops the current trials, does not cancel the study, and the study may launch more trials until its budget is used. Continue?',
    'Stopping current trials.',
  ],
} as const;

const EXPERIMENT_TABS = ['work-units', 'artifacts', 'status-history'] as const;

/**
 * Display details for a single experiment.
 */
@Component({
  selector: 'xmc-experiment-page',
  standalone: true,
  imports: [
    CommonModule,
    MatCardModule,
    MatButtonModule,
    MatTabsModule,
    MatIconModule,
    MatChipsModule,
    MatDividerModule,
    LoadingBar,
    ParallelCoordinatesDashboard,
    StudyAlgorithmScorecard,
    StudyBestTrialScorecard,
    StudyBudgetScorecard,
    StudyConfigSummary,
    StudySearchSpaceScorecard,
    WorkUnitsTable,
    PriorityChip,
    ArtifactsList,
    Tag,
    XidBadge,
    StatusChip,
    StatusMessage,
    WorkUnitsStatusBar,
    MatTooltipModule,
    UrlsWidget,
    StatusMessagesList,
  ],
  templateUrl: './experiment_page.ng.html',
  styleUrl: './experiment_page.scss',
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class ExperimentPage {
  readonly workUnitsTable = viewChild(WorkUnitsTable);
  readonly parallelCoordinatesDashboard = viewChild(ParallelCoordinatesDashboard);
  protected xid$: Observable<string>;
  protected experiment$: Observable<Experiment | null>;
  protected isExperimentLoading$ = new BehaviorSubject<boolean>(false);
  protected urls$: Observable<ProcessedUrl[]>;
  protected readonly StatusOption = StatusOption;
  private readonly refreshTrigger = new BehaviorSubject<void>(undefined);
  protected isEditing$ = new BehaviorSubject<boolean>(false);
  protected isStopping$ = new BehaviorSubject<boolean>(false);
  protected isRestarting$ = new BehaviorSubject<boolean>(false);
  protected readonly selectedTabIndex = signal<number>(0);

  private readonly route = inject(ActivatedRoute);
  private readonly router = inject(Router);
  private readonly experimentService = inject(ExperimentService);
  private readonly workUnitsService = inject(WorkUnitsService);
  private readonly snackbarService = inject(SnackbarService);
  private readonly confirmDialogService = inject(ConfirmDialogService);
  private readonly sidePanelService = inject(SidePanelService);
  private readonly autoReloadService = inject(AutoReloadService);
  private readonly reloader: ReloaderControl = this.autoReloadService.createReloader({
    emitOnStart: false,
  });
  private readonly destroyRef = inject(DestroyRef);

  constructor() {
    this.xid$ = this.route.paramMap.pipe(
      map((params) => params.get('xid')!),
      distinctUntilChanged(),
    );
    this.experiment$ = this.initExperimentStream();
    this.urls$ = this.initUrlsStream();

    this.route.queryParamMap?.pipe(takeUntilDestroyed(this.destroyRef)).subscribe((params) => {
      const tab = params.get('tab');
      const idx = tab ? EXPERIMENT_TABS.indexOf(tab as (typeof EXPERIMENT_TABS)[number]) : 0;
      if (idx >= 0) this.selectedTabIndex.set(idx);
    });

    this.reloader.reloader$
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(() => this.refresh());
    this.reloader.start();
    this.destroyRef.onDestroy(() => this.reloader.stop());
  }

  protected onTabIndexChange(index: number): void {
    this.selectedTabIndex.set(index);
    const tab = EXPERIMENT_TABS[index];
    const currentTab = this.route.snapshot?.queryParamMap?.get('tab') ?? null;
    if (
      !tab ||
      !this.route.snapshot ||
      currentTab === tab ||
      (!currentTab && tab === 'work-units')
    ) {
      return;
    }
    const opts = {
      relativeTo: this.route,
      queryParams: { tab },
      queryParamsHandling: 'merge' as const,
      replaceUrl: true,
    };
    void this.router.navigate([], opts);
  }

  refresh() {
    this.refreshTrigger.next();
    this.workUnitsTable()?.refresh();
    this.parallelCoordinatesDashboard()?.refresh();
  }

  stopExperiment(experiment?: Experiment | null) {
    const [op, title, msg, ok] = this.isStudyExperiment(experiment)
      ? STOP_COPY.study
      : STOP_COPY.standard;
    this.executeBatchOperation(
      op,
      title,
      msg,
      this.isStopping$,
      (xid) => this.workUnitsService.batchStopWorkUnits(xid),
      ok,
    );
  }

  restartExperiment() {
    this.executeBatchOperation(
      /* operationName= */ 'restart experiment',
      /* confirmTitle= */ 'Restart Experiment',
      /* confirmMessage= */ 'Are you sure you want to restart all of the work units in this experiment?',
      /* loadingSubject$= */ this.isRestarting$,
      /* batchAction= */ (xid) => this.workUnitsService.batchRestartWorkUnits(xid),
      /* successMessage= */ 'Restarting experiment.',
    );
  }

  editExperiment(xid: string) {
    this.sidePanelService.openSidePanel(
      new EditExperimentFormData(
        xid,
        () => this.refresh(),
        () => this.isEditing$.next(true),
        () => this.isEditing$.next(false),
      ),
    );
  }

  getStatusChip(experiment: Experiment): StatusOption {
    if (experiment?.status?.activeState === 'ACTIVE') {
      return StatusOption.RUNNING;
    } else {
      return StatusOption.NOT_RUNNING;
    }
  }

  isStudyExperiment(experiment: Experiment | null | undefined): boolean {
    return experiment?.experimentType === 'STUDY';
  }

  isExperimentStoppable(experiment: Experiment | null | undefined): boolean {
    return experiment?.status?.activeState === 'ACTIVE';
  }

  private initExperimentStream(): Observable<Experiment | null> {
    let latestRequestId = 0;
    return this.xid$.pipe(
      switchMap((xid) => {
        ++latestRequestId;
        return this.refreshTrigger.pipe(
          switchMap(() => {
            const requestId = ++latestRequestId;
            return defer(() => {
              this.isExperimentLoading$.next(true);
              return this.experimentService.getExperiment(xid);
            }).pipe(
              catchError((error) => {
                this.snackbarService.open(`Failed to fetch experiment: ${error.message || error}`);
                return EMPTY;
              }),
              finalize(() => {
                if (requestId === latestRequestId) {
                  this.isExperimentLoading$.next(false);
                }
              }),
            );
          }),
          startWith(null),
        );
      }),
      shareReplay({ bufferSize: 1, refCount: true }),
    );
  }

  private initUrlsStream(): Observable<ProcessedUrl[]> {
    return this.experiment$.pipe(
      map((experiment) => (experiment ? processUrls(experiment.urls ?? [], experiment) : [])),
    );
  }

  private executeBatchOperation(
    operationName: string,
    confirmTitle: string,
    confirmMessage: string,
    loadingSubject$: BehaviorSubject<boolean>,
    batchAction: (xid: string) => Observable<unknown>,
    successMessage: string,
  ) {
    this.confirmDialogService
      .open({
        title: confirmTitle,
        message: confirmMessage,
      })
      .pipe(
        takeUntilDestroyed(this.destroyRef),
        filter((confirm) => confirm),
        tap(() => {
          loadingSubject$.next(true);
        }),
        withLatestFrom(this.xid$),
        switchMap(([_, xid]) => {
          return batchAction(xid).pipe(
            finalize(() => {
              loadingSubject$.next(false);
            }),
          );
        }),
      )
      .subscribe(this.getBatchObserver(operationName, successMessage));
  }

  private getBatchObserver(operationName: string, successMessage: string) {
    return {
      error: (error: unknown) => {
        this.snackbarService.open(`Failed to ${operationName}, error: ${error}`);
      },
      next: () => {
        this.snackbarService.open(successMessage);
        this.refresh();
      },
    };
  }
}
