package telemetry

import (
	"context"
	"net/url"
	"testing"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/propagation"

	"github.com/minimal-viable-cloud/services/internal/testenv"
)

const testTempoEndpoint = "tempo:4318"

func TestNormalizeOTLPEndpoint(t *testing.T) {
	httpURL := (&url.URL{Scheme: "http", Host: testTempoEndpoint}).String()
	httpsURL := (&url.URL{Scheme: "https", Host: "tempo.mvc.svc.cluster.local:4318", Path: "/"}).String()

	tests := []struct {
		name string
		raw  string
		want string
	}{
		{name: "empty defaults to short service name", raw: "", want: testTempoEndpoint},
		{name: "whitespace defaults to short service name", raw: "   ", want: testTempoEndpoint},
		{name: "bare host:port preserved", raw: testTempoEndpoint, want: testTempoEndpoint},
		{name: "http prefix stripped", raw: httpURL, want: testTempoEndpoint},
		{name: "https prefix and trailing slash stripped", raw: httpsURL, want: "tempo.mvc.svc.cluster.local:4318"},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if got := normalizeOTLPEndpoint(tc.raw); got != tc.want {
				t.Errorf("normalizeOTLPEndpoint(%q) = %q, want %q", tc.raw, got, tc.want)
			}
		})
	}
}

func TestInitTracerExportsToTheConfiguredEndpoint(t *testing.T) {
	sink := testenv.NewOTLPSink(t)
	t.Setenv("OS_DISTRO", "")
	shutdown, err := InitTracer(context.Background(), "telemetry-test")
	if err != nil {
		t.Fatalf("InitTracer: %v", err)
	}
	carrier := propagation.MapCarrier{}
	ctx, span := otel.Tracer("telemetry-test").Start(context.Background(), "unit")
	otel.GetTextMapPropagator().Inject(ctx, carrier)
	span.End()
	if _, ok := carrier["traceparent"]; !ok {
		t.Errorf("no traceparent header injected: %v", carrier)
	}
	if err := shutdown(context.Background()); err != nil {
		t.Fatalf("shutdown: %v", err)
	}
	if sink.Exports() == 0 {
		t.Fatal("the span was not exported to the sink")
	}
}
