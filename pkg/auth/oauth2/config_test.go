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

package oauth2

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/google/go-cmp/cmp"
)

func TestGetEnvOrFile(t *testing.T) {
	tmpDir := t.TempDir()

	t.Run("Default fallback", func(t *testing.T) {
		val, err := getEnvOrFile("TEST_KEY_NOT_EXIST", "my-default-value")
		if err != nil {
			t.Errorf("Unexpected error: %v", err)
		}
		if val != "my-default-value" {
			t.Errorf("Expected 'my-default-value', got %q", val)
		}
	})

	t.Run("Literal environment value", func(t *testing.T) {
		t.Setenv("TEST_LITERAL_KEY", "literal-secret-123")

		val, err := getEnvOrFile("TEST_LITERAL_KEY", "def")
		if err != nil {
			t.Errorf("Unexpected error: %v", err)
		}
		if val != "literal-secret-123" {
			t.Errorf("Expected 'literal-secret-123', got %q", val)
		}
	})

	t.Run("File suffix env value", func(t *testing.T) {
		secretPath := filepath.Join(tmpDir, "secret_file_suffix")
		err := os.WriteFile(secretPath, []byte("  secret-from-suffix-file  \n"), 0600)
		if err != nil {
			t.Fatalf("Failed to write temporary secret file: %v", err)
		}

		t.Setenv("TEST_SUFFIX_KEY_FILE", secretPath)

		val, err := getEnvOrFile("TEST_SUFFIX_KEY", "def")
		if err != nil {
			t.Errorf("Unexpected error: %v", err)
		}
		if val != "secret-from-suffix-file" {
			t.Errorf("Expected 'secret-from-suffix-file', got %q", val)
		}
	})

	t.Run("Literal key pointing to a file path", func(t *testing.T) {
		secretPath := filepath.Join(tmpDir, "secret_file_literal")
		err := os.WriteFile(secretPath, []byte("secret-from-literal-path"), 0600)
		if err != nil {
			t.Fatalf("Failed to write temporary secret file: %v", err)
		}

		t.Setenv("TEST_LITERAL_PATH_KEY", secretPath)

		val, err := getEnvOrFile("TEST_LITERAL_PATH_KEY", "def")
		if err != nil {
			t.Errorf("Unexpected error: %v", err)
		}
		if val != "secret-from-literal-path" {
			t.Errorf("Expected 'secret-from-literal-path', got %q", val)
		}
	})

	t.Run("File suffix env value read failure", func(t *testing.T) {
		t.Setenv("TEST_SUFFIX_KEY_FILE", "/nonexistent/path/to/secret")

		_, err := getEnvOrFile("TEST_SUFFIX_KEY", "def")
		if err == nil {
			t.Error("Expected error due to nonexistent file, got nil")
		}
	})

	t.Run("Literal key pointing to a file path read failure", func(t *testing.T) {
		// Create a directory, which will succeed os.Stat but fail os.ReadFile
		dirPath := filepath.Join(tmpDir, "secret_dir_literal")
		err := os.Mkdir(dirPath, 0755)
		if err != nil {
			t.Fatalf("Failed to create temporary directory: %v", err)
		}

		t.Setenv("TEST_LITERAL_DIR_KEY", dirPath)

		_, err = getEnvOrFile("TEST_LITERAL_DIR_KEY", "def")
		if err == nil {
			t.Error("Expected error due to directory path read failure, got nil")
		}
	})
}

