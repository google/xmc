// Copyright 2025 Google LLC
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
// Package auth provides authentication and authorization utilities.
package auth

import (
	"context"
	"fmt"
	"sync"
	"time"

	"google.golang.org/api/cloudidentity/v1beta1"
	"google.golang.org/api/option"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/pkg/auth/jwks"

	xpb "xmanager_cloud/api/protos/xid"
)

// Role represents a user's authorization level.
type Role int

const (
	// Unknown is the default value for the role.
	Unknown Role = iota
	// Owner are users who can modify the experiment metadata and ACLs.
	Owner
	// Writer are users who can read/write and change the experiment state.
	Writer
	// Reader are users who can read the experiment data.
	Reader
)

// DefaultIAPIssuer is the default IAP issuer.
const DefaultIAPIssuer = "https://cloud.google.com/iap"

// AuthorizerInterface defines the methods for an authorizer.
type AuthorizerInterface interface {
	// AuthenticateUserFromContext returns the user's email address and their identity service ID
	// from the context. It returns the email address in the form of "foo@example.com", the user ID
	// which uniquely identifies the user, and an error if the user is not authenticated.
	// Se https://docs.cloud.google.com/iap/docs/signed-headers-howto#retrieving_the_user_identity
	// for more details about the user ID and email.
	//
	// After authenticating, it also runs the deployment admission check (see
	// AuthorizerParams.Admission): an authenticated principal that is not admitted gets a
	// PermissionDenied error.
	AuthenticateUserFromContext(ctx context.Context) (string, string, error)
	// IsUserAuthorized checks whether the user has the given role in the ACLs. It returns true if the
	// user has the given role, and an error if the authorization check fails.
	IsUserAuthorized(ctx context.Context, user string, acls *xpb.XidAcls, role Role) (bool, error)
	// IsUserAuthorizedForChart checks if a user is authorized for Row-Level Security (RLS) access on an XidEntry.
	IsUserAuthorizedForChart(ctx context.Context, user string, acls *xpb.XidAcls) (bool, error)
}

// cacheEntry stores the result of a membership check and when it expires.
type cacheEntry struct {
	isMember  bool
	err       error
	expiresAt time.Time
}

// TokenValidator defines an interface for validating tokens against a JWKS endpoint or other token validator.
type TokenValidator interface {
	ValidateClaimsAnyAudience(ctx context.Context, tokenStr string, audiences []string) (*jwks.Claims, error)
}

// Authorizer now includes a thread-safe cache for group memberships.
type Authorizer struct {
	IDService     *cloudidentity.Service
	groupCache    map[string]cacheEntry
	cacheLock     sync.RWMutex
	cacheTTL      time.Duration
	cacheErrorTTL time.Duration
	iapAudiences  []string
	iapIssuer     string
	jwtSecret     []byte
	jwksValidator TokenValidator
	admission     AdmissionChecker
}

// AuthorizerParams configures NewAuthorizer.
type AuthorizerParams struct {
	// IDService resolves group memberships for ACL checks.
	IDService *cloudidentity.Service
	// CacheTTL (e.g. 10 * time.Minute) is how long group membership results are cached, and
	// CacheErrorTTL how long failed lookups are.
	CacheTTL      time.Duration
	CacheErrorTTL time.Duration
	// IAPAudiences are the accepted audiences of Google ID tokens and JWKS tokens.
	IAPAudiences []string
	// IAPIssuer is the accepted issuer of IAP assertions and JWKS tokens. Required.
	IAPIssuer string
	// JWTSecret verifies XMC session tokens. Empty disables the session token path.
	JWTSecret []byte
	// Admission decides whether an authenticated principal may use the deployment. Required; pass
	// AdmitAll only when authentication is disabled (see DeploymentAdmission).
	Admission AdmissionChecker
}

// SetJWKSValidator configures a JWKS token validator for OIDC token verification.
func (a *Authorizer) SetJWKSValidator(v TokenValidator) {
	a.jwksValidator = v
}

// ConfigureJWKSValidator installs a JWKS token validator when jwksURL is non-empty and at least
// one allowed audience is configured. When jwksURL is set without any audiences, it logs a warning
// and leaves the validator unset so callers avoid unnecessary outbound JWKS fetches while keeping
// token validation fail-closed.
func (a *Authorizer) ConfigureJWKSValidator(ctx context.Context, jwksURL, issuer string, audiences []string) {
	if jwksURL == "" {
		return
	}
	if len(audiences) == 0 {
		logging.Warn(ctx, "JWKS URL configured without allowed audiences; skipping JWKS validator", "jwks_url", jwksURL)
		return
	}
	a.SetJWKSValidator(jwks.NewValidator(jwks.ValidatorConfig{
		JWKSURL:          jwksURL,
		AllowedAudiences: audiences,
		ExpectedIssuer:   issuer,
	}))
}

// NewCloudIdentityService initializes a Cloud Identity client. When optional is true (e.g.,
// non-production or local auth modes without GCP credentials), initialization failures log a
// warning and return (nil, nil) so callers can start without group-based ACL resolution.
func NewCloudIdentityService(ctx context.Context, optional bool, opts ...option.ClientOption) (*cloudidentity.Service, error) {
	svc, err := cloudidentity.NewService(ctx, opts...)
	if err != nil {
		if optional {
			logging.Warn(ctx, "Cloud Identity service unavailable; group-based ACL checks disabled", "error", err)
			return nil, nil
		}
		return nil, fmt.Errorf("failed to create cloud identity service: %w", err)
	}
	return svc, nil
}

// NewAuthorizer creates a new Authorizer with an initialized group cache.
func NewAuthorizer(p AuthorizerParams) (*Authorizer, error) {
	for _, aud := range p.IAPAudiences {
		if aud == "" {
			return nil, fmt.Errorf("IAP audience cannot be an empty string")
		}
	}
	if p.IAPIssuer == "" {
		return nil, fmt.Errorf("IAP issuer cannot be an empty string")
	}
	if p.Admission == nil {
		return nil, fmt.Errorf("admission checker is required")
	}

	return &Authorizer{
		IDService:     p.IDService,
		groupCache:    make(map[string]cacheEntry),
		cacheTTL:      p.CacheTTL,
		cacheErrorTTL: p.CacheErrorTTL,
		iapAudiences:  p.IAPAudiences,
		iapIssuer:     p.IAPIssuer,
		jwtSecret:     p.JWTSecret,
		admission:     p.Admission,
	}, nil
}
