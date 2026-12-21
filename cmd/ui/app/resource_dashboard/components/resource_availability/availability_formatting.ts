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
import { classifyResourceType } from 'app/side_panel/contents/queue_jobs_table/queue_jobs_pipes';

export interface AcceleratorDisplayLabel {
  title: string;
  subtitle: string;
  rawModel: string;
  unitPlural: string;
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
