package telemetry

import (
	"net/url"
	"testing"
)

func TestNormalizeOTLPEndpoint(t *testing.T) {
	httpURL := (&url.URL{Scheme: "http", Host: "tempo:4318"}).String()
	httpsURL := (&url.URL{Scheme: "https", Host: "tempo.mvc.svc.cluster.local:4318", Path: "/"}).String()

	tests := []struct {
		name string
		raw  string
		want string
	}{
		{name: "empty defaults to short service name", raw: "", want: "tempo:4318"},
		{name: "whitespace defaults to short service name", raw: "   ", want: "tempo:4318"},
		{name: "bare host:port preserved", raw: "tempo:4318", want: "tempo:4318"},
		{name: "http prefix stripped", raw: httpURL, want: "tempo:4318"},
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
