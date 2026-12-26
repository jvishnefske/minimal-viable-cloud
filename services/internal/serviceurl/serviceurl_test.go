package serviceurl

import (
	"net/url"
	"strings"
	"testing"
)

func mapGetenv(env map[string]string) func(string) string {
	return func(k string) string {
		return env[k]
	}
}

func assertBaseURL(t *testing.T, got, wantScheme, wantHost string) {
	t.Helper()
	u, err := url.Parse(got)
	if err != nil {
		t.Fatalf("url.Parse(%q) failed: %v", got, err)
	}
	if u.Scheme != wantScheme {
		t.Errorf("scheme = %q, want %q (full=%q)", u.Scheme, wantScheme, got)
	}
	if u.Host != wantHost {
		t.Errorf("host = %q, want %q (full=%q)", u.Host, wantHost, got)
	}
	if u.Path != "" || u.RawQuery != "" || u.Fragment != "" {
		t.Errorf("unexpected extra URL components in %q", got)
	}
}

func TestResolveValidCases(t *testing.T) {
	spec := Spec{
		AddrEnv:      "TIME_SERVER_ADDR",
		SchemeEnv:    "TIME_SERVER_SCHEME",
		LegacyURLEnv: "TIME_SERVER_URL",
		DefaultAddr:  "time-server:8080",
	}

	legacyFull := (&url.URL{Scheme: DefaultScheme, Host: "time-server.mvc.svc.cluster.local:8080"}).String()
	legacyHTTPS := (&url.URL{Scheme: "https", Host: "time-server.example:8443", Path: "/"}).String()

	tests := []struct {
		name       string
		env        map[string]string
		wantScheme string
		wantHost   string
	}{
		{
			name:       "default short service name and default http scheme",
			env:        map[string]string{},
			wantScheme: "http",
			wantHost:   "time-server:8080",
		},
		{
			name:       "addr env with short service name",
			env:        map[string]string{"TIME_SERVER_ADDR": "time-server:8080"},
			wantScheme: "http",
			wantHost:   "time-server:8080",
		},
		{
			name:       "addr env trims whitespace and supports host without port",
			env:        map[string]string{"TIME_SERVER_ADDR": "  time-server  "},
			wantScheme: "http",
			wantHost:   "time-server",
		},
		{
			name:       "addr env supports ipv6 host:port",
			env:        map[string]string{"TIME_SERVER_ADDR": "[::1]:8080"},
			wantScheme: "http",
			wantHost:   "[::1]:8080",
		},
		{
			name: "scheme env overrides default scheme case-insensitively",
			env: map[string]string{
				"TIME_SERVER_ADDR":   "time-server:8443",
				"TIME_SERVER_SCHEME": "HTTPS",
			},
			wantScheme: "https",
			wantHost:   "time-server:8443",
		},
		{
			name: "addr env takes precedence over legacy url env",
			env: map[string]string{
				"TIME_SERVER_ADDR": "time-server:8080",
				"TIME_SERVER_URL":  legacyHTTPS,
			},
			wantScheme: "http",
			wantHost:   "time-server:8080",
		},
		{
			name:       "legacy url env accepted when addr env unset",
			env:        map[string]string{"TIME_SERVER_URL": legacyFull},
			wantScheme: "http",
			wantHost:   "time-server.mvc.svc.cluster.local:8080",
		},
		{
			name:       "legacy url env trims trailing slash and preserves https",
			env:        map[string]string{"TIME_SERVER_URL": legacyHTTPS},
			wantScheme: "https",
			wantHost:   "time-server.example:8443",
		},
		{
			name:       "legacy url env accepts bare host:port",
			env:        map[string]string{"TIME_SERVER_URL": "time-server:9090"},
			wantScheme: "http",
			wantHost:   "time-server:9090",
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got, err := Resolve(spec, mapGetenv(tc.env))
			if err != nil {
				t.Fatalf("Resolve() unexpected error: %v", err)
			}
			assertBaseURL(t, got, tc.wantScheme, tc.wantHost)
		})
	}
}