func TestLoadConfig(t *testing.T) {
	t.Setenv("PORT", "9090")
	t.Setenv("MOCK_AUTH", "false")
	t.Setenv("DISABLE_AUTHENTICATION", "false")
	t.Setenv("JWT_SECRET", "this-is-a-sufficiently-long-jwt-secret-value")
	t.Setenv("ALLOWED_DOMAINS", "company.com, google.com")
	t.Setenv("ALLOWED_EMAILS", "a@b.com b@c.com")
	t.Setenv("ALLOWED_ORIGINS", "http://org1.com,http://org2.com")
	t.Setenv("CLIENT_ID", "my-client")
	t.Setenv("CLIENT_SECRET", "my-secret")

	cfg, err := LoadConfig()
	if err != nil {
		t.Fatalf("LoadConfig() failed unexpectedly: %v", err)
	}
	if cfg.Port != "9090" {
		t.Errorf("Expected Port 9090, got %q", cfg.Port)
	}
	if cfg.MockAuth {
		t.Error("Expected MockAuth false")
	}
	if cfg.DisableAuthentication {
		t.Error("Expected DisableAuthentication false")
	}
	if len(cfg.AllowedDomains) != 2 || cfg.AllowedDomains[0] != "company.com" || cfg.AllowedDomains[1] != "google.com" {
		t.Errorf("Expected AllowedDomains [company.com, google.com], got %v", cfg.AllowedDomains)
	}
	if len(cfg.AllowedEmails) != 2 || cfg.AllowedEmails[0] != "a@b.com" || cfg.AllowedEmails[1] != "b@c.com" {
		t.Errorf("Expected AllowedEmails [a@b.com, b@c.com], got %v", cfg.AllowedEmails)
	}
	if len(cfg.AllowedOrigins) != 2 || cfg.AllowedOrigins[0] != "http://org1.com" || cfg.AllowedOrigins[1] != "http://org2.com" {
		t.Errorf("Expected AllowedOrigins [http://org1.com, http://org2.com], got %v", cfg.AllowedOrigins)
	}
}

func TestLoadConfig_JWTSecretValidation(t *testing.T) {
	const longSecret = "this-is-a-sufficiently-long-jwt-secret-value" // >= 32 bytes

	tests := []struct {
		name      string
		jwtSecret string
		wantErr   bool
	}{
		{name: "auth enabled, missing secret", jwtSecret: "", wantErr: true},
		{name: "auth enabled, secret too short", jwtSecret: "short-secret", wantErr: true},
		{name: "auth enabled, secret long enough", jwtSecret: longSecret, wantErr: false},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("MOCK_AUTH", "false")
			t.Setenv("DISABLE_AUTHENTICATION", "false")
			t.Setenv("CLIENT_SECRET", "client-secret")
			t.Setenv("JWT_SECRET", tc.jwtSecret)
			if _, err := LoadConfig(); (err != nil) != tc.wantErr {
				t.Fatalf("LoadConfig() error = %v, wantErr %v", err, tc.wantErr)
			}
		})
	}
}

func TestParseCommaSpaceSeparated(t *testing.T) {
	tests := []struct {
		name     string
		input    string
		expected []string
	}{
		{
			name:     "Empty input",
			input:    "",
			expected: nil,
		},
		{
			name:     "Whitespace only",
			input:    "   ",
			expected: nil,
		},
		{
			name:     "Commas only",
			input:    ",,,",
			expected: nil,
		},
		{
			name:     "Whitespace and commas only",
			input:    " , ,   ",
			expected: nil,
		},
		{
			name:     "Comma separated",
			input:    "a,b,c",
			expected: []string{"a", "b", "c"},
		},
		{
			name:     "Space separated",
			input:    "a b c",
			expected: []string{"a", "b", "c"},
		},
		{
			name:     "Mixed separated with extra spaces",
			input:    " a, b,  c d,e ",
			expected: []string{"a", "b", "c", "d", "e"},
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got := parseCommaSpaceSeparated(tc.input)
			if len(got) != len(tc.expected) {
				t.Fatalf("Expected length %d, got %d (expected %v, got %v)", len(tc.expected), len(got), tc.expected, got)
			}
			for i := range got {
				if got[i] != tc.expected[i] {
					t.Errorf("At index %d: expected %q, got %q", i, tc.expected[i], got[i])
				}
			}
		})
	}
}

