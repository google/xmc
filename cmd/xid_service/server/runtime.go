// Copyright 2025 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package server

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"time"

	"google.golang.org/api/option"
	apipb "xmanager_cloud/api/protos/xid"
	"xmanager_cloud/cmd/xid_service/config"
	authz "xmanager_cloud/internal/auth"
	commonhealth "xmanager_cloud/internal/common/health"
	"xmanager_cloud/internal/storage/dbconfig"
	dbfactory "xmanager_cloud/internal/storage/factory"
	"xmanager_cloud/pkg/auth/jwks"
	oauth "xmanager_cloud/pkg/auth/oauth2"
)

var _ apipb.XidServiceServer = (*RuntimeServer)(nil)

// RuntimeServer encapsulates the live runtime XIDServer instance along with its real cloud infrastructure dependencies (the XID database, Cloud Identity, OAuth2) and lifecycle management. It serves as the runtime composition root across deployed environments, in contrast to unit-test environments which instantiate XIDServer directly with test doubles via New(Params).
type RuntimeServer struct {
	*XIDServer
	dbHealth  commonhealth.ReadinessChecker
	cleanup   func() error
	closeOnce sync.Once
	closeErr  error
}

// HealthCheckers returns the health client interfaces required for active readiness checks.
func (r *RuntimeServer) HealthCheckers() commonhealth.ReadinessChecker {
	if r == nil {
		return nil
	}
	return r.dbHealth
}

// Close closes all underlying runtime client connections in a thread-safe, idempotent manner.
func (r *RuntimeServer) Close() error {
	if r == nil {
		return nil
	}
	r.closeOnce.Do(func() {
		if r.cleanup != nil {
			r.closeErr = r.cleanup()
		}
	})
	return r.closeErr
}

// initAuth builds the gRPC authorizer. admission runs the same allowlist and project IAM admission
// pipeline the HTTP services use, so XID admits exactly the principals the rest of XMC admits.
func initAuth(ctx context.Context, cfg *config.Config, oauthCfg *oauth.Config, admission authz.AdmissionChecker) (authz.AuthorizerInterface, error) {
	optional := oauthCfg != nil && oauthCfg.IsNonProdAuth()
	idService, err := authz.NewCloudIdentityService(ctx, optional, option.WithQuotaProject(cfg.QuotaProjectID))
	if err != nil {
		return nil, err
	}
	var audiences []string
	for _, aud := range []string{cfg.Audience, cfg.HTTPAudience, cfg.GRPCAudience} {
		if aud != "" {
			audiences = append(audiences, aud)
		}
	}
	var jwtSecret []byte
	if oauthCfg != nil {
		if oauthCfg.ClientID != "" {
			audiences = append(audiences, oauthCfg.ClientID)
		}
		jwtSecret = []byte(oauthCfg.JWTSecret)
	}
	auth, err := authz.NewAuthorizer(authz.AuthorizerParams{
		IDService:     idService,
		CacheTTL:      10 * time.Minute,
		CacheErrorTTL: time.Minute,
		IAPAudiences:  audiences,
		IAPIssuer:     cfg.IAPIssuer,
		JWTSecret:     jwtSecret,
		Admission:     admission,
	})
	if err != nil {
		return nil, fmt.Errorf("failed to create authorizer: %w", err)
	}
	if cfg.JWKSURL != "" {
		auth.SetJWKSValidator(jwks.NewValidator(jwks.ValidatorConfig{
			JWKSURL:          cfg.JWKSURL,
			AllowedAudiences: audiences,
			ExpectedIssuer:   cfg.IAPIssuer,
		}))
	}
	return auth, nil
}

// NewRuntimeServer creates and initializes a live runtime XIDServer instance with real cloud infrastructure dependencies (the XID database that dbCfg selects, Cloud Identity, OAuth2) and automated LIFO rollback cleanup on error.
func NewRuntimeServer(ctx context.Context, cfg *config.Config, dbCfg dbconfig.Config, oauthCfg *oauth.Config) (_ *RuntimeServer, retErr error) {
	if cfg == nil {
		return nil, fmt.Errorf("config cannot be nil")
	}
	if oauthCfg == nil {
		return nil, fmt.Errorf("oauth config cannot be nil")
	}

	var cleanups []func() error
	defer func() {
		if retErr != nil {
			for i := len(cleanups) - 1; i >= 0; i-- {
				_ = cleanups[i]()
			}
		}
	}()

	storage, err := dbfactory.NewStorage(ctx, dbCfg, dbfactory.XID)
	if err != nil {
		return nil, fmt.Errorf("failed to open storage: %w", err)
	}
	cleanups = append(cleanups, func() error {
		storage.Close()
		return nil
	})

	authenticator := oauth.NewAuthenticator(oauthCfg)
	cleanups = append(cleanups, authenticator.Close)

	auth, err := initAuth(ctx, cfg, oauthCfg, authz.DeploymentAdmission(authenticator))
	if err != nil {
		return nil, err
	}

	srv, err := New(Params{
		Config:     *cfg,
		Authorizer: auth,
		Storage:    storage,
	})
	if err != nil {
		return nil, fmt.Errorf("failed to create server: %w", err)
	}

	cleanup := func() error {
		var errs []error
		for i := len(cleanups) - 1; i >= 0; i-- {
			if err := cleanups[i](); err != nil {
				errs = append(errs, err)
			}
		}
		return errors.Join(errs...)
	}

	return &RuntimeServer{
		XIDServer: srv,
		dbHealth:  storage,
		cleanup:   cleanup,
	}, nil
}
