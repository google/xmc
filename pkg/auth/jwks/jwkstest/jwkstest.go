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

// Package jwkstest provides test-only RSA JWKS fixtures and RS256 token signing helpers.
package jwkstest

import (
	"crypto/rand"
	"crypto/rsa"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"

	"xmanager_cloud/pkg/auth/jwks"
)

// Signer holds an ephemeral RSA-2048 key pair and its public JWK representation.
type Signer struct {
	Kid     string
	JWK     jwks.JWK
	privKey *rsa.PrivateKey
}

// NewSigner generates a fresh ephemeral RSA-2048 key pair identified by kid.
func NewSigner(tb testing.TB, kid string) *Signer {
	tb.Helper()
	privKey, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		tb.Fatalf("rsa.GenerateKey() failed: %v", err)
	}
	return &Signer{
		Kid: kid,
		JWK: jwks.JWK{
			Kty: "RSA",
			Alg: "RS256",
			Use: "sig",
			Kid: kid,
			N:   base64.RawURLEncoding.EncodeToString(privKey.PublicKey.N.Bytes()),
			E:   base64.RawURLEncoding.EncodeToString([]byte{1, 0, 1}),
		},
		privKey: privKey,
	}
}

// Sign returns an RS256 JWT carrying s.Kid with a verified email, issuer, and single audience.
func (s *Signer) Sign(tb testing.TB, issuer, audience, email string) string {
	tb.Helper()
	tok := jwt.NewWithClaims(jwt.SigningMethodRS256, &jwks.Claims{
		Email:         email,
		EmailVerified: true,
		RegisteredClaims: jwt.RegisteredClaims{
			Issuer:    issuer,
			Audience:  jwt.ClaimStrings{audience},
			Subject:   "test-sub",
			ExpiresAt: jwt.NewNumericDate(time.Now().Add(time.Hour)),
			IssuedAt:  jwt.NewNumericDate(time.Now().Add(-time.Minute)),
		},
	})
	tok.Header["kid"] = s.Kid
	signed, err := tok.SignedString(s.privKey)
	if err != nil {
		tb.Fatalf("SignedString() failed: %v", err)
	}
	return signed
}

// Handler returns an HTTP handler serving s.JWK and setting fetched to true when invoked.
func (s *Signer) Handler(fetched *atomic.Bool) http.HandlerFunc {
	return func(w http.ResponseWriter, _ *http.Request) {
		if fetched != nil {
			fetched.Store(true)
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(jwks.JWKS{Keys: []jwks.JWK{s.JWK}})
	}
}

// NewServer starts an httptest.Server serving s.JWK at every listed path, returning a per-path
// atomic.Bool tracking whether that path was fetched. The server is closed via tb.Cleanup.
func NewServer(tb testing.TB, s *Signer, paths ...string) (*httptest.Server, map[string]*atomic.Bool) {
	tb.Helper()
	mux := http.NewServeMux()
	fetched := make(map[string]*atomic.Bool, len(paths))
	for _, p := range paths {
		flag := &atomic.Bool{}
		fetched[p] = flag
		mux.HandleFunc(p, s.Handler(flag))
	}
	srv := httptest.NewServer(mux)
	tb.Cleanup(srv.Close)
	return srv, fetched
}