func TestLoadConfig_OIDCIssuer(t *testing.T) {
	const validJWT = "this-is-a-valid-length-jwt-secret-key-32bytes"

	tests := []struct {
		name              string
		env               map[string]string
		wantAuthURL       string
		wantTokenURL      string
		wantAPIURL        string
		wantClientID      string
		wantClientSecret  string
		wantOIDCIssuerURL string
	}{
		{
			name: "default Google endpoints when OIDC_ISSUER_URL unset",
			env: map[string]string{
				"JWT_SECRET":    validJWT,
				"CLIENT_SECRET": "test-secret",
				"CLIENT_ID":     "test-client",
			},
			wantAuthURL:       "https://accounts.google.com/o/oauth2/v2/auth",
			wantTokenURL:      "https://oauth2.googleapis.com/token",
			wantAPIURL:        "https://openidconnect.googleapis.com/v1/userinfo",
			wantClientID:      "test-client",
			wantClientSecret:  "test-secret",
			wantOIDCIssuerURL: "",
		},
		{
			name: "derive endpoints from OIDC_ISSUER_URL without trailing slash",
			env: map[string]string{
				"JWT_SECRET":      validJWT,
				"CLIENT_SECRET":   "test-secret",
				"OIDC_ISSUER_URL": "http://dex.example.com:5556/dex",
			},
			wantAuthURL:       "http://dex.example.com:5556/dex/auth",
			wantTokenURL:      "http://dex.example.com:5556/dex/token",
			wantAPIURL:        "http://dex.example.com:5556/dex/userinfo",
			wantOIDCIssuerURL: "http://dex.example.com:5556/dex",
		},
		{
			name: "derive endpoints from OIDC_ISSUER_URL with trailing slash",
			env: map[string]string{
				"JWT_SECRET":      validJWT,
				"CLIENT_SECRET":   "test-secret",
				"OIDC_ISSUER_URL": "http://dex.example.com:5556/dex/",
			},
			wantAuthURL:       "http://dex.example.com:5556/dex/auth",
			wantTokenURL:      "http://dex.example.com:5556/dex/token",
			wantAPIURL:        "http://dex.example.com:5556/dex/userinfo",
			wantOIDCIssuerURL: "http://dex.example.com:5556/dex/",
		},
		{
			name: "explicit AUTH_URL and TOKEN_URL override derived OIDC URLs",
			env: map[string]string{
				"JWT_SECRET":      validJWT,
				"CLIENT_SECRET":   "test-secret",
				"OIDC_ISSUER_URL": "http://dex.example.com:5556/dex",
				"AUTH_URL":        "http://custom.auth/authorize",
				"TOKEN_URL":       "http://custom.token/token",
				"API_URL":         "http://custom.userinfo/userinfo",
			},
			wantAuthURL:       "http://custom.auth/authorize",
			wantTokenURL:      "http://custom.token/token",
			wantAPIURL:        "http://custom.userinfo/userinfo",
			wantOIDCIssuerURL: "http://dex.example.com:5556/dex",
		},
		{
			name: "OIDC_CLIENT_ID fallback when CLIENT_ID is unset",
			env: map[string]string{
				"JWT_SECRET":     validJWT,
				"CLIENT_SECRET":  "test-secret",
				"OIDC_CLIENT_ID": "dex-client-id",
			},
			wantClientID:     "dex-client-id",
			wantClientSecret: "test-secret",
			wantAuthURL:      "https://accounts.google.com/o/oauth2/v2/auth",
			wantTokenURL:     "https://oauth2.googleapis.com/token",
			wantAPIURL:       "https://openidconnect.googleapis.com/v1/userinfo",
		},
		{
			name: "CLIENT_ID takes precedence over OIDC_CLIENT_ID",
			env: map[string]string{
				"JWT_SECRET":     validJWT,
				"CLIENT_SECRET":  "test-secret",
				"CLIENT_ID":      "primary-client-id",
				"OIDC_CLIENT_ID": "dex-client-id",
			},
			wantClientID:     "primary-client-id",
			wantClientSecret: "test-secret",
			wantAuthURL:      "https://accounts.google.com/o/oauth2/v2/auth",
			wantTokenURL:     "https://oauth2.googleapis.com/token",
			wantAPIURL:       "https://openidconnect.googleapis.com/v1/userinfo",
		},
		{
			name: "OIDC_CLIENT_SECRET fallback when CLIENT_SECRET is unset",
			env: map[string]string{
				"JWT_SECRET":         validJWT,
				"OIDC_CLIENT_SECRET": "dex-secret-fallback",
			},
			wantClientSecret: "dex-secret-fallback",
			wantAuthURL:      "https://accounts.google.com/o/oauth2/v2/auth",
			wantTokenURL:     "https://oauth2.googleapis.com/token",
			wantAPIURL:       "https://openidconnect.googleapis.com/v1/userinfo",
		},
		{
			name: "CLIENT_SECRET takes precedence over OIDC_CLIENT_SECRET",
			env: map[string]string{
				"JWT_SECRET":         validJWT,
				"CLIENT_SECRET":      "primary-secret",
				"OIDC_CLIENT_SECRET": "dex-secret-fallback",
			},
			wantClientSecret: "primary-secret",
			wantAuthURL:      "https://accounts.google.com/o/oauth2/v2/auth",
			wantTokenURL:     "https://oauth2.googleapis.com/token",
			wantAPIURL:       "https://openidconnect.googleapis.com/v1/userinfo",
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			for k, v := range tc.env {
				t.Setenv(k, v)
			}
			cfg, err := LoadConfig()
			if err != nil {
				t.Fatalf("LoadConfig() failed unexpectedly: %v", err)
			}
			if cfg.AuthURL != tc.wantAuthURL {
				t.Errorf("AuthURL = %q, want %q", cfg.AuthURL, tc.wantAuthURL)
			}
			if cfg.TokenURL != tc.wantTokenURL {
				t.Errorf("TokenURL = %q, want %q", cfg.TokenURL, tc.wantTokenURL)
			}
			if cfg.APIURL != tc.wantAPIURL {
				t.Errorf("APIURL = %q, want %q", cfg.APIURL, tc.wantAPIURL)
			}
			if tc.wantClientID != "" && cfg.ClientID != tc.wantClientID {
				t.Errorf("ClientID = %q, want %q", cfg.ClientID, tc.wantClientID)
			}
			if tc.wantClientSecret != "" && cfg.ClientSecret != tc.wantClientSecret {
				t.Errorf("ClientSecret = %q, want %q", cfg.ClientSecret, tc.wantClientSecret)
			}
			if cfg.OIDCIssuerURL != tc.wantOIDCIssuerURL {
				t.Errorf("OIDCIssuerURL = %q, want %q", cfg.OIDCIssuerURL, tc.wantOIDCIssuerURL)
			}
		})
	}
}

