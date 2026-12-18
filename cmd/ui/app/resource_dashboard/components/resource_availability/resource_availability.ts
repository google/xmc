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

import { DecimalPipe } from '@angular/common';
import {
  ChangeDetectionStrategy,
  Component,
  computed,
  DestroyRef,
  inject,
  linkedSignal,
  OnDestroy,
  OnInit,
  output,
  signal,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { MatButtonModule } from '@angular/material/button';
import { MatIconModule } from '@angular/material/icon';
import { MatTooltipModule } from '@angular/material/tooltip';
import { catchError, EMPTY, Subject, switchMap } from 'rxjs';

import { AutoReloadService } from 'app/common/components/autoreloader/autoreloader_service';
import { ErrorBannerComponent } from 'app/common/components/error_banner/error_banner';
import { QueueOverview, QueueResourceCapacity } from 'app/protos/rod';
import { ROD_TERM_TOOLTIPS } from 'app/resource_dashboard/constants/rod_tooltips';
import { CompactNumberPipe } from 'app/resource_dashboard/pipes/resource_dashboard_pipes';
import { ResourceService } from 'app/service/resource_service';

import {
  buildHeadroomDisplay,
  formatAcceleratorDisplay,
  HeadroomDisplay,
} from './availability_formatting';

/** Flattened accelerator quota & availability row for a single (Accelerator Type, Queue) pair. */
export interface AcceleratorQuotaRow extends HeadroomDisplay {
  resourceType: string;
  displayTitle: string;
  displaySubtitle: string;
  queueName: string;
  allocated: number;
  allocatedPercent: number;
  freeCapacity: number;
  totalCapacity: number;
  freeCapacityWithBorrowing: number;
}

/** Aggregated Kueue quota & availability metrics for a single accelerator type. */
export interface AcceleratorCardSummary {
  resourceType: string;
  cardHeader: string;
  allocated: number;
  freeCapacity: number;
  totalCapacity: number;
  queueCount: number;
}

/** Sortable columns in the accelerator quota & availability table. */
export type AvailabilitySortColumn =
  | 'resourceType'
  | 'queueName'
  | 'allocated'
  | 'freeCapacity'
  | 'totalCapacity'
  | 'freeCapacityWithBorrowing';

/** Sort direction for table columns. */
export type SortDirection = 'asc' | 'desc';

const TABLE_COLUMNS: readonly {
  readonly key: AvailabilitySortColumn;
  readonly label: string;
  readonly numeric: boolean;
  readonly tooltip?: string;
}[] = [
  { key: 'resourceType', label: 'Accelerator', numeric: false },
  { key: 'queueName', label: 'Queue', numeric: false },
  { key: 'allocated', label: 'Allocated', numeric: true },
  {
    key: 'freeCapacity',
    label: 'Free Nominal Quota',
    numeric: true,
    tooltip: ROD_TERM_TOOLTIPS.freeNominalQuota,
  },
  {
    key: 'totalCapacity',
    label: 'Total Nominal Quota',
    numeric: true,
    tooltip: ROD_TERM_TOOLTIPS.totalNominalQuota,
  },
  {
    key: 'freeCapacityWithBorrowing',
    label: 'Headroom w/ Cohort Borrowing',
    numeric: true,
    tooltip: ROD_TERM_TOOLTIPS.headroomWithCohortBorrowing,
  },
];

const NUMERIC_SORT_COLUMNS = new Set(TABLE_COLUMNS.filter((c) => c.numeric).map((c) => c.key));
const NON_ACCELERATOR_RESOURCES = new Set(['cpu', 'memory']);
const TIME_FORMATTER = new Intl.DateTimeFormat('en-GB', {
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hourCycle: 'h23',
});

function isAcceleratorResource(resourceType: string | undefined): resourceType is string {
  const normalized = resourceType?.trim();
  return Boolean(normalized) && !NON_ACCELERATOR_RESOURCES.has(normalized!.toLowerCase());
}

function toQuotaRow(queueName: string, cap: QueueResourceCapacity): AcceleratorQuotaRow {
  const resourceType = cap.resourceType!.trim();
  const display = formatAcceleratorDisplay(resourceType);
  const totalCapacity = cap.totalCapacity ?? 0;
  const freeCapacity = cap.freeCapacity ?? 0;
  const allocated = Math.max(0, totalCapacity - freeCapacity);
  const headroom = Math.max(0, cap.freeCapacityWithBorrowing ?? freeCapacity);
  return {
    resourceType,
    displayTitle: display.title,
    displaySubtitle: display.subtitle,
    queueName,
    allocated,
    allocatedPercent:
      totalCapacity > 0 ? Math.min(100, Math.round((allocated / totalCapacity) * 100)) : 0,
    freeCapacity,
    totalCapacity,
    freeCapacityWithBorrowing: headroom,
    ...buildHeadroomDisplay(cap, freeCapacity, headroom, display.unitPlural),
  };
}

function compareQuotaRows(
  a: AcceleratorQuotaRow,
  b: AcceleratorQuotaRow,
  column: AvailabilitySortColumn,
  direction: SortDirection,
): number {
  const primary =
    column === 'resourceType' || column === 'queueName'
      ? a[column].localeCompare(b[column])
      : a[column] - b[column];
  if (primary !== 0) {
    return direction === 'asc' ? primary : -primary;
  }
  return a.resourceType.localeCompare(b.resourceType) || a.queueName.localeCompare(b.queueName);
}

/**
 * Displays Kueue ClusterQueue accelerator quota and availability grouped by
 * accelerator type and queue.
 */
@Component({
  selector: 'xmc-rod-resource-availability',
  standalone: true,
  imports: [
    CompactNumberPipe,
    DecimalPipe,
    ErrorBannerComponent,
    MatButtonModule,
    MatIconModule,
    MatTooltipModule,
  ],
  templateUrl: './resource_availability.ng.html',
  styleUrl: './resource_availability.scss',
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class ResourceAvailabilityComponent implements OnInit, OnDestroy {
  private readonly resourceService = inject(ResourceService);
  private readonly destroyRef = inject(DestroyRef);
  private readonly reloadTrigger$ = new Subject<void>();
  private readonly reloader = inject(AutoReloadService).createReloader({ emitOnStart: false });

  readonly selectQueue = output<string>();

  protected readonly loading = signal(true);
  protected readonly queues = signal<QueueOverview[]>([]);
  protected readonly sortColumn = signal<AvailabilitySortColumn>('resourceType');
  protected readonly sortDirection = signal<SortDirection>('asc');
  protected readonly filterQuery = signal('');
  protected readonly lastUpdatedText = signal<string | null>(null);
  protected readonly errorMessage = signal<string | null>(null);

  protected readonly columnHeaders = computed(() => {
    const activeCol = this.sortColumn();
    const dir = this.sortDirection();
    return TABLE_COLUMNS.map((col) => {
      const isActive = col.key === activeCol;
      return {
        ...col,
        isActive,
        ariaSort: !isActive ? 'none' : dir === 'asc' ? 'ascending' : 'descending',
        sortIcon: !isActive ? 'unfold_more' : dir === 'asc' ? 'arrow_upward' : 'arrow_downward',
      };
    });
  });

  protected readonly rows = computed<AcceleratorQuotaRow[]>(() => {
    const items: AcceleratorQuotaRow[] = [];
    for (const queue of this.queues()) {
      const queueName = queue.queueName?.trim() || '—';
      for (const cap of queue.queueCapacity ?? []) {
        if (isAcceleratorResource(cap.resourceType)) {
          items.push(toQuotaRow(queueName, cap));
        }
      }
    }
    return items;
  });

  protected readonly acceleratorCards = computed<AcceleratorCardSummary[]>(() => {
    const byType = new Map<string, AcceleratorCardSummary>();
    for (const row of this.rows()) {
      const card = byType.get(row.resourceType) ?? {
        resourceType: row.resourceType,
        cardHeader: formatAcceleratorDisplay(row.resourceType).cardHeader,
        allocated: 0,
        freeCapacity: 0,
        totalCapacity: 0,
        queueCount: 0,
      };
      card.allocated += row.allocated;
      card.freeCapacity += row.freeCapacity;
      card.totalCapacity += row.totalCapacity;
      card.queueCount += 1;
      byType.set(row.resourceType, card);
    }
    return Array.from(byType.values()).sort(
      (a, b) =>
        Number(b.freeCapacity > 0) - Number(a.freeCapacity > 0) ||
        b.totalCapacity - a.totalCapacity ||
        a.resourceType.localeCompare(b.resourceType),
    );
  });

  protected readonly stateMessage = computed(() => {
    if (this.rows().length > 0) return null;
    if (this.loading()) {
      return {
        testId: 'availability-loading',
        text: 'Loading accelerator quota and availability...',
      };
    }
    return this.errorMessage()
      ? null
      : {
          testId: 'availability-empty',
          text: 'No accelerator resources found across ClusterQueues.',
        };
  });

  protected readonly selectedAccelerator = linkedSignal<AcceleratorCardSummary[], string | null>({
    source: this.acceleratorCards,
    computation: (cards, previous) => {
      const current = previous?.value ?? null;
      return current !== null && cards.some((card) => card.resourceType === current)
        ? current
        : null;
    },
  });

  protected readonly displayedRows = computed<AcceleratorQuotaRow[]>(() => {
    const selected = this.selectedAccelerator();
    const query = this.filterQuery().trim().toLowerCase();
    const col = this.sortColumn();
    const dir = this.sortDirection();
    return this.rows()
      .filter((row) => {
        const matchesAccelerator = selected === null || row.resourceType === selected;
        const matchesQuery =
          !query ||
          row.resourceType.toLowerCase().includes(query) ||
          row.displayTitle.toLowerCase().includes(query) ||
          row.queueName.toLowerCase().includes(query);
        return matchesAccelerator && matchesQuery;
      })
      .sort((a, b) => compareQuotaRows(a, b, col, dir));
  });

  ngOnInit(): void {
    this.reloadTrigger$
      .pipe(
        switchMap(() =>
          this.resourceService.getClusterQueues(true).pipe(
            catchError(() => {
              this.errorMessage.set('Failed to load resource availability.');
              this.loading.set(false);
              return EMPTY;
            }),
          ),
        ),
        takeUntilDestroyed(this.destroyRef),
      )
      .subscribe((res) => {
        this.queues.set(res.queues ?? []);
        this.lastUpdatedText.set(`Updated ${TIME_FORMATTER.format(new Date())}`);
        this.loading.set(false);
      });
    this.reloader.reloader$
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(() => this.loadAvailability());
    this.reloader.start();
    this.loadAvailability();
  }

  ngOnDestroy(): void {
    this.reloader.stop();
  }

  protected toggleSort(column: AvailabilitySortColumn): void {
    if (this.sortColumn() === column) {
      this.sortDirection.update((dir) => (dir === 'asc' ? 'desc' : 'asc'));
      return;
    }
    this.sortColumn.set(column);
    this.sortDirection.set(NUMERIC_SORT_COLUMNS.has(column) ? 'desc' : 'asc');
  }
  protected resetFilters(): void {
    this.filterQuery.set('');
    this.selectedAccelerator.set(null);
  }

  /** Toggles table filtering for the given accelerator resource type. */
  protected toggleAcceleratorFilter(resourceType: string): void {
    this.selectedAccelerator.update((current) => (current === resourceType ? null : resourceType));
  }

  /** Triggers a cluster queue capacity refresh, cancelling any prior in-flight request. */
  protected loadAvailability(): void {
    this.loading.set(true);
    this.errorMessage.set(null);
    this.reloadTrigger$.next();
  }
}
