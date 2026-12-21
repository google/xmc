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

import { ResourceType } from 'app/common/components/resource_chip/resource_chip';
import { QueueResourceCapacity } from 'app/protos/rod';
import {
  COHORT_STATE_BORROWING,
  COHORT_STATE_SQUEEZED,
  formatCompactNumber,
  getCohortStateInfo,
} from 'app/resource_dashboard/pipes/resource_dashboard_pipes';
import { classifyResourceType } from 'app/side_panel/contents/queue_jobs_table/queue_jobs_pipes';

export interface AcceleratorDisplayLabel {
  title: string;
  subtitle: string;
  rawModel: string;
  unitPlural: string;
}

export interface HeadroomDisplay {
  headroomLabel: string;
  headroomSubtext: string;
  headroomClass: string;
  headroomIcon: string;
  headroomTooltip: string;
}

/** Aggregated Kueue quota & availability metrics for a single accelerator type. */
export interface AcceleratorCardSummary {
  resourceType: string;
  cardHeader: string;
  rawModel: string;
  allocated: number;
  freeCapacity: number;
  totalCapacity: number;
  queueCount: number;
  squeezedQueueCount: number;
  allFreeSqueezed: boolean;
  squeezedLabel: string;
  cardAccentClass: string;
  freeBadgeClass: string;
  freeTooltip: string;
}

/** Minimal row fields needed to aggregate per-accelerator KPI cards. */
export interface CardSourceRow {
  resourceType: string;
  displayTitle: string;
  allocated: number;
  freeCapacity: number;
  totalCapacity: number;
  headroomClass: string;
}

/** Generic Kubernetes/cloud domains whose label should not be treated as a hardware vendor. */
const IGNORED_VENDOR_DOMAINS = new Set(['google', 'k8s', 'kubernetes', 'x-k8s']);

function formatToken(token: string, isTpu: boolean, vendorUpper = ''): string {
  if (isTpu && /^v\d/i.test(token)) return token.toLowerCase();
  const upper = token.toUpperCase();
  if (/\d/.test(token) || token.length <= 3 || (vendorUpper && upper === vendorUpper)) {
    return upper;
  }
  return token.charAt(0).toUpperCase() + token.slice(1).toLowerCase();
}

function formatModelTokens(rawModel: string, isTpu: boolean, vendorUpper = ''): string {
  const spaced = (isTpu ? rawModel.replace(/^tpu(?=\d)/i, 'tpu ') : rawModel)
    .replace(/[-_]+/g, ' ')
    .trim();
  return spaced
    ? spaced
        .split(/\s+/)
        .map((t) => formatToken(t, isTpu, vendorUpper))
        .join(' ')
    : '';
}

function extractDomainVendor(k8sKey: string): string {
  const slashIdx = k8sKey.indexOf('/');
  if (slashIdx <= 0) return '';
  const labels = k8sKey.slice(0, slashIdx).toLowerCase().split('.');
  const org = labels.length >= 2 ? labels[labels.length - 2] : '';
  return !org || IGNORED_VENDOR_DOMAINS.has(org) ? '' : org.toUpperCase();
}

function detectKind(raw: string, k8sKey: string) {
  const type = classifyResourceType(raw);
  const isTpu = type === ResourceType.TPU;
  const kind = isTpu ? 'TPU' : type === ResourceType.GPU ? 'GPU' : '';
  const domainVendor = isTpu ? '' : extractDomainVendor(k8sKey);
  return {
    kind,
    unitPlural: kind ? `${kind}s` : '',
    isTpu,
    prefix: domainVendor || kind,
    hasExplicitPrefix: isTpu || Boolean(domainVendor),
  };
}

function resolveBareTitle(prefix: string, kind: string, raw: string): string {
  const suffix = kind || formatModelTokens(raw.slice(raw.indexOf('/') + 1), false);
  if (prefix && suffix && prefix.toLowerCase() !== suffix.toLowerCase()) {
    return `${prefix} ${suffix}`;
  }
  return suffix || prefix || raw;
}

