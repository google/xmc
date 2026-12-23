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

// Package hibernaut holds the identifiers of the GKE Hibernaut checkpoint and restore engine that
// XMC services share.
package hibernaut

// LabelEnabled is the label that opts a workload into Hibernaut checkpoint and restore. Users
// request it through KubernetesJob.preemption_protection instead of setting it themselves.
const LabelEnabled = "hibernaut.gke.io/enabled"
