package serviceurl

import (
	"net/url"
	"strings"
	"testing"
)

const (
	testTimeServerAddr     = "time-server:8080"
	testIntervalServerAddr = "time-interval-server:8081"
	testTimeServerAddrEnv  = "TIME_SERVER_ADDR"
	testTimeServerURLEnv   = "TIME_SERVER_URL"
	testIntervalAddrEnv    = "TIME_INTERVAL_SERVER_ADDR"
	testIntervalURLEnv     = "TIME_INTERVAL_SERVER_URL"
	testHTTPScheme         = "http"
	testHTTPSScheme        = "https"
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
		AddrEnv:      testTimeServerAddrEnv,
		SchemeEnv:    "TIME_SERVER_SCHEME",
		LegacyURLEnv: testTimeServerURLEnv,
		DefaultAddr:  testTimeServerAddr,
	}

	legacyFull := (&url.URL{Scheme: DefaultScheme, Host: "time-server.mvc.svc.cluster.local:8080"}).String()
	legacyHTTPS := (&url.URL{Scheme: testHTTPSScheme, Host: "time-server.example:8443", Path: "/"}).String()

	tests := []struct {
		name       string
		env        map[string]string
		wantScheme string
		wantHost   string
	}{
		{
			name:       "default short service name and default http scheme",
			env:        map[string]string{},
			wantScheme: testHTTPScheme,
			wantHost:   testTimeServerAddr,
		},
		{
			name:       "addr env with short service name",
			env:        map[string]string{testTimeServerAddrEnv: testTimeServerAddr},
			wantScheme: testHTTPScheme,
			wantHost:   testTimeServerAddr,
		},
		{
			name:       "addr env trims whitespace and supports host without port",
			env:        map[string]string{testTimeServerAddrEnv: "  time-server  "},
			wantScheme: testHTTPScheme,
			wantHost:   "time-server",
		},
		{
			name:       "addr env supports ipv6 host:port",
			env:        map[string]string{testTimeServerAddrEnv: "[::1]:8080"},
			wantScheme: testHTTPScheme,
			wantHost:   "[::1]:8080",
		},
		{
			name: "scheme env overrides default scheme case-insensitively",
			env: map[string]string{
				testTimeServerAddrEnv: "time-server:8443",
				"TIME_SERVER_SCHEME":  "HTTPS",
			},
			wantScheme: testHTTPSScheme,
			wantHost:   "time-server:8443",
		},
		{
			name: "addr env takes precedence over legacy url env",
			env: map[string]string{
				testTimeServerAddrEnv: testTimeServerAddr,
				testTimeServerURLEnv:  legacyHTTPS,
			},
			wantScheme: testHTTPScheme,
			wantHost:   testTimeServerAddr,
		},
		{
			name:       "legacy url env accepted when addr env unset",
			env:        map[string]string{testTimeServerURLEnv: legacyFull},
			wantScheme: testHTTPScheme,
			wantHost:   "time-server.mvc.svc.cluster.local:8080",
		},
		{
			name:       "legacy url env trims trailing slash and preserves https",
			env:        map[string]string{testTimeServerURLEnv: legacyHTTPS},
			wantScheme: testHTTPSScheme,
			wantHost:   "time-server.example:8443",
		},
		{
			name:       "legacy url env accepts bare host:port",
			env:        map[string]string{testTimeServerURLEnv: "time-server:9090"},
			wantScheme: testHTTPScheme,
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
		AddrEnv:      testIntervalAddrEnv,
		SchemeEnv:    "TIME_INTERVAL_SERVER_SCHEME",
		LegacyURLEnv: testIntervalURLEnv,
		DefaultAddr:  testIntervalServerAddr,
	}

	withScheme := (&url.URL{Scheme: DefaultScheme, Host: testIntervalServerAddr}).String()
	ftpURL := (&url.URL{Scheme: "ftp", Host: testIntervalServerAddr}).String()
	withPath := (&url.URL{Scheme: testHTTPSScheme, Host: testIntervalServerAddr, Path: "/api"}).String()
	withQuery := (&url.URL{Scheme: testHTTPSScheme, Host: testIntervalServerAddr, RawQuery: "a=1"}).String()

	tests := []struct {
		name    string
		spec    Spec
		env     map[string]string
		wantErr string
	}{
		{
			name:    "addr env with scheme rejected",
			spec:    spec,
			env:     map[string]string{testIntervalAddrEnv: withScheme},
			wantErr: "without a scheme",
		},
		{
			name:    "addr env with path rejected",
			spec:    spec,
			env:     map[string]string{testIntervalAddrEnv: testIntervalServerAddr + "/rpc"},
			wantErr: "invalid host[:port]",
		},
		{
			name:    "addr env with missing host rejected",
			spec:    spec,
			env:     map[string]string{testIntervalAddrEnv: ":8081"},
			wantErr: "missing host",
		},
		{
			name:    "addr env with non-numeric port rejected",
			spec:    spec,
			env:     map[string]string{testIntervalAddrEnv: "time-interval-server:abc"},
			wantErr: "invalid port",
		},
		{
			name:    "addr env with out-of-range port rejected",
			spec:    spec,
			env:     map[string]string{testIntervalAddrEnv: "time-interval-server:70000"},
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
			env:     map[string]string{testIntervalURLEnv: ftpURL},
			wantErr: "unsupported scheme",
		},
		{
			name:    "legacy url with path rejected",
			spec:    spec,
			env:     map[string]string{testIntervalURLEnv: withPath},
			wantErr: "unexpected path",
		},
		{
			name:    "legacy url with query rejected",
			spec:    spec,
			env:     map[string]string{testIntervalURLEnv: withQuery},
			wantErr: "not allowed",
		},
		{
			name:    "empty default addr with unset env rejected",
			spec:    Spec{AddrEnv: testTimeServerAddrEnv},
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
	t.Setenv(testTimeServerAddrEnv, testTimeServerAddr)
	t.Setenv("TIME_SERVER_SCHEME", "")

	got, err := FromEnv(Spec{
		AddrEnv:      testTimeServerAddrEnv,
		SchemeEnv:    "TIME_SERVER_SCHEME",
		LegacyURLEnv: testTimeServerURLEnv,
		DefaultAddr:  "fallback:8080",
	})
	if err != nil {
		t.Fatalf("FromEnv() error: %v", err)
	}
	assertBaseURL(t, got, testHTTPScheme, testTimeServerAddr)
}
