// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//	http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// Package gcemetadata provides utilities for extracting cluster metadata from environment variables or the GCE metadata server.
package gcemetadata

import (
	"context"
	"fmt"
	"os"
	"strings"
	"time"

	"cloud.google.com/go/compute/metadata"
	"xmanager_cloud/internal/logging"
)

var (
	// Use metadata.NewClient(nil) instead of package-level metadata.OnGCEWithContext
	// so a canceled or timed-out startup probe cannot permanently latch false in the
	// SDK's process-global onGCEOnce cache and poison downstream callers.
	onGCEWithContext = metadata.NewClient(nil).OnGCEWithContext
	getProjectID     = metadata.ProjectIDWithContext
	getInstanceAttr  = metadata.InstanceAttributeValueWithContext
	// Exceeds the metadata SDK's 5s tryHarder window on GCE/GKE while off-GCE nodes
	// still return on the first completed probe (DNS failure or 2s dial timeout).
	probeTimeout = 6 * time.Second
	fetchTimeout = 10 * time.Second
)

// Metadata holds cluster metadata such as project ID, location, and cluster name.
type Metadata struct {
	ProjectID   string
	Location    string
	ClusterName string
}

func envOrFallback(primary, fallback string) string {
	if val := strings.TrimSpace(os.Getenv(primary)); val != "" {
		return val
	}
	return strings.TrimSpace(os.Getenv(fallback))
}

func fromEnv() Metadata {
	return Metadata{
		ProjectID:   envOrFallback("XMC_PROJECT_ID", "GCP_PROJECT_ID"),
		ClusterName: envOrFallback("XMC_CLUSTER_NAME", "CLUSTER_NAME"),
		Location:    envOrFallback("XMC_CLUSTER_LOCATION", "CLUSTER_LOCATION"),
	}
}

// Get extracts cluster metadata. If all environment variables are set (either XMC_* or fallback
// GCP_*/CLUSTER_*), they are returned immediately without contacting GCE metadata. Otherwise,
// Get probes whether the process is running on GCE with a short timeout: on GCE it fetches any
// missing fields and fails fast on errors; off GCE it logs a warning and returns whatever partial
// or empty metadata was configured via environment variables.
func Get(ctx context.Context) (Metadata, error) {
	meta := fromEnv()
	if meta.ProjectID != "" && meta.ClusterName != "" && meta.Location != "" {
		logging.Info(ctx, "Using cluster metadata from environment variables", "project_id", meta.ProjectID, "location", meta.Location, "cluster_name", meta.ClusterName)
		return meta, nil
	}

	if err := ctx.Err(); err != nil {
		return Metadata{}, fmt.Errorf("failed to get GCE metadata: %w", err)
	}

	probeCtx, cancelProbe := context.WithTimeout(ctx, probeTimeout)
	defer cancelProbe()
	onGCE := onGCEWithContext(probeCtx)
	if err := ctx.Err(); err != nil {
		return Metadata{}, fmt.Errorf("failed to get GCE metadata: %w", err)
	}
	if !onGCE {
		logging.Warn(ctx, "Not running on GCE; skipping GCE metadata lookup (set XMC_CLUSTER_NAME and XMC_CLUSTER_LOCATION to configure cluster identity explicitly)", "project_id", meta.ProjectID, "location", meta.Location, "cluster_name", meta.ClusterName)
		return meta, nil
	}

	return fetchFromGCE(ctx, meta)
}

func fetchFromGCE(ctx context.Context, meta Metadata) (Metadata, error) {
	logging.Debug(ctx, "Some cluster metadata missing from environment; fetching from GCE Metadata...")
	fetchCtx, cancel := context.WithTimeout(ctx, fetchTimeout)
	defer cancel()

	var err error
	if meta.ProjectID == "" {
		if meta.ProjectID, err = getProjectID(fetchCtx); err != nil {
			return Metadata{}, fmt.Errorf("failed to get Project ID from metadata: %w", err)
		}
	}
	if meta.ClusterName == "" {
		if meta.ClusterName, err = getInstanceAttr(fetchCtx, "cluster-name"); err != nil {
			return Metadata{}, fmt.Errorf("failed to get cluster-name from metadata: %w", err)
		}
	}
	if meta.Location == "" {
		if meta.Location, err = getInstanceAttr(fetchCtx, "cluster-location"); err != nil {
			return Metadata{}, fmt.Errorf("failed to get cluster-location from metadata: %w", err)
		}
	}
	logging.Debug(ctx, "Successfully fetched GCE Metadata", "project_id", meta.ProjectID, "location", meta.Location, "cluster_name", meta.ClusterName)
	return meta, nil
}
