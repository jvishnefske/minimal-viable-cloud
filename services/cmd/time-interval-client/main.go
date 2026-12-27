package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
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
	"github.com/minimal-viable-cloud/services/internal/serviceurl"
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
	once := flag.Bool("once", false, "Invoke GetInterval once, print JSON result to stdout, flush traces, and exit")
	flag.Parse()

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	if err := run(ctx, *once, os.Stdout); err != nil {
		log.Fatal(err)
	}
}

// run calls GetInterval once (printing the JSON result to out) or, unless once, polls it
// until ctx is done. The configuration comes from the environment.
func run(ctx context.Context, once bool, out io.Writer) error {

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
		return fmt.Errorf("init tracer: %w", err)
	}
	defer func() {
		shCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = shutdown(shCtx)
	}()

	otelInterceptor, err := otelconnect.NewInterceptor()
	if err != nil {
		return fmt.Errorf("otelconnect interceptor: %w", err)
	}

	intervalServerURL, err := serviceurl.FromEnv(serviceurl.Spec{
		AddrEnv:      "TIME_INTERVAL_SERVER_ADDR",
		SchemeEnv:    "TIME_INTERVAL_SERVER_SCHEME",
		LegacyURLEnv: "TIME_INTERVAL_SERVER_URL",
		DefaultAddr:  "time-interval-server:8081",
	})
	if err != nil {
		return fmt.Errorf("resolve time-interval-server address: %w", err)
	}

	client := intervalv1connect.NewTimeIntervalServiceClient(
		http.DefaultClient,
		intervalServerURL,
		connect.WithInterceptors(otelInterceptor),
	)

	delayMs := envInt64("INTERVAL_DELAY_MS", 75)
	pollMs := envInt64("POLL_INTERVAL_MS", 4000)
	tracer := otel.Tracer("time-interval-client")

	callOnce := func() (map[string]any, error) {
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
			return nil, err
		}

		span.SetAttributes(
			attribute.Int64("interval.observed_duration_ms", resp.Msg.GetDurationMs()),
			attribute.String("time_server.host", resp.Msg.GetTimeServerHost()),
		)
		result := map[string]any{
			"os_distro":            resp.Msg.GetOsDistro(),
			"duration_ms":          resp.Msg.GetDurationMs(),
			"start_time":           resp.Msg.GetStartTime().AsTime().Format(time.RFC3339Nano),
			"end_time":             resp.Msg.GetEndTime().AsTime().Format(time.RFC3339Nano),
			"time_server_host":     resp.Msg.GetTimeServerHost(),
			"interval_server_host": resp.Msg.GetIntervalServerHost(),
			"trace_id":             span.SpanContext().TraceID().String(),
		}
		return result, nil
	}

	if once {
		res, err := callOnce()
		if err != nil {
			return fmt.Errorf("GetInterval error: %w", err)
		}
		b, _ := json.Marshal(res)
		_, err = fmt.Fprintln(out, string(b))
		return err
	}

	log.Printf("time-interval-client (%s) polling %s every %dms", serviceName, intervalServerURL, pollMs)
	if res, err := callOnce(); err != nil {
		log.Printf("GetInterval error: %v", err)
	} else {
		log.Printf("GetInterval OK os=%s duration_ms=%v trace_id=%s", res["os_distro"], res["duration_ms"], res["trace_id"])
	}

	ticker := time.NewTicker(time.Duration(pollMs) * time.Millisecond)
	defer ticker.Stop()

	for {
		select {
		case <-ctx.Done():
			return nil
		case <-ticker.C:
			if res, err := callOnce(); err != nil {
				log.Printf("GetInterval error: %v", err)
			} else {
				log.Printf("GetInterval OK os=%s duration_ms=%v trace_id=%s", res["os_distro"], res["duration_ms"], res["trace_id"])
			}
		}
	}
}