function resolveModelTitle(
  model: string,
  prefix: string,
  hasExplicitPrefix: boolean,
  fallback: string,
): string {
  if (!model) return fallback;
  const firstWord = model.split(' ')[0].toLowerCase();
  if (!prefix || firstWord === prefix.toLowerCase()) return model;
  return hasExplicitPrefix || /\d/.test(firstWord) ? `${prefix} ${model}` : model;
}

/** Formats a raw Kubernetes/Kueue accelerator resource string into friendly display labels. */
export function formatAcceleratorDisplay(resourceType: string): AcceleratorDisplayLabel {
  const raw = resourceType.trim();
  const colonIdx = raw.indexOf(':');
  const k8sKey = colonIdx >= 0 ? raw.slice(0, colonIdx).trim() : raw;
  const rawModel = colonIdx >= 0 ? raw.slice(colonIdx + 1).trim() : raw;
  const { kind, unitPlural, isTpu, prefix, hasExplicitPrefix } = detectKind(raw, k8sKey);
  const vendorUpper = hasExplicitPrefix ? prefix : '';
  const title =
    colonIdx < 0 && raw.includes('/')
      ? resolveBareTitle(prefix, kind, raw)
      : resolveModelTitle(
          formatModelTokens(rawModel, isTpu, vendorUpper),
          prefix,
          hasExplicitPrefix,
          kind || prefix || raw,
        );
  return { title, subtitle: raw === title ? '' : raw, rawModel, unitPlural };
}

function countByHeader(cards: readonly AcceleratorCardSummary[]): Map<string, number> {
  const counts = new Map<string, number>();
  for (const c of cards) counts.set(c.cardHeader, (counts.get(c.cardHeader) ?? 0) + 1);
  return counts;
}

function disambiguateHeaders(cards: AcceleratorCardSummary[]): void {
  const firstCounts = countByHeader(cards);
  for (const c of cards) {
    if ((firstCounts.get(c.cardHeader) ?? 0) > 1 && c.rawModel) {
      c.cardHeader = `${c.cardHeader} (${c.rawModel})`;
    }
  }
  const secondCounts = countByHeader(cards);
  for (const c of cards) {
    if ((secondCounts.get(c.cardHeader) ?? 0) > 1) c.cardHeader = c.resourceType;
  }
}

function formatSqueezedLabel(squeezed: number, total: number): string {
  if (squeezed === 0) return '';
  return squeezed === total ? 'Cohort squeezed' : `${squeezed}/${total} squeezed`;
}

function finalizeCardState(
  cards: AcceleratorCardSummary[],
  unsqueezedFreeTypes: ReadonlySet<string>,
): void {
  disambiguateHeaders(cards);
  for (const c of cards) {
    c.allFreeSqueezed =
      c.freeCapacity > 0 && c.squeezedQueueCount > 0 && !unsqueezedFreeTypes.has(c.resourceType);
    c.squeezedLabel = formatSqueezedLabel(c.squeezedQueueCount, c.queueCount);
    c.cardAccentClass =
      c.freeCapacity <= 0 ? '' : c.allFreeSqueezed ? 'kpi-card-squeezed' : 'kpi-card-available';
    c.freeBadgeClass =
      c.freeCapacity <= 0
        ? 'kpi-free-badge-empty'
        : c.allFreeSqueezed
          ? 'kpi-free-badge-squeezed'
          : '';
    c.freeTooltip =
      c.squeezedQueueCount > 0
        ? `${c.freeCapacity} Free Nominal (cohort demand limits immediate headroom)`
        : `${c.freeCapacity} Free Nominal`;
  }
}

function createCard(row: CardSourceRow): AcceleratorCardSummary {
  return {
    resourceType: row.resourceType,
    cardHeader: row.displayTitle,
    rawModel: formatAcceleratorDisplay(row.resourceType).rawModel,
    allocated: 0,
    freeCapacity: 0,
    totalCapacity: 0,
    queueCount: 0,
    squeezedQueueCount: 0,
    allFreeSqueezed: false,
    squeezedLabel: '',
    cardAccentClass: '',
    freeBadgeClass: '',
    freeTooltip: '',
  };
}

