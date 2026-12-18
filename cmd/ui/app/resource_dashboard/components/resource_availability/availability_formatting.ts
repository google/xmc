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
  cardHeader: string;
  unitPlural: string;
}

export interface HeadroomDisplay {
  headroomLabel: string;
  headroomClass: string;
  headroomIcon: string;
  headroomTooltip: string;
}

const VENDOR_PREFIX_RE = /^(?:nvidia|tesla|google|amd|cloud|gpu|tpu)[-_]+/i;

function detectKind(raw: string): { kind: string; unitPlural: string; isTpu: boolean } {
  const type = classifyResourceType(raw);
  if (type === ResourceType.TPU) return { kind: 'TPU', unitPlural: 'TPUs', isTpu: true };
  if (type === ResourceType.GPU) return { kind: 'GPU', unitPlural: 'GPUs', isTpu: false };
  return { kind: '', unitPlural: '', isTpu: false };
}

function extractModel(raw: string, colonIdx: number, rawModel: string, isTpu: boolean): string {
  if (colonIdx < 0 && raw.includes('/')) return '';
  let s = rawModel;
  while (VENDOR_PREFIX_RE.test(s)) s = s.replace(VENDOR_PREFIX_RE, '');
  if (isTpu && /^tpu(?=\d)/i.test(s)) s = s.slice(3);
  return s
    .replace(/[-_]+/g, ' ')
    .trim()
    .replace(/\b[a-z0-9]+\b/gi, (t) => (/^v\d/i.test(t) ? t.toLowerCase() : t.toUpperCase()));
}

/** Formats a raw Kubernetes/Kueue accelerator resource string into friendly display labels. */
export function formatAcceleratorDisplay(resourceType: string): AcceleratorDisplayLabel {
  const raw = resourceType.trim();
  const colonIdx = raw.indexOf(':');
  const rawModel = colonIdx >= 0 ? raw.slice(colonIdx + 1).trim() : raw;
  const { kind, unitPlural, isTpu } = detectKind(raw);
  const model = extractModel(raw, colonIdx, rawModel, isTpu);
  const title = [kind, model].filter(Boolean).join(' ') || raw;
  return {
    title,
    subtitle: raw === title ? '' : raw,
    cardHeader: `ALL ${title} (${rawModel || raw})`,
    unitPlural,
  };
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
      `+${withUnit}`,
      'headroom-borrowing-only',
      'bolt',
      cohort.tooltip ?? `Can borrow up to +${compact} from cohort.`,
    );
  }
  if (cohort.state === COHORT_STATE_BORROWING) {
    return mkHeadroom(`+${withUnit}`, 'headroom-positive', 'bolt', cohort.tooltip);
  }
  return mkHeadroom(`+${withUnit}`, 'headroom-positive');
}