func TestIsNonProdAuth(t *testing.T) {
	tests := []struct {
		name     string
		config   Config
		expected bool
	}{
		{
			name: "Production Google authentication",
			config: Config{
				MockAuth:              false,
				DisableAuthentication: false,
				AuthURL:               "https://accounts.google.com/o/oauth2/v2/auth",
				TokenURL:              "https://oauth2.googleapis.com/token",
				APIURL:                "https://openidconnect.googleapis.com/v1/userinfo",
			},
			expected: false,
		},
		{
			name: "MockAuth active",
			config: Config{
				MockAuth: true,
				AuthURL:  "https://accounts.google.com/o/oauth2/v2/auth",
			},
			expected: true,
		},
		{
			name: "DisableAuthentication active",
			config: Config{
				DisableAuthentication: true,
				AuthURL:               "https://accounts.google.com/o/oauth2/v2/auth",
			},
			expected: true,
		},
		{
			name: "Custom OIDC Issuer (Dex)",
			config: Config{
				OIDCIssuerURL: "http://dex:5556/dex",
				AuthURL:       "http://dex:5556/dex/auth",
			},
			expected: true,
		},
		{
			name: "Google accounts OIDC Issuer",
			config: Config{
				OIDCIssuerURL: "https://accounts.google.com",
				AuthURL:       "https://accounts.google.com/o/oauth2/v2/auth",
			},
			expected: false,
		},
		{
			name: "Localhost AuthURL",
			config: Config{
				AuthURL: "http://localhost:8080/auth",
			},
			expected: true,
		},
		{
			name: "127.0.0.1 AuthURL",
			config: Config{
				AuthURL: "http://127.0.0.1:5556/dex/auth",
			},
			expected: true,
		},
		{
			name: "Dex in AuthURL",
			config: Config{
				AuthURL: "http://dex.auth.svc.cluster.local:5556/dex/auth",
			},
			expected: true,
		},
		{
			name: "Custom external IdP AuthURL",
			config: Config{
				AuthURL: "https://login.company.internal/oauth/authorize",
			},
			expected: true,
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got := tc.config.IsNonProdAuth()
			if got != tc.expected {
				t.Errorf("IsNonProdAuth() = %v, want %v", got, tc.expected)
			}
		})
	}
}

