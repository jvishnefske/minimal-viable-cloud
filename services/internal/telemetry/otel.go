package telemetry

import (
	"context"
	"os"
	"strings"
	"time"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	semconv "go.opentelemetry.io/otel/semconv/v1.26.0"
)

// InitTracer initializes an OpenTelemetry TracerProvider exporting via OTLP/HTTP
// and registers W3C TraceContext + Baggage propagators globally.
func InitTracer(ctx context.Context, serviceName string) (func(context.Context) error, error) {
	osDistro := os.Getenv("OS_DISTRO")
	if osDistro == "" {
		osDistro = "unknown"
	}
	hostname, _ := os.Hostname()

	endpoint := normalizeOTLPEndpoint(os.Getenv("OTEL_EXPORTER_OTLP_ENDPOINT"))

	exporter, err := otlptracehttp.New(
		ctx,
		otlptracehttp.WithEndpoint(endpoint),
		otlptracehttp.WithInsecure(),
	)
	if err != nil {
		return nil, err
	}

	res, err := resource.New(
		ctx,
		resource.WithAttributes(
			semconv.ServiceName(serviceName),
			attribute.String("os.distro", osDistro),
			attribute.String("host.name", hostname),
			attribute.String("deployment.environment", "minimal-viable-cloud"),
		),
	)
	if err != nil {
		return nil, err
	}

	tp := sdktrace.NewTracerProvider(
		sdktrace.WithBatcher(exporter, sdktrace.WithBatchTimeout(1*time.Second)),
		sdktrace.WithResource(res),
		sdktrace.WithSampler(sdktrace.AlwaysSample()),
	)

	otel.SetTracerProvider(tp)
	otel.SetTextMapPropagator(propagation.NewCompositeTextMapPropagator(
		propagation.TraceContext{},
		propagation.Baggage{},
	))

	return tp.Shutdown, nil
}

func normalizeOTLPEndpoint(raw string) string {
	endpoint := strings.TrimSpace(raw)
	if endpoint == "" {
		return "tempo:4318"
	}
	if scheme, rest, ok := strings.Cut(endpoint, "://"); ok {
		if strings.EqualFold(scheme, "http") || strings.EqualFold(scheme, "https") {
			endpoint = rest
		}
	}
	return strings.TrimRight(endpoint, "/")
}
