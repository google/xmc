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

import {
  ChangeDetectionStrategy,
  Component,
  computed,
  effect,
  inject,
  OnDestroy,
  OnInit,
  signal,
} from '@angular/core';
import { toSignal } from '@angular/core/rxjs-interop';
import { MatButtonModule } from '@angular/material/button';
import { MatIconModule } from '@angular/material/icon';
import { ActivatedRoute } from '@angular/router';
import { catchError, EMPTY, Subject, Subscription, switchMap } from 'rxjs';

import { ClusterQueueSecondaryMetrics, QueueOverview, QueueResourceCapacity } from 'app/protos/rod';
import { FeatureFlagService } from 'app/service/feature_flag_service';
import { ResourceService } from 'app/service/resource_service';
import { QueueJobsTable } from 'app/side_panel/contents/queue_jobs_table/queue_jobs_table';

import {
  AutoReloadService,
  ReloaderControl,
} from '../common/components/autoreloader/autoreloader_service';
import { QueueListComponent } from './components/queue_list/queue_list';
import {
  DEFAULT_SPLIT_RATIO_PERCENT,
  ResizeDividerComponent,
} from './components/resize_divider/resize_divider';
import {
  AvailabilityQueueSelection,
  ResourceAvailabilityComponent,
} from './components/resource_availability/resource_availability';
import {
  ResourceRequirementQuery,
  ResourceRequirementRow,
  SmartResourceFinderComponent,
} from './components/smart_resource_finder/smart_resource_finder';
import {
  DashboardTab,
  SubnavTabsComponent,
  TAB_RESOURCE_AVAILABILITY,
  TAB_SMART_FINDER,
} from './components/subnav_tabs/subnav_tabs';
import {
  readJobsFullWidthPreference,
  writeJobsFullWidthPreference,
} from './jobs_layout_preference';
import { expandResourceTypesWithParents, matchesResourceFilter } from './resource_filter';
import { mapPeriodToRangePreset } from './resource_velocity';

/**
 * Resource Observability Dashboard (ROD) primary layout container component.
 * Thin container orchestrating tab selection and cluster queue state.
 */
@Component({
  selector: 'xmc-resource-dashboard',
  standalone: true,
  templateUrl: './resource_dashboard.ng.html',
  styleUrl: './resource_dashboard.scss',
  changeDetection: ChangeDetectionStrategy.OnPush,
  imports: [
    MatButtonModule,
    MatIconModule,
    SubnavTabsComponent,
    SmartResourceFinderComponent,
    QueueListComponent,
    ResizeDividerComponent,
    QueueJobsTable,
    ResourceAvailabilityComponent,
  ],
})
export class ResourceDashboard implements OnInit, OnDestroy {
  private readonly autoReloadService = inject(AutoReloadService);
  private readonly featureFlagService = inject(FeatureFlagService);
  private readonly route = inject(ActivatedRoute);
  private readonly resourceService = inject(ResourceService);

  private readonly clusterQueuesResponse = toSignal(this.resourceService.getClusterQueues());
  protected readonly queues = computed<QueueOverview[]>(
    () => this.clusterQueuesResponse()?.queues ?? [],
  );
  protected readonly isLoading = signal<boolean>(false);
  protected readonly selectedQueue = signal<string>('gpu-cluster-queue');
  protected readonly activeTab = signal<DashboardTab>(TAB_SMART_FINDER);
  protected readonly velocityPeriod = signal<string>('1h');
  protected readonly activeQuery = signal<ResourceRequirementQuery | null>(null);
  protected readonly initialFinderResourceType = signal<string>('');
  protected readonly pinnedQueue = signal<string | null>(null);
  private skipNextPinClear = false;
  protected readonly secondaryDataMap = signal<Record<string, ClusterQueueSecondaryMetrics>>({});
  protected readonly isSecondaryLoading = signal<boolean>(true);
  protected readonly isJobsFullWidth = signal<boolean>(readJobsFullWidthPreference());
  protected readonly fullWidthToggleIcon = computed(() =>
    this.isJobsFullWidth() ? 'fullscreen_exit' : 'fullscreen',
  );
  protected readonly fullWidthToggleLabel = computed(() =>
    this.isJobsFullWidth() ? 'Exit full width' : 'View in full width',
  );

  protected readonly splitRatio = signal<number>(DEFAULT_SPLIT_RATIO_PERCENT);

  protected readonly leftPaneFlex = computed(() =>
    this.isJobsFullWidth() ? null : `1 1 ${this.splitRatio()}%`,
  );
  protected readonly rightPaneFlex = computed(() =>
    this.isJobsFullWidth() ? null : `1 1 ${100 - this.splitRatio()}%`,
  );

  protected readonly TAB_SMART_FINDER = TAB_SMART_FINDER;
  protected readonly TAB_RESOURCE_AVAILABILITY = TAB_RESOURCE_AVAILABILITY;
  protected readonly isResourceAvailabilityEnabled =
    this.featureFlagService.isRodResourceAvailabilityScreenEnabled;

  private readonly fetchTrigger$ = new Subject<void>();

