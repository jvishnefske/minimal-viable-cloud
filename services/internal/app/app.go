// Package app holds what the three service binaries share: signal handling, their
// identity from the environment, tracing setup and the HTTP server lifecycle.
package app

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"connectrpc.com/otelconnect"
	"golang.org/x/net/http2"
	"golang.org/x/net/http2/h2c"

	"github.com/minimal-viable-cloud/services/internal/telemetry"
)

// shutdownTimeout bounds flushing traces and draining HTTP connections on exit.
const shutdownTimeout = 5 * time.Second

// Main runs fn with a context that SIGINT or SIGTERM cancels, and exits with status 1
// if fn fails.
func Main(fn func(context.Context) error) {
	os.Exit(run(fn, syscall.SIGINT, syscall.SIGTERM))
}

func run(fn func(context.Context) error, signals ...os.Signal) int {
	ctx, stop := signal.NotifyContext(context.Background(), signals...)
	defer stop()
	if err := fn(ctx); err != nil {
		log.Print(err)
		return 1
	}
	return 0
}

// Identity is a service's OS_DISTRO (default "unknown") and OTEL_SERVICE_NAME
// (default prefix + "-" + the distro).
func Identity(prefix string) (osDistro, serviceName string) {
	osDistro = os.Getenv("OS_DISTRO")
	if osDistro == "" {
		osDistro = "unknown"
	}
	serviceName = os.Getenv("OTEL_SERVICE_NAME")
	if serviceName == "" {
		serviceName = prefix + "-" + osDistro
	}
	return osDistro, serviceName
}

// Tracing starts exporting traces for serviceName and returns the connect interceptor
// that traces RPCs, and a function that flushes and stops the exporter.
func Tracing(
	ctx context.Context, serviceName string, opts ...otelconnect.Option,
) (*otelconnect.Interceptor, func(), error) {
	shutdown, err := telemetry.InitTracer(ctx, serviceName)
	if err != nil {
		return nil, nil, fmt.Errorf("init tracer: %w", err)
	}
	stop := func() {
		shCtx, cancel := context.WithTimeout(context.Background(), shutdownTimeout)
		defer cancel()
		_ = shutdown(shCtx)
	}
	interceptor, err := otelconnect.NewInterceptor(opts...)
	if err != nil {
		stop()
		return nil, nil, fmt.Errorf("otelconnect interceptor: %w", err)
	}
	return interceptor, stop, nil
}

// Serve serves handler at path, and "ok" at /healthz, over HTTP/1.1 and h2c on
// LISTEN_ADDR (default defaultAddr) until ctx is done.
func Serve(ctx context.Context, name, defaultAddr, path string, handler http.Handler) error {
	mux := http.NewServeMux()
	mux.Handle(path, handler)
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("ok"))
	})

	addr := os.Getenv("LISTEN_ADDR")
	if addr == "" {
		addr = defaultAddr
	}
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		return fmt.Errorf("listen: %w", err)
	}

	srv := &http.Server{Handler: h2c.NewHandler(mux, &http2.Server{})}
	go func() {
		<-ctx.Done()
		shCtx, cancel := context.WithTimeout(context.Background(), shutdownTimeout)
		defer cancel()
		_ = srv.Shutdown(shCtx)
	}()

	log.Printf("%s listening on %s", name, ln.Addr())
	if err := srv.Serve(ln); !errors.Is(err, http.ErrServerClosed) {
		return fmt.Errorf("serve: %w", err)
	}
	return nil
}
