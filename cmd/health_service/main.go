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
package main

import (
	"context"
	"flag"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"github.com/grpc-ecosystem/grpc-gateway/v2/runtime"
	"google.golang.org/grpc"
	"google.golang.org/grpc/reflection"
	"xmanager_cloud/internal/auth"
	"xmanager_cloud/internal/broadcast"
	"xmanager_cloud/internal/kubernetes/common/constants"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/security/tlsutil"
	"xmanager_cloud/internal/task_queue_redis/redisclient"
	"xmanager_cloud/pkg/auth/jwks"
	"xmanager_cloud/pkg/auth/oauth2"

	"github.com/prometheus/client_golang/prometheus/promhttp"
	cloudidentity "google.golang.org/api/cloudidentity/v1beta1"
	"google.golang.org/api/option"

	spb "xmanager_cloud/api/protos/health"
)

type grpcServerDeps struct {
	grpcServer     *grpc.Server
	listener       net.Listener
	srv            *server
	lazyDB         *HealthServiceLazyDBWrapper
	redisClient    redisclient.Publisher
	pauseScheduler PauseScheduler
}

func (d *grpcServerDeps) Close(ctx context.Context) {
	if d.lazyDB != nil {
		if err := d.lazyDB.Close(); err != nil {
			logging.Error(ctx, "Failed to close lazy database wrapper", "error", err)
		}
	}
	if d.redisClient != nil {
		cleanupCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
		defer cancel()
		if err := d.redisClient.Close(cleanupCtx); err != nil {
			logging.Error(ctx, "Failed to close redis client", "error", err)
		}
	}
	if d.pauseScheduler != nil {
		if err := d.pauseScheduler.Close(); err != nil {
			logging.Error(ctx, "Failed to close pause scheduler", "error", err)
		}
	}
}

func main() {
	flag.Parse()

	logger := logging.NewGCPLogger(slog.LevelInfo, cfg.ProjectID)
	slog.SetDefault(logger)
	ctx := logging.WithLogger(context.Background(), logger)

	cfg, err := LoadConfig()
	if err != nil {
		logging.Fatal(ctx, "Failed to load config", "error", err)
	}

	oauthCfg, err := oauth2.LoadConfig()
	if err != nil {
		logging.Fatal(ctx, "Failed to load OAuth config", "error", err)
	}
	if oauthCfg.GCPProjectID == "" {
		oauthCfg.GCPProjectID = cfg.ProjectID
	}
	authenticator := oauth2.NewAuthenticator(oauthCfg)
	defer authenticator.Close()

	deps := initGRPCServer(ctx, cfg, *oauthCfg, authenticator)
	defer func() {
		cleanupCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		deps.Close(cleanupCtx)
	}()

	go func() {
		logging.Info(ctx, "Health service gRPC starting", "addr", deps.listener.Addr())
		if err := deps.grpcServer.Serve(deps.listener); err != nil {
			logging.Fatal(ctx, "gRPC server failed", "error", err)
		}
	}()

	handler := initGatewayMux(ctx, cfg, authenticator)
	addr := fmt.Sprintf(":%s", cfg.Port)

	httpServer := &http.Server{
		Addr:              addr,
		Handler:           handler,
		ReadHeaderTimeout: 3 * time.Second,
	}

	go func() {
		logging.Info(ctx, "Health service HTTP gateway starting", "addr", addr)
		if err := httpServer.ListenAndServe(); err != nil && err != http.ErrServerClosed {
			logging.Fatal(ctx, "HTTP server failed", "error", err)
		}
	}()

	// Graceful shutdown
	quit := make(chan os.Signal, 1)
	signal.Notify(quit, syscall.SIGINT, syscall.SIGTERM)
	<-quit

	logging.Info(ctx, "Shutting down health service...")
	shutdownCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()

	if err := httpServer.Shutdown(shutdownCtx); err != nil {
		logging.Info(ctx, "Error shutting down HTTP server", "error", err)
	}
	deps.grpcServer.GracefulStop()

	if err := deps.srv.Close(); err != nil {
		logging.Info(ctx, "Error closing server resources", "error", err)
	}

	logging.Info(ctx, "Health service stopped")
}

func initGRPCServer(ctx context.Context, cfg *Config, oauthCfg oauth2.Config, authenticator *oauth2.Authenticator) *grpcServerDeps {
	lis, err := net.Listen("tcp", ":"+cfg.GRPCPort)
	if err != nil {
		logging.Fatal(ctx, "Failed to listen on gRPC port", "error", err)
	}

	transportCreds, err := tlsutil.NewServerCredentials(ctx, cfg.TLSCertFile, cfg.TLSKeyFile)
	if err != nil {
		logging.Fatal(ctx, "Failed to create server credentials", "error", err)
	}

	grpcServer := grpc.NewServer(grpc.Creds(transportCreds))

	lazyDB := NewHealthServiceLazyDBWrapper(cfg.DB, nil)

	var redisPingClient RedisPingClient
	var publisher redisclient.Publisher
	if cfg.RedisAddr != "" {
		redisCfg := redisclient.Config{Addr: cfg.RedisAddr}
		publisher = redisclient.NewPublisher(redisCfg, constants.RedisResumeStream)
		redisPingClient = publisher
	}

	checker, err := NewHealthChecker(HealthCheckerParams{
		Config:      cfg,
		LazyDB:      lazyDB,
		RedisClient: redisPingClient,
	})
	if err != nil {
		logging.Fatal(ctx, "Failed to create health checker", "error", err)
	}

	authorizer, err := initAuthorizer(ctx, cfg, oauthCfg, auth.DeploymentAdmission(authenticator))
	if err != nil {
		logging.Fatal(ctx, "Failed to create authorizer", "error", err)
	}
	guard := NewAdminRoleGuard(AdminRoleGuardParams{
		Authorizer:    authorizer,
		Authenticator: authenticator,
	})
	pauseScheduler := initPauseScheduler(cfg, lazyDB, publisher)
	srv := newServer(cfg, checker, guard, lazyDB, pauseScheduler)
	spb.RegisterHealthServiceServer(grpcServer, srv)
	reflection.Register(grpcServer)

	return &grpcServerDeps{
		grpcServer:     grpcServer,
		listener:       lis,
		srv:            srv,
		lazyDB:         lazyDB,
		redisClient:    publisher,
		pauseScheduler: pauseScheduler,
	}
}

