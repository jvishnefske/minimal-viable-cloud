package main

import (
	"context"
	"fmt"
	"log"
	"net/http"
	"os"
	"time"

	"connectrpc.com/connect"
	"connectrpc.com/otelconnect"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/trace"

	intervalv1 "github.com/minimal-viable-cloud/services/gen/interval/v1"
	"github.com/minimal-viable-cloud/services/gen/interval/v1/intervalv1connect"
	timev1 "github.com/minimal-viable-cloud/services/gen/time/v1"
	"github.com/minimal-viable-cloud/services/gen/time/v1/timev1connect"
	"github.com/minimal-viable-cloud/services/internal/app"
	"github.com/minimal-viable-cloud/services/internal/serviceurl"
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
	app.Main(run)
}

// run serves the interval service until ctx is done; the configuration comes from the environment.
func run(ctx context.Context) error {
	osDistro, serviceName := app.Identity("time-interval-server")
	interceptor, stopTracing, err := app.Tracing(ctx, serviceName, otelconnect.WithTrustRemote())
	if err != nil {
		return err
	}
	defer stopTracing()

	timeServerURL, err := serviceurl.FromEnv(serviceurl.Spec{
		AddrEnv:      "TIME_SERVER_ADDR",
		SchemeEnv:    "TIME_SERVER_SCHEME",
		LegacyURLEnv: "TIME_SERVER_URL",
		DefaultAddr:  "time-server:8080",
	})
	if err != nil {
		return fmt.Errorf("resolve time-server address: %w", err)
	}

	hostname, _ := os.Hostname()
	svc := &intervalServer{
		osDistro:   osDistro,
		hostname:   hostname,
		timeClient: timev1connect.NewTimeServiceClient(http.DefaultClient, timeServerURL, connect.WithInterceptors(interceptor)),
	}
	path, handler := intervalv1connect.NewTimeIntervalServiceHandler(svc, connect.WithInterceptors(interceptor))
	name := "time-interval-server (" + serviceName + ") -> time-server " + timeServerURL
	return app.Serve(ctx, name, ":8081", path, handler)
}