/** Aggregates quota rows into per-accelerator KPI cards sorted available-first. */
export function aggregateAcceleratorCards(
  rows: readonly CardSourceRow[],
): AcceleratorCardSummary[] {
  const byType = new Map<string, AcceleratorCardSummary>();
  const unsqueezedFreeTypes = new Set<string>();
  for (const row of rows) {
    const card = byType.get(row.resourceType) ?? createCard(row);
    const isSqueezed = row.headroomClass === 'headroom-squeezed';
    card.allocated += row.allocated;
    card.freeCapacity += row.freeCapacity;
    card.totalCapacity += row.totalCapacity;
    card.queueCount += 1;
    if (isSqueezed) card.squeezedQueueCount += 1;
    else if (row.freeCapacity > 0) unsqueezedFreeTypes.add(row.resourceType);
    byType.set(row.resourceType, card);
  }
  const cards = Array.from(byType.values());
  finalizeCardState(cards, unsqueezedFreeTypes);
  return cards.sort(
    (a, b) =>
      Number(b.freeCapacity > 0) - Number(a.freeCapacity > 0) ||
      b.totalCapacity - a.totalCapacity ||
      a.cardHeader.localeCompare(b.cardHeader) ||
      a.resourceType.localeCompare(b.resourceType),
  );
}

function createHeadroomDisplay({
  headroomLabel,
  headroomClass,
  headroomSubtext = '',
  headroomIcon = '',
  headroomTooltip = '',
}: Pick<HeadroomDisplay, 'headroomLabel' | 'headroomClass'> &
  Partial<HeadroomDisplay>): HeadroomDisplay {
  return { headroomLabel, headroomSubtext, headroomClass, headroomIcon, headroomTooltip };
}

function buildBorrowingHeadroom(
  withUnit: string,
  freeCapacity: number,
  cohort: ReturnType<typeof getCohortStateInfo>,
): HeadroomDisplay {
  if (freeCapacity <= 0) {
    return createHeadroomDisplay({
      headroomLabel: withUnit,
      headroomClass: 'headroom-borrowing-only',
      headroomSubtext: '(borrowable)',
      headroomTooltip: cohort.tooltip,
    });
  }
  return createHeadroomDisplay({
    headroomLabel: withUnit,
    headroomClass: 'headroom-positive',
    headroomSubtext: `(incl. ${formatCompactNumber(cohort.delta)} borrowable)`,
    headroomTooltip: cohort.tooltip,
  });
}

/** Builds color-coded headroom label, subtext, icon, and tooltip with squeezed checked before <= 0. */
export function buildHeadroomDisplay(
  cap: QueueResourceCapacity,
  unitPlural: string,
): HeadroomDisplay {
  const freeCapacity = cap.freeCapacity ?? 0;
  const headroom = Math.max(0, cap.freeCapacityWithBorrowing ?? freeCapacity);
  const cohort = getCohortStateInfo(cap);
  const compact = formatCompactNumber(headroom);
  const withUnit = unitPlural ? `${compact} ${unitPlural}` : compact;
  if (cohort.state === COHORT_STATE_SQUEEZED) {
    return createHeadroomDisplay({
      headroomLabel: headroom > 0 ? withUnit : '0',
      headroomClass: 'headroom-squeezed',
      headroomIcon: 'warning',
      headroomTooltip: cohort.tooltip,
    });
  }
  if (headroom <= 0) {
    return createHeadroomDisplay({ headroomLabel: '0', headroomClass: 'headroom-empty' });
  }
  if (cohort.state === COHORT_STATE_BORROWING) {
    return buildBorrowingHeadroom(withUnit, freeCapacity, cohort);
  }
  return createHeadroomDisplay({ headroomLabel: withUnit, headroomClass: 'headroom-positive' });
}
