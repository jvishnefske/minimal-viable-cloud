package main

import (
	"context"
	"log"
	"os"
	"time"

	"connectrpc.com/connect"
	"connectrpc.com/otelconnect"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/protobuf/types/known/timestamppb"

	timev1 "github.com/minimal-viable-cloud/services/gen/time/v1"
	"github.com/minimal-viable-cloud/services/gen/time/v1/timev1connect"
	"github.com/minimal-viable-cloud/services/internal/app"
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
	app.Main(run)
}

// run serves the time service until ctx is done; the configuration comes from the environment.
func run(ctx context.Context) error {
	osDistro, serviceName := app.Identity("time-server")
	interceptor, stopTracing, err := app.Tracing(ctx, serviceName, otelconnect.WithTrustRemote())
	if err != nil {
		return err
	}
	defer stopTracing()

	hostname, _ := os.Hostname()
	path, handler := timev1connect.NewTimeServiceHandler(
		&timeServer{osDistro: osDistro, hostname: hostname},
		connect.WithInterceptors(interceptor),
	)
	return app.Serve(ctx, "time-server ("+serviceName+")", ":8080", path, handler)
}
