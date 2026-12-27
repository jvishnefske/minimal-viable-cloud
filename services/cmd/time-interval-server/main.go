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
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/trace"
	"golang.org/x/net/http2"
	"golang.org/x/net/http2/h2c"

	intervalv1 "github.com/minimal-viable-cloud/services/gen/interval/v1"
	"github.com/minimal-viable-cloud/services/gen/interval/v1/intervalv1connect"
	timev1 "github.com/minimal-viable-cloud/services/gen/time/v1"
	"github.com/minimal-viable-cloud/services/gen/time/v1/timev1connect"
	"github.com/minimal-viable-cloud/services/internal/serviceurl"
	"github.com/minimal-viable-cloud/services/internal/telemetry"
)

type intervalServer struct {
	osDistro   string
	hostname   string
	timeClient timev1connect.TimeServiceClient
}

func (s *intervalServer) GetInterval(
	ctx context.Context,
	req *connect.Request[intervalv1.GetIntervalRequest],
) (*connect.Response[intervalv1.GetIntervalResponse], error) {
	delayMs := req.Msg.GetDelayMs()
	if delayMs <= 0 {
		delayMs = 50
	}

	tracer := otel.Tracer("time-interval-server")
	span := trace.SpanFromContext(ctx)
	span.SetAttributes(
		attribute.String("os.distro", s.osDistro),
		attribute.Int64("interval.requested_delay_ms", delayMs),
	)

	startResp, err := s.timeClient.GetTime(ctx, connect.NewRequest(&timev1.GetTimeRequest{}))
	if err != nil {
		return nil, fmt.Errorf("fetch start time: %w", err)
	}

	_, waitSpan := tracer.Start(ctx, "wait-interval",
		trace.WithAttributes(
			attribute.Int64("delay_ms", delayMs),
			attribute.String("os.distro", s.osDistro),
		),
	)
	select {
	case <-time.After(time.Duration(delayMs) * time.Millisecond):
	case <-ctx.Done():
		waitSpan.End()
		return nil, ctx.Err()
	}
	waitSpan.End()

	endResp, err := s.timeClient.GetTime(ctx, connect.NewRequest(&timev1.GetTimeRequest{}))
	if err != nil {
		return nil, fmt.Errorf("fetch end time: %w", err)
	}

	startTime := startResp.Msg.GetCurrentTime().AsTime()
	endTime := endResp.Msg.GetCurrentTime().AsTime()
	durationMs := endTime.Sub(startTime).Milliseconds()

	span.SetAttributes(attribute.Int64("interval.duration_ms", durationMs))
	log.Printf("GetInterval os=%s duration_ms=%d trace_id=%s",
		s.osDistro, durationMs, span.SpanContext().TraceID().String())

	return connect.NewResponse(&intervalv1.GetIntervalResponse{
		StartTime:          startResp.Msg.GetCurrentTime(),
		EndTime:            endResp.Msg.GetCurrentTime(),
		DurationMs:         durationMs,
		OsDistro:           s.osDistro,
		TimeServerHost:     endResp.Msg.GetHostname(),
		IntervalServerHost: s.hostname,
	}), nil
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	if err := run(ctx); err != nil {
		log.Fatal(err)
	}
}

// run serves the interval service until ctx is done; the configuration comes from the environment.
func run(ctx context.Context) error {

	osDistro := os.Getenv("OS_DISTRO")
	if osDistro == "" {
		osDistro = "unknown"
	}
	serviceName := os.Getenv("OTEL_SERVICE_NAME")
	if serviceName == "" {
		serviceName = "time-interval-server-" + osDistro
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

	timeServerURL, err := serviceurl.FromEnv(serviceurl.Spec{
		AddrEnv:      "TIME_SERVER_ADDR",
		SchemeEnv:    "TIME_SERVER_SCHEME",
		LegacyURLEnv: "TIME_SERVER_URL",
		DefaultAddr:  "time-server:8080",
	})
	if err != nil {
		return fmt.Errorf("resolve time-server address: %w", err)
	}

	timeClient := timev1connect.NewTimeServiceClient(
		http.DefaultClient,
		timeServerURL,
		connect.WithInterceptors(otelInterceptor),
	)

	hostname, _ := os.Hostname()
	svc := &intervalServer{
		osDistro:   osDistro,
		hostname:   hostname,
		timeClient: timeClient,
	}

	mux := http.NewServeMux()
	path, handler := intervalv1connect.NewTimeIntervalServiceHandler(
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
		addr = ":8081"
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

	log.Printf("time-interval-server (%s) listening on %s -> time-server %s",
		serviceName, ln.Addr(), timeServerURL)
	if err := srv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
		return fmt.Errorf("serve: %w", err)
	}
	return nil
}
