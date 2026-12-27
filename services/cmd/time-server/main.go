package main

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

	"connectrpc.com/connect"
	"connectrpc.com/otelconnect"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/trace"
	"golang.org/x/net/http2"
	"golang.org/x/net/http2/h2c"
	"google.golang.org/protobuf/types/known/timestamppb"

	timev1 "github.com/minimal-viable-cloud/services/gen/time/v1"
	"github.com/minimal-viable-cloud/services/gen/time/v1/timev1connect"
	"github.com/minimal-viable-cloud/services/internal/telemetry"
)

type timeServer struct {
	osDistro string
	hostname string
}

func (s *timeServer) GetTime(
	ctx context.Context,
	req *connect.Request[timev1.GetTimeRequest],
) (*connect.Response[timev1.GetTimeResponse], error) {
	now := time.Now().UTC()
	span := trace.SpanFromContext(ctx)
	span.SetAttributes(
		attribute.String("os.distro", s.osDistro),
		attribute.String("time.utc", now.Format(time.RFC3339Nano)),
	)

	log.Printf("GetTime called os=%s time=%s trace_id=%s",
		s.osDistro, now.Format(time.RFC3339Nano), span.SpanContext().TraceID().String())

	return connect.NewResponse(&timev1.GetTimeResponse{
		CurrentTime: timestamppb.New(now),
		OsDistro:    s.osDistro,
		Hostname:    s.hostname,
	}), nil
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	if err := run(ctx); err != nil {
		log.Fatal(err)
	}
}

// run serves the time service until ctx is done; the configuration comes from the environment.
func run(ctx context.Context) error {
	osDistro := os.Getenv("OS_DISTRO")
	if osDistro == "" {
		osDistro = "unknown"
	}
	serviceName := os.Getenv("OTEL_SERVICE_NAME")
	if serviceName == "" {
		serviceName = "time-server-" + osDistro
	}

	shutdown, err := telemetry.InitTracer(ctx, serviceName)
	if err != nil {
		return fmt.Errorf("init tracer: %w", err)
	}
	defer func() {
		shCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = shutdown(shCtx)
	}()

	otelInterceptor, err := otelconnect.NewInterceptor(otelconnect.WithTrustRemote())
	if err != nil {
		return fmt.Errorf("otelconnect interceptor: %w", err)
	}

	hostname, _ := os.Hostname()
	svc := &timeServer{osDistro: osDistro, hostname: hostname}

	mux := http.NewServeMux()
	path, handler := timev1connect.NewTimeServiceHandler(
		svc,
		connect.WithInterceptors(otelInterceptor),
	)
	mux.Handle(path, handler)
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("ok"))
	})

	addr := os.Getenv("LISTEN_ADDR")
	if addr == "" {
		addr = ":8080"
	}
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		return fmt.Errorf("listen: %w", err)
	}

	srv := &http.Server{
		Handler: h2c.NewHandler(mux, &http2.Server{}),
	}

	go func() {
		<-ctx.Done()
		shCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = srv.Shutdown(shCtx)
	}()

	log.Printf("time-server (%s) listening on %s", serviceName, ln.Addr())
	if err := srv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
		return fmt.Errorf("serve: %w", err)
	}
	return nil
}