func TestLoadConfigSessionTTL(t *testing.T) {
	t.Setenv("JWT_SECRET", "this-is-a-sufficiently-long-jwt-secret-value")
	for _, tc := range []struct {
		name    string
		value   string
		unset   bool
		want    time.Duration
		wantErr bool
	}{
		{name: "default", unset: true, want: time.Hour},
		{name: "one second", value: "1s", want: time.Second},
		{name: "one week", value: "168h", want: 7 * 24 * time.Hour},
		{name: "thirty days", value: "720h", want: 30 * 24 * time.Hour},
		{name: "empty", value: "", wantErr: true},
		{name: "invalid", value: "one week", wantErr: true},
		{name: "unsupported unit", value: "7d", wantErr: true},
		{name: "zero", value: "0s", wantErr: true},
		{name: "negative", value: "-1h", wantErr: true},
		{name: "subsecond", value: "500ms", wantErr: true},
		{name: "overflow", value: "999999999999h", wantErr: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("SESSION_TTL", tc.value)
			if tc.unset {
				if err := os.Unsetenv("SESSION_TTL"); err != nil {
					t.Fatal(err)
				}
			}
			cfg, err := LoadConfig()
			if tc.wantErr {
				if err == nil || !strings.Contains(err.Error(), "SESSION_TTL") {
					t.Fatalf("LoadConfig() error = %v, want a session lifetime error", err)
				}
				return
			}
			if err != nil {
				t.Fatalf("LoadConfig() failed: %v", err)
			}
			if cfg.SessionTTL != tc.want {
				t.Errorf("SessionTTL = %v, want %v", cfg.SessionTTL, tc.want)
			}
		})
	}
}

func TestLoadConfigCLISessionTTL(t *testing.T) {
	t.Setenv("JWT_SECRET", "this-is-a-sufficiently-long-jwt-secret-value")
	type result struct {
		TTL time.Duration
		Err bool
	}
	for value, want := range map[string]result{
		"1m": {TTL: time.Minute}, "720h": {TTL: 30 * 24 * time.Hour}, "": {Err: true}, "half a day": {Err: true},
		"59s": {Err: true}, "721h": {Err: true}, "-1h": {Err: true},
	} {
		t.Setenv("CLI_SESSION_TTL", value)
		cfg, err := LoadConfig()
		got := result{Err: err != nil}
		if err == nil {
			got.TTL = cfg.CLISessionTTL
		}
		if diff := cmp.Diff(want, got); diff != "" || (err != nil && !strings.Contains(err.Error(), "CLI_SESSION_TTL")) {
			t.Errorf("CLI_SESSION_TTL=%q: LoadConfig() mismatch (-want +got):\n%s\nerror: %v", value, diff, err)
		}
	}
	if err := os.Unsetenv("CLI_SESSION_TTL"); err != nil {
		t.Fatal(err)
	}
	if cfg, err := LoadConfig(); err != nil || cfg.CLISessionTTL != 12*time.Hour {
		t.Errorf("LoadConfig() with CLI_SESSION_TTL unset = %v, %v; want 12h", cfg, err)
	}
}