  constructor() {
    this.setupSecondaryDataSubscription();

    effect(() => {
      const queues = this.queues();
      this.velocityPeriod();
      if (queues.length > 0) {
        this.fetchSecondaryData();
      }
    });
  }

  private setupSecondaryDataSubscription(): void {
    this.subscriptions.add(
      this.fetchTrigger$
        .pipe(
          switchMap(() => {
            const queueNames = this.queues()
              .map((q) => q.queueName)
              .filter((name): name is string => !!name);
            if (!queueNames.length) {
              this.isSecondaryLoading.set(false);
              return EMPTY;
            }
            this.isSecondaryLoading.set(true);
            return this.resourceService
              .getQueueSecondaryData(queueNames, mapPeriodToRangePreset(this.velocityPeriod()))
              .pipe(
                catchError(() => {
                  this.isSecondaryLoading.set(false);
                  return EMPTY;
                }),
              );
          }),
        )
        .subscribe((res) => {
          this.secondaryDataMap.set(res.queuePredictability ?? {});
          this.isSecondaryLoading.set(false);
        }),
    );
  }

  protected readonly availableResourceTypes = computed<string[]>(() => {
    const reportedTypes = this.queues()
      .flatMap((q) => q.queueCapacity ?? [])
      .map((cap) => cap.resourceType)
      .filter((type): type is string => Boolean(type));
    return expandResourceTypesWithParents(reportedTypes);
  });

  protected readonly activeResourceFilters = computed<string[]>(() => {
    const query = this.activeQuery();
    if (!query) return [];
    return [
      ...new Set(
        query.requirements
          .map((req) => req.resourceType?.trim())
          .filter((type): type is string => Boolean(type)),
      ),
    ];
  });

  protected readonly dominantResource = computed<string | null>(() => {
    const query = this.activeQuery();
    if (!query || !query.requirements || query.requirements.length === 0) {
      return null;
    }
    const first = query.requirements[0]?.resourceType?.trim();
    return first ? first : null;
  });

  protected readonly filteredQueues = computed<QueueOverview[]>(() => {
    const allQueues = this.queues();
    if (this.activeTab() !== TAB_SMART_FINDER) {
      return allQueues;
    }
    const query = this.activeQuery();
    if (!query || !query.requirements || query.requirements.length === 0) {
      return allQueues;
    }

    const pinned = this.pinnedQueue();
    return allQueues.filter((queue) => {
      if (pinned && queue.queueName === pinned) return true;
      const capacities = queue.queueCapacity ?? [];
      return query.requirements.every((row) => matchesRequirementRow(capacities, row));
    });
  });

  private readonly reloader: ReloaderControl = this.autoReloadService.createReloader({
    emitOnStart: false,
  });
  private readonly subscriptions = new Subscription();

  ngOnInit() {
    this.subscriptions.add(
      this.route.queryParams.subscribe((params) => {
        const queue = params['queue'];
        if (queue) {
          this.selectedQueue.set(queue);
        }
      }),
    );

    this.subscriptions.add(
      this.reloader.reloader$.subscribe(() => {
        this.fetchSecondaryData();
      }),
    );
    this.reloader.start();
  }

  protected fetchSecondaryData() {
    this.fetchTrigger$.next();
  }

  ngOnDestroy() {
    this.subscriptions.unsubscribe();
    this.reloader.stop();
  }

  protected onQueueSelect(queueName: string) {
    this.selectedQueue.set(queueName);
  }

  protected onAvailabilityQueueSelect(selection: AvailabilityQueueSelection) {
    this.activeQuery.set(null);
    this.initialFinderResourceType.set(selection.resourceType);
    this.selectedQueue.set(selection.queueName);
    this.pinnedQueue.set(selection.queueName);
    this.skipNextPinClear = true;
    this.activeTab.set(TAB_SMART_FINDER);
  }

  protected onTabChange(tab: DashboardTab) {
    if (tab === this.activeTab()) {
      return;
    }
    if (tab === TAB_RESOURCE_AVAILABILITY && !this.isResourceAvailabilityEnabled) {
      return;
    }
    if (tab === TAB_SMART_FINDER) {
      this.initialFinderResourceType.set('');
      this.pinnedQueue.set(null);
      this.skipNextPinClear = false;
    }
    this.activeTab.set(tab);
  }

  protected onFindMatchingQueues(query: ResourceRequirementQuery) {
    if (this.skipNextPinClear) {
      this.skipNextPinClear = false;
    } else {
      this.pinnedQueue.set(null);
    }
    this.activeQuery.set(query);
  }

  protected toggleJobsFullWidth(): void {
    const nextValue = !this.isJobsFullWidth();
    this.isJobsFullWidth.set(nextValue);
    writeJobsFullWidthPreference(nextValue);
  }
}

function matchesRequirementRow(
  capacities: QueueResourceCapacity[] | undefined,
  row: ResourceRequirementRow,
): boolean {
  if (!capacities) return false;
  const filter = (row.resourceType || '').trim();
  const reqAmount = row.amount;

  return capacities.some((cap) => {
    const free = cap.freeCapacity ?? 0;
    if (free < reqAmount) return false;
    if (!filter) return true;

    return matchesResourceFilter(cap.resourceType || '', filter);
  });
}
