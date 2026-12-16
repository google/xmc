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

package main

import (
	"flag"
	"os"
	"time"

	"xmanager_cloud/internal/configutil"
	"xmanager_cloud/internal/featureflags"
	"xmanager_cloud/internal/storage/dbconfig"
)

// Config holds the configuration for the health service.
type Config struct {
	Port                       string
	GRPCPort                   string
	ProjectID                  string
	TLSCertFile                string
	TLSKeyFile                 string
	EssURL                     string
	XidAddr                    string
	ActuatorURL                string
	ReconcilerURL              string
	LogMonitorEnabled          bool
	LogMonitorURL              string
	ConfigDir                  string
	DB                         dbconfig.Config
	RedisAddr                  string
	AppVersion                 string
	BuildVersion               string
	ObservabilityURL           string
	CacheTTL                   time.Duration
	ForceRefreshMaxRequests    int
	ForceRefreshWindow         time.Duration
	FeatureFlags               featureflags.Flags
	SchedulingResumeBatchSize  int
	SchedulingResumeMaxBacklog int
}

var buildVersion string

var cfg Config

func getBuildVersion() string {
	if buildVersion == "" || buildVersion == "redacted" || buildVersion == "{STABLE_APP_VERSION}" {
		return "developer-build"
	}
	return buildVersion
}

func loadEnvConfig(c *Config) {
	configutil.StringEnv(&c.EssURL, "health_ess_url", "http://http-service:8080")
	configutil.StringEnv(&c.XidAddr, "health_xid_addr", "xid-svc:50051")
	configutil.StringEnv(&c.ActuatorURL, "health_actuator_url", "http://actuator-service:8080")
	configutil.StringEnv(&c.ReconcilerURL, "health_reconciler_url", "http://reconciler-svc:8080")
	configutil.BoolEnv(&c.LogMonitorEnabled, "health_log_monitor_enabled", true)
	configutil.StringEnv(&c.LogMonitorURL, "health_log_monitor_url", "")
	configutil.StringEnv(&c.RedisAddr, "health_redis_addr", "")
	configutil.StringEnv(&c.AppVersion, "health_app_version", "")
	configutil.StringEnv(&c.ObservabilityURL, "health_observability_url", "")
	c.BuildVersion = getBuildVersion()
	configutil.DurationEnv(&c.CacheTTL, "health_status_cache_ttl", 15*time.Second)
	configutil.IntEnv(&c.ForceRefreshMaxRequests, "health_status_force_refresh_max_requests", 5)
	configutil.DurationEnv(&c.ForceRefreshWindow, "health_status_force_refresh_window", 5*time.Second)
	c.FeatureFlags = featureflags.Load()
	configutil.IntEnv(&c.SchedulingResumeBatchSize, "health_scheduling_resume_batch_size", 100)
	configutil.IntEnv(&c.SchedulingResumeMaxBacklog, "health_scheduling_resume_max_backlog", 500)
	if c.SchedulingResumeBatchSize <= 0 {
		c.SchedulingResumeBatchSize = 100
	}
	if c.SchedulingResumeMaxBacklog <= 0 {
		c.SchedulingResumeMaxBacklog = 500
	}
}

func init() {
	// 1. Load configurations from environment variables
	loadEnvConfig(&cfg)

	defaultPort := os.Getenv("PORT")
	if defaultPort == "" {
		defaultPort = "8080"
	}

	// 2. Register flags using loaded configurations as default values
	flag.StringVar(&cfg.Port, "port", defaultPort, "The HTTP server port to listen on.")
	flag.StringVar(&cfg.GRPCPort, "grpc_port", "50051", "The gRPC server port to listen on.")
	flag.StringVar(&cfg.ProjectID, "project_id", os.Getenv("GOOGLE_CLOUD_PROJECT"), "The GCP project ID.")
	flag.StringVar(&cfg.TLSCertFile, "tls_cert_file", "", "The TLS certificate file path.")
	flag.StringVar(&cfg.TLSKeyFile, "tls_key_file", "", "The TLS private key file path.")
	flag.StringVar(&cfg.ConfigDir, "config_dir", "/config", "The directory where ConfigMaps are mounted.")
}

// LoadConfig loads and returns the configuration.
func LoadConfig() (*Config, error) {
	loadEnvConfig(&cfg)
	dbCfg, err := dbconfig.Load()
	if err != nil {
		return nil, err
	}
	cfg.DB = dbCfg
	return &cfg, nil
}
