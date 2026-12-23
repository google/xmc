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
	"crypto/rand"
	"crypto/rsa"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"
	"google.golang.org/grpc/metadata"

	"xmanager_cloud/internal/auth"
	"xmanager_cloud/pkg/auth/jwks"
	"xmanager_cloud/pkg/auth/oauth2"
)

func TestInitAuthorizer_SecretlessAndJWKS(t *testing.T) {
	dummyADC := filepath.Join(t.TempDir(), "dummy-credentials.json")
	if err := os.WriteFile(dummyADC, []byte(`{"type": "service_account", "project_id": "dummy"}`), 0o600); err != nil {
		t.Fatalf("failed to write dummy ADC file: %v", err)
	}
	t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", dummyADC)

	t.Run("fails in prod auth mode without valid ADC", func(t *testing.T) {
		_, err := initAuthorizer(t.Context(), &Config{IAPIssuer: auth.DefaultIAPIssuer}, oauth2.Config{
			ClientID: "prod-client",
		}, auth.AdmitAll())
		if err == nil {
			t.Fatal("initAuthorizer() expected error in prod auth mode without valid ADC, got nil")
		}
	})

	t.Run("succeeds in non-prod auth mode without valid ADC", func(t *testing.T) {
		authorizer, err := initAuthorizer(t.Context(), &Config{IAPIssuer: auth.DefaultIAPIssuer}, oauth2.Config{
			MockAuth: true,
		}, auth.AdmitAll())
		if err != nil {
			t.Fatalf("initAuthorizer() unexpected error in non-prod mode: %v", err)
		}
		if authorizer == nil {
			t.Fatal("initAuthorizer() returned nil authorizer")
		}
	})

	privKey, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatalf("rsa.GenerateKey() failed: %v", err)
	}
	const kid = "test-kid"
	jwk := jwks.JWK{
		Kty: "RSA",
		Alg: "RS256",
		Use: "sig",
		Kid: kid,
		N:   base64.RawURLEncoding.EncodeToString(privKey.PublicKey.N.Bytes()),
		E:   base64.RawURLEncoding.EncodeToString([]byte{1, 0, 1}),
	}
	signToken := func(t *testing.T, issuer, aud string) string {
		t.Helper()
		tok := jwt.NewWithClaims(jwt.SigningMethodRS256, &jwks.Claims{
			Email:         "dex-user@example.com",
			EmailVerified: true,
			RegisteredClaims: jwt.RegisteredClaims{
				Issuer:    issuer,
				Audience:  jwt.ClaimStrings{aud},
				Subject:   "dex-sub",
				ExpiresAt: jwt.NewNumericDate(time.Now().Add(time.Hour)),
				IssuedAt:  jwt.NewNumericDate(time.Now().Add(-time.Minute)),
			},
		})
		tok.Header["kid"] = kid
		signed, err := tok.SignedString(privKey)
		if err != nil {
			t.Fatalf("SignedString() failed: %v", err)
		}
		return signed
	}

	t.Run("wires custom IAPIssuer and JWKS validator", func(t *testing.T) {
		mux := http.NewServeMux()
		mux.HandleFunc("/keys", func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(jwks.JWKS{Keys: []jwks.JWK{jwk}})
		})
		srv := httptest.NewServer(mux)
		defer srv.Close()

		issuer := srv.URL
		const clientID = "dex-client-id"
		authorizer, err := initAuthorizer(t.Context(), &Config{
			IAPIssuer: issuer,
		}, oauth2.Config{
			ClientID:      clientID,
			OIDCIssuerURL: issuer,
		}, auth.AdmitAll())
		if err != nil {
			t.Fatalf("initAuthorizer() unexpected error: %v", err)
		}

		ctx := metadata.NewIncomingContext(t.Context(), metadata.Pairs("authorization", "Bearer "+signToken(t, issuer, clientID)))
		email, _, err := authorizer.AuthenticateUserFromContext(ctx)
		if err != nil {
			t.Fatalf("AuthenticateUserFromContext() error = %v, want nil", err)
		}
		if email != "dex-user@example.com" {
			t.Errorf("AuthenticateUserFromContext() email = %q, want %q", email, "dex-user@example.com")
		}
	})

	t.Run("skips JWKS validator when no allowed audiences are configured", func(t *testing.T) {
		var fetched atomic.Bool
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			fetched.Store(true)
			w.WriteHeader(http.StatusInternalServerError)
		}))
		defer srv.Close()

		authorizer, err := initAuthorizer(t.Context(), &Config{
			IAPIssuer: srv.URL,
			JWKSURL:   srv.URL + "/keys",
		}, oauth2.Config{
			MockAuth:      true,
			OIDCIssuerURL: srv.URL,
		}, auth.AdmitAll())
		if err != nil {
			t.Fatalf("initAuthorizer() unexpected error: %v", err)
		}
		ctx := metadata.NewIncomingContext(t.Context(), metadata.Pairs("authorization", "Bearer "+signToken(t, srv.URL, "some-client")))
		if _, _, err := authorizer.AuthenticateUserFromContext(ctx); err == nil {
			t.Fatal("AuthenticateUserFromContext() expected error with no JWKS validator, got nil")
		}
		if fetched.Load() {
			t.Error("unexpected JWKS fetch when no allowed audiences are configured")
		}
	})
}
