package main

import (
	"context"
	"log"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"syscall"
	"time"

	"connectrpc.com/connect"
	"connectrpc.com/otelconnect"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/trace"

	intervalv1 "github.com/minimal-viable-cloud/services/gen/interval/v1"
	"github.com/minimal-viable-cloud/services/gen/interval/v1/intervalv1connect"
	"github.com/minimal-viable-cloud/services/internal/telemetry"
)

func envInt64(key string, fallback int64) int64 {
	v := os.Getenv(key)
	if v == "" {
		return fallback
	}
	n, err := strconv.ParseInt(v, 10, 64)
	if err != nil {
		return fallback
	}
	return n
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	osDistro := os.Getenv("OS_DISTRO")
	if osDistro == "" {
		osDistro = "unknown"
	}
	serviceName := os.Getenv("OTEL_SERVICE_NAME")
	if serviceName == "" {
		serviceName = "time-interval-client-" + osDistro
	}

	shutdown, err := telemetry.InitTracer(ctx, serviceName)
	if err != nil {
		log.Fatalf("init tracer: %v", err)
	}
	defer func() {
		shCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = shutdown(shCtx)
	}()

	otelInterceptor, err := otelconnect.NewInterceptor()
	if err != nil {
		log.Fatalf("otelconnect interceptor: %v", err)
	}

	intervalServerURL := os.Getenv("TIME_INTERVAL_SERVER_URL")
	if intervalServerURL == "" {
		intervalServerURL = "http://time-interval-server:8081"
	}

	client := intervalv1connect.NewTimeIntervalServiceClient(
		http.DefaultClient,
		intervalServerURL,
		connect.WithInterceptors(otelInterceptor),
	)

	delayMs := envInt64("INTERVAL_DELAY_MS", 75)
	pollMs := envInt64("POLL_INTERVAL_MS", 4000)
	tracer := otel.Tracer("time-interval-client")

	callOnce := func() {
		reqCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
		defer cancel()

		reqCtx, span := tracer.Start(reqCtx, "request-time-interval",
			trace.WithAttributes(
				attribute.String("os.distro", osDistro),
				attribute.Int64("interval.delay_ms", delayMs),
			),
		)
		defer span.End()

		resp, err := client.GetInterval(reqCtx, connect.NewRequest(&intervalv1.GetIntervalRequest{
			DelayMs: delayMs,
		}))
		if err != nil {
			span.RecordError(err)
			span.SetStatus(codes.Error, err.Error())
			log.Printf("GetInterval error: %v", err)
			return
		}

		span.SetAttributes(
			attribute.Int64("interval.observed_duration_ms", resp.Msg.GetDurationMs()),
			attribute.String("time_server.host", resp.Msg.GetTimeServerHost()),
		)
		log.Printf("GetInterval OK os=%s duration_ms=%d start=%s end=%s trace_id=%s",
			resp.Msg.GetOsDistro(),
			resp.Msg.GetDurationMs(),
			resp.Msg.GetStartTime().AsTime().Format(time.RFC3339Nano),
			resp.Msg.GetEndTime().AsTime().Format(time.RFC3339Nano),
			span.SpanContext().TraceID().String(),
		)
	}

	log.Printf("time-interval-client (%s) polling %s every %dms", serviceName, intervalServerURL, pollMs)
	callOnce()

	ticker := time.NewTicker(time.Duration(pollMs) * time.Millisecond)
	defer ticker.Stop()

	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			callOnce()
		}
	}
}
