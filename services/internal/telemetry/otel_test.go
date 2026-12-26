package telemetry

import (
	"net/url"
	"testing"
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
