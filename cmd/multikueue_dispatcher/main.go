// Copyright 2026 Google LLC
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

// Command multikueue_dispatcher runs the standalone, Kueue-native External MultiKueue
// Dispatcher daemon with Lease leader election, health probes, and Prometheus metrics.
package main

import (
	"context"
	"errors"
	"flag"
	"io"
	"log/slog"
	"os"
	"os/signal"
	"syscall"

	dispatcher "xmanager_cloud/pkg/multikueue_dispatcher"

	"github.com/go-logr/logr"
	"k8s.io/client-go/rest"
	ctrl "sigs.k8s.io/controller-runtime"
)

func runWith(args []string, logOut io.Writer, getConfig func() (*rest.Config, error), opts dispatcher.RuntimeOptions) int {
	logger := slog.New(slog.NewJSONHandler(logOut, nil))
	slog.SetDefault(logger)
	ctrl.SetLogger(logr.FromSlogHandler(logger.Handler()))
	fail := func(msg string, err error, code int) int {
		logger.Error(msg, "error", err)
		return code
	}
	cfg, err := dispatcher.ParseFlags(args)
	if errors.Is(err, flag.ErrHelp) {
		return 0
	}
	if err != nil {
		return fail("invalid dispatcher configuration", err, 2)
	}
	restCfg, err := getConfig()
	if err != nil {
		return fail("load Kubernetes REST config", err, 1)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	opts.Logger = logger
	rt, err := dispatcher.NewRuntime(ctx, restCfg, cfg, opts)
	if err != nil {
		return fail("initialize dispatcher runtime", err, 1)
	}
	defer func() {
		if closeErr := rt.Close(); closeErr != nil {
			logger.Error("close dispatcher runtime", "error", closeErr)
		}
	}()
	logger.Info("starting external MultiKueue dispatcher", "dispatcherName", cfg.DispatcherName, "orderingMode", cfg.OrderingMode)
	if err := rt.Start(ctx); err != nil && !errors.Is(err, context.Canceled) {
		return fail("dispatcher runtime exited with error", err, 1)
	}
	return 0
}

func defaultRuntimeOptions() dispatcher.RuntimeOptions {
	return dispatcher.RuntimeOptions{
		Setup: dispatcher.NewReconcilerSetup(dispatcher.Collaborators{}),
	}
}

func main() {
	os.Exit(runWith(os.Args[1:], os.Stderr, ctrl.GetConfig, defaultRuntimeOptions()))
}