// initPauseScheduler wires the pause scheduler. Redis clients need no lazy wrapper: go-redis does no
// network I/O at construction time, dials on the first command, and reconnects after failures.
func initPauseScheduler(cfg *Config, lazyStorage LazyStorageProvider, taskQueuePublisher redisclient.Publisher) PauseScheduler {
	var broadcastPublisher broadcast.Publisher
	if cfg.RedisAddr != "" {
		broadcastRedisClient := redisclient.NewClient(redisclient.Config{
			Addr: cfg.RedisAddr,
		})
		broadcastPublisher = broadcast.NewPublisher(broadcastRedisClient, constants.RedisPauseStream)
	}

	return NewPauseScheduler(PauseSchedulerParams{
		LazyStorage:         lazyStorage,
		BroadcastPublisher:  broadcastPublisher,
		TaskQueuePublisher:  taskQueuePublisher,
		BatchSize:           cfg.SchedulingResumeBatchSize,
		MaxBacklogThreshold: cfg.SchedulingResumeMaxBacklog,
		CacheTTL:            cfg.CacheTTL,
	})
}

func initGatewayMux(ctx context.Context, cfg *Config, authenticator *oauth2.Authenticator) http.Handler {
	httpTransportCreds, err := tlsutil.NewClientCredentials(ctx, cfg.TLSCertFile, cfg.TLSKeyFile)
	if err != nil {
		logging.Fatal(ctx, "Failed to create client credentials", "error", err)
	}

	gwmux := runtime.NewServeMux(runtime.WithIncomingHeaderMatcher(oauth2.IncomingHeaderMatcher))
	dialOpts := []grpc.DialOption{
		grpc.WithTransportCredentials(httpTransportCreds),
	}
	err = spb.RegisterHealthServiceHandlerFromEndpoint(ctx, gwmux, "localhost:"+cfg.GRPCPort, dialOpts)
	if err != nil {
		logging.Fatal(ctx, "Failed to register gateway", "error", err)
	}

	mux := http.NewServeMux()

	mux.HandleFunc("/healthz", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		w.Write([]byte("OK"))
	})
	mux.HandleFunc("/readyz", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		w.Write([]byte("OK"))
	})
	mux.Handle("/metrics", promhttp.Handler())

	authenticatedGwmux := authenticator.Authenticate(gwmux)

	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/" {
			w.WriteHeader(http.StatusOK)
			w.Write([]byte("OK"))
			return
		}
		authenticatedGwmux.ServeHTTP(w, r)
	})

	return authenticator.SecurityMiddlewares(mux)
}

// initAuthorizer builds the gRPC authorizer. admission must come from the same oauth2.Authenticator
// the HTTP middleware uses, so gRPC and HTTP admit exactly the same principals.
func initAuthorizer(ctx context.Context, cfg *Config, oauthCfg oauth2.Config, admission auth.AdmissionChecker) (auth.AuthorizerInterface, error) {
	idService, err := auth.NewCloudIdentityService(ctx, oauthCfg.IsNonProdAuth(), option.WithScopes(cloudidentity.CloudIdentityGroupsReadonlyScope))
	if err != nil {
		return nil, err
	}

	var audiences []string
	if oauthCfg.ClientID != "" {
		audiences = append(audiences, oauthCfg.ClientID)
	}

	issuer := auth.DefaultIAPIssuer
	var jwksURL string
	if cfg != nil {
		if cfg.IAPIssuer != "" {
			issuer = cfg.IAPIssuer
		}
		jwksURL = cfg.JWKSURL
	}
	if jwksURL == "" && oauthCfg.OIDCIssuerURL != "" {
		jwksURL = fmt.Sprintf("%s/keys", strings.TrimSuffix(oauthCfg.OIDCIssuerURL, "/"))
	}

	authorizer, err := auth.NewAuthorizer(auth.AuthorizerParams{
		IDService:     idService,
		CacheTTL:      10 * time.Minute,
		CacheErrorTTL: time.Minute,
		IAPAudiences:  audiences,
		IAPIssuer:     issuer,
		JWTSecret:     []byte(oauthCfg.JWTSecret),
		Admission:     admission,
	})
	if err != nil {
		return nil, fmt.Errorf("failed to create authorizer: %w", err)
	}
	if jwksURL != "" {
		if len(audiences) == 0 {
			logging.Warn(ctx, "JWKS URL configured without allowed audiences; skipping JWKS validator", "jwks_url", jwksURL)
		} else {
			authorizer.SetJWKSValidator(jwks.NewValidator(jwks.ValidatorConfig{
				JWKSURL:          jwksURL,
				AllowedAudiences: audiences,
				ExpectedIssuer:   issuer,
			}))
		}
	}

	return authorizer, nil
}