func TestLoadNonProdOIDCConfig(t *testing.T) {
	clearEnv := func(t *testing.T) {
		t.Helper()
		for _, k := range []string{
			"MOCK_AUTH", "DISABLE_AUTHENTICATION", "IS_NON_PROD_AUTH", "JWT_SECRET",
			"TOKEN_URL", "CLIENT_ID", "OIDC_CLIENT_ID", "CLIENT_SECRET", "OIDC_CLIENT_SECRET",
			"OIDC_USERNAME", "AUTH_USERNAME", "OIDC_PASSWORD", "AUTH_PASSWORD",
		} {
			t.Setenv(k, "")
		}
	}

	t.Run("disabled when IS_NON_PROD_AUTH is false without JWT_SECRET", func(t *testing.T) {
		clearEnv(t)
		got, err := LoadNonProdOIDCConfig()
		if err != nil {
			t.Fatalf("LoadNonProdOIDCConfig() error = %v", err)
		}
		if got.Enabled {
			t.Errorf("Enabled = true, want false")
		}
	})

	t.Run("loads OIDC credentials with OIDC_CLIENT_ID fallback and no JWT_SECRET", func(t *testing.T) {
		clearEnv(t)
		t.Setenv("IS_NON_PROD_AUTH", "true")
		t.Setenv("TOKEN_URL", " http://dex.dex.svc.cluster.local:5556/dex/token ")
		t.Setenv("OIDC_CLIENT_ID", "xmc-client")
		t.Setenv("CLIENT_SECRET", "xmc-secret")
		t.Setenv("OIDC_USERNAME", "study-controller@xmc.local")
		t.Setenv("OIDC_PASSWORD", "password123")

		got, err := LoadNonProdOIDCConfig()
		if err != nil {
			t.Fatalf("LoadNonProdOIDCConfig() error = %v", err)
		}
		want := NonProdOIDCConfig{
			Enabled:      true,
			TokenURL:     "http://dex.dex.svc.cluster.local:5556/dex/token",
			ClientID:     "xmc-client",
			ClientSecret: "xmc-secret",
			Username:     "study-controller@xmc.local",
			Password:     "password123",
		}
		if diff := cmp.Diff(want, got); diff != "" {
			t.Errorf("LoadNonProdOIDCConfig() mismatch (-want +got):\n%s", diff)
		}
	})

	t.Run("returns error when required OIDC env var is missing", func(t *testing.T) {
		for _, tc := range []struct {
			name string
			envs map[string]string
		}{
			{
				name: "missing TOKEN_URL",
				envs: map[string]string{"CLIENT_ID": "id", "CLIENT_SECRET": "sec", "OIDC_USERNAME": "u", "OIDC_PASSWORD": "p"},
			},
			{
				name: "missing CLIENT_ID",
				envs: map[string]string{"TOKEN_URL": "http://dex/token", "CLIENT_SECRET": "sec", "OIDC_USERNAME": "u", "OIDC_PASSWORD": "p"},
			},
			{
				name: "missing CLIENT_SECRET",
				envs: map[string]string{"TOKEN_URL": "http://dex/token", "CLIENT_ID": "id", "OIDC_USERNAME": "u", "OIDC_PASSWORD": "p"},
			},
			{
				name: "missing OIDC_USERNAME",
				envs: map[string]string{"TOKEN_URL": "http://dex/token", "CLIENT_ID": "id", "CLIENT_SECRET": "sec", "OIDC_PASSWORD": "p"},
			},
			{
				name: "missing OIDC_PASSWORD",
				envs: map[string]string{"TOKEN_URL": "http://dex/token", "CLIENT_ID": "id", "CLIENT_SECRET": "sec", "OIDC_USERNAME": "u"},
			},
		} {
			t.Run(tc.name, func(t *testing.T) {
				clearEnv(t)
				t.Setenv("IS_NON_PROD_AUTH", "true")
				for k, v := range tc.envs {
					t.Setenv(k, v)
				}
				if _, err := LoadNonProdOIDCConfig(); err == nil {
					t.Fatal("LoadNonProdOIDCConfig() error = nil, want error")
				}
			})
		}
	})
}
