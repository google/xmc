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
  hasSqueezedQueue: boolean;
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

const KNOWN_PREFIX_RE = /^(?:nvidia|amd|gpu|tpu)\b/i;

function detectKind(raw: string): {
  kind: string;
  unitPlural: string;
  isTpu: boolean;
  vendorPrefix: string;
} {
  const type = classifyResourceType(raw);
  const lower = raw.toLowerCase();
  if (type === ResourceType.TPU) {
    return { kind: 'TPU', unitPlural: 'TPUs', isTpu: true, vendorPrefix: 'TPU' };
  }
  const vendor = lower.includes('nvidia') ? 'NVIDIA' : lower.includes('amd') ? 'AMD' : '';
  if (type === ResourceType.GPU) {
    return { kind: 'GPU', unitPlural: 'GPUs', isTpu: false, vendorPrefix: vendor || 'GPU' };
  }
  return { kind: '', unitPlural: '', isTpu: false, vendorPrefix: vendor };
}

function formatToken(token: string, isTpu: boolean): string {
  if (isTpu && /^v\d/i.test(token)) return token.toLowerCase();
  if (/\d/.test(token) || token.length <= 3 || /^(?:nvidia|rtx)$/i.test(token)) {
    return token.toUpperCase();
  }
  return token.charAt(0).toUpperCase() + token.slice(1).toLowerCase();
}

function formatModelTokens(rawModel: string, isTpu: boolean): string {
  const spaced = (isTpu ? rawModel.replace(/^tpu(?=\d)/i, 'tpu ') : rawModel)
    .replace(/[-_]+/g, ' ')
    .trim();
  return spaced
    ? spaced
        .split(/\s+/)
        .map((t) => formatToken(t, isTpu))
        .join(' ')
    : '';
}

function resolveBareTitle(vendorPrefix: string, kind: string, raw: string): string {
  if (vendorPrefix && kind && vendorPrefix !== kind) return `${vendorPrefix} ${kind}`;
  return kind || vendorPrefix || raw;
}

function resolveModelTitle(model: string, vendorPrefix: string, kind: string, raw: string): string {
  if (!model) return kind || raw;
  return KNOWN_PREFIX_RE.test(model) || !vendorPrefix ? model : `${vendorPrefix} ${model}`;
}

/** Formats a raw Kubernetes/Kueue accelerator resource string into friendly display labels. */
export function formatAcceleratorDisplay(resourceType: string): AcceleratorDisplayLabel {
  const raw = resourceType.trim();
  const colonIdx = raw.indexOf(':');
  const rawModel = colonIdx >= 0 ? raw.slice(colonIdx + 1).trim() : raw;
  const { kind, unitPlural, isTpu, vendorPrefix } = detectKind(raw);
  const title =
    colonIdx < 0 && raw.includes('/')
      ? resolveBareTitle(vendorPrefix, kind, raw)
      : resolveModelTitle(formatModelTokens(rawModel, isTpu), vendorPrefix, kind, raw);
  return { title, subtitle: raw === title ? '' : raw, rawModel, unitPlural };
}

function finalizeCardHeaders(cards: AcceleratorCardSummary[]): void {
  const counts = new Map<string, number>();
  for (const c of cards) counts.set(c.cardHeader, (counts.get(c.cardHeader) ?? 0) + 1);
  for (const c of cards) {
    if ((counts.get(c.cardHeader) ?? 0) > 1 && c.rawModel) {
      c.cardHeader = `${c.cardHeader} (${c.rawModel})`;
    }
    c.freeTooltip = c.hasSqueezedQueue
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
    hasSqueezedQueue: false,
    freeTooltip: '',
  };
}

/** Aggregates quota rows into per-accelerator KPI cards sorted available-first. */
export function aggregateAcceleratorCards(
  rows: readonly CardSourceRow[],
): AcceleratorCardSummary[] {
  const byType = new Map<string, AcceleratorCardSummary>();
  for (const row of rows) {
    const card = byType.get(row.resourceType) ?? createCard(row);
    card.allocated += row.allocated;
    card.freeCapacity += row.freeCapacity;
    card.totalCapacity += row.totalCapacity;
    card.queueCount += 1;
    card.hasSqueezedQueue ||= row.headroomClass === 'headroom-squeezed';
    byType.set(row.resourceType, card);
  }
  const cards = Array.from(byType.values());
  finalizeCardHeaders(cards);
  return cards.sort(
    (a, b) =>
      Number(b.freeCapacity > 0) - Number(a.freeCapacity > 0) ||
      b.totalCapacity - a.totalCapacity ||
      a.cardHeader.localeCompare(b.cardHeader) ||
      a.resourceType.localeCompare(b.resourceType),
  );
}

function mkHeadroom(l: string, c: string, i = '', t = ''): HeadroomDisplay {
  return { headroomLabel: l, headroomClass: c, headroomIcon: i, headroomTooltip: t };
}

/** Builds color-coded headroom label, icon, and tooltip with squeezed checked before <= 0. */
export function buildHeadroomDisplay(
  cap: QueueResourceCapacity,
  freeCapacity: number,
  headroom: number,
  unitPlural: string,
): HeadroomDisplay {
  const cohort = getCohortStateInfo(cap);
  const compact = formatCompactNumber(headroom);
  const withUnit = unitPlural ? `${compact} ${unitPlural}` : compact;
  if (cohort.state === COHORT_STATE_SQUEEZED) {
    return mkHeadroom(
      headroom > 0 ? withUnit : '0',
      'headroom-squeezed',
      'warning',
      cohort.tooltip,
    );
  }
  if (headroom <= 0) return mkHeadroom('0', 'headroom-empty');
  if (freeCapacity <= 0) {
    return mkHeadroom(
      withUnit,
      'headroom-borrowing-only',
      'bolt',
      cohort.tooltip ?? `Can borrow up to +${compact} from cohort.`,
    );
  }
  if (cohort.state === COHORT_STATE_BORROWING) {
    return mkHeadroom(withUnit, 'headroom-positive', 'bolt', cohort.tooltip);
  }
  return mkHeadroom(withUnit, 'headroom-positive');
}