func TestResolveRejectsInvalidInput(t *testing.T) {
	spec := Spec{
		AddrEnv:      "TIME_INTERVAL_SERVER_ADDR",
		SchemeEnv:    "TIME_INTERVAL_SERVER_SCHEME",
		LegacyURLEnv: "TIME_INTERVAL_SERVER_URL",
		DefaultAddr:  "time-interval-server:8081",
	}

	withScheme := (&url.URL{Scheme: DefaultScheme, Host: "time-interval-server:8081"}).String()
	ftpURL := (&url.URL{Scheme: "ftp", Host: "time-interval-server:8081"}).String()
	withPath := (&url.URL{Scheme: "https", Host: "time-interval-server:8081", Path: "/api"}).String()
	withQuery := (&url.URL{Scheme: "https", Host: "time-interval-server:8081", RawQuery: "a=1"}).String()

	tests := []struct {
		name    string
		spec    Spec
		env     map[string]string
		wantErr string
	}{
		{
			name:    "addr env with scheme rejected",
			spec:    spec,
			env:     map[string]string{"TIME_INTERVAL_SERVER_ADDR": withScheme},
			wantErr: "without a scheme",
		},
		{
			name:    "addr env with path rejected",
			spec:    spec,
			env:     map[string]string{"TIME_INTERVAL_SERVER_ADDR": "time-interval-server:8081/rpc"},
			wantErr: "invalid host[:port]",
		},
		{
			name:    "addr env with missing host rejected",
			spec:    spec,
			env:     map[string]string{"TIME_INTERVAL_SERVER_ADDR": ":8081"},
			wantErr: "missing host",
		},
		{
			name:    "addr env with non-numeric port rejected",
			spec:    spec,
			env:     map[string]string{"TIME_INTERVAL_SERVER_ADDR": "time-interval-server:abc"},
			wantErr: "invalid port",
		},
		{
			name:    "addr env with out-of-range port rejected",
			spec:    spec,
			env:     map[string]string{"TIME_INTERVAL_SERVER_ADDR": "time-interval-server:70000"},
			wantErr: "invalid port",
		},
		{
			name:    "unsupported scheme rejected",
			spec:    spec,
			env:     map[string]string{"TIME_INTERVAL_SERVER_SCHEME": "ftp"},
			wantErr: "unsupported scheme",
		},
		{
			name:    "legacy url with unsupported scheme rejected",
			spec:    spec,
			env:     map[string]string{"TIME_INTERVAL_SERVER_URL": ftpURL},
			wantErr: "unsupported scheme",
		},
		{
			name:    "legacy url with path rejected",
			spec:    spec,
			env:     map[string]string{"TIME_INTERVAL_SERVER_URL": withPath},
			wantErr: "unexpected path",
		},
		{
			name:    "legacy url with query rejected",
			spec:    spec,
			env:     map[string]string{"TIME_INTERVAL_SERVER_URL": withQuery},
			wantErr: "not allowed",
		},
		{
			name:    "empty default addr with unset env rejected",
			spec:    Spec{AddrEnv: "TIME_SERVER_ADDR"},
			env:     map[string]string{},
			wantErr: "no address configured",
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got, err := Resolve(tc.spec, mapGetenv(tc.env))
			if err == nil {
				t.Fatalf("Resolve() succeeded with %q, want error containing %q", got, tc.wantErr)
			}
			if !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("Resolve() error = %q, want substring %q", err.Error(), tc.wantErr)
			}
		})
	}
}

func TestFromEnvUsesProcessEnvironment(t *testing.T) {
	t.Setenv("TIME_SERVER_ADDR", "time-server:8080")
	t.Setenv("TIME_SERVER_SCHEME", "")

	got, err := FromEnv(Spec{
		AddrEnv:      "TIME_SERVER_ADDR",
		SchemeEnv:    "TIME_SERVER_SCHEME",
		LegacyURLEnv: "TIME_SERVER_URL",
		DefaultAddr:  "fallback:8080",
	})
	if err != nil {
		t.Fatalf("FromEnv() error: %v", err)
	}
	assertBaseURL(t, got, "http", "time-server:8080")
}
