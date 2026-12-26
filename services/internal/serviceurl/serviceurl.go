package serviceurl

import (
	"fmt"
	"net"
	"net/url"
	"os"
	"strconv"
	"strings"
)

// DefaultScheme is the plain-HTTP scheme used for in-mesh calls so Istio
// sidecars can inspect L7 traffic, emit metrics/traces, and originate mTLS.
const DefaultScheme = "http"

// Spec describes how to resolve an upstream service's base URL from env vars.
type Spec struct {
	// AddrEnv is the preferred env var carrying only "host[:port]"
	// (e.g. "time-server:8080"), resolved via Kubernetes DNS / Istio.
	AddrEnv string
	// SchemeEnv optionally overrides the URL scheme (defaults to DefaultScheme).
	SchemeEnv string
	// LegacyURLEnv is the deprecated full-URL env var (e.g. "TIME_SERVER_URL"),
	// accepted as a fallback when AddrEnv is unset.
	LegacyURLEnv string
	// DefaultAddr is the fallback "host[:port]" when neither env var is set.
	DefaultAddr string
}

// FromEnv resolves a service URL using os.Getenv.
func FromEnv(spec Spec) (string, error) {
	return Resolve(spec, os.Getenv)
}

// Resolve builds a validated upstream base URL from environment variables.
//
// Precedence:
//  1. spec.AddrEnv ("host[:port]") combined with spec.SchemeEnv (default "http")
//  2. spec.LegacyURLEnv (either full URL with scheme or bare "host[:port]")
//  3. spec.DefaultAddr combined with spec.SchemeEnv (default "http")
func Resolve(spec Spec, getenv func(string) string) (string, error) {
	scheme, err := resolveScheme(spec.SchemeEnv, getenv)
	if err != nil {
		return "", err
	}

	if spec.AddrEnv != "" {
		if raw := strings.TrimSpace(getenv(spec.AddrEnv)); raw != "" {
			return buildFromAddr(scheme, raw, spec.AddrEnv)
		}
	}

	if spec.LegacyURLEnv != "" {
		if raw := strings.TrimSpace(getenv(spec.LegacyURLEnv)); raw != "" {
			return parseLegacy(scheme, raw, spec.LegacyURLEnv)
		}
	}

	defaultAddr := strings.TrimSpace(spec.DefaultAddr)
	if defaultAddr == "" {
		return "", fmt.Errorf("no address configured for %s", spec.AddrEnv)
	}
	return buildFromAddr(scheme, defaultAddr, "default")
}

func resolveScheme(schemeEnv string, getenv func(string) string) (string, error) {
	raw := ""
	if schemeEnv != "" {
		raw = strings.TrimSpace(getenv(schemeEnv))
	}
	if raw == "" {
		return DefaultScheme, nil
	}
	scheme := strings.ToLower(raw)
	if !isSupportedScheme(scheme) {
		return "", fmt.Errorf("%s=%q: unsupported scheme (expected http or https)", schemeEnv, raw)
	}
	return scheme, nil
}

func isSupportedScheme(scheme string) bool {
	return scheme == DefaultScheme || scheme == "https"
}

func buildFromAddr(scheme, addr, source string) (string, error) {
	if err := validateHostPort(addr); err != nil {
		return "", fmt.Errorf("%s=%q: %w", source, addr, err)
	}
	return (&url.URL{Scheme: scheme, Host: addr}).String(), nil
}

func parseLegacy(defaultScheme, raw, source string) (string, error) {
	if !strings.Contains(raw, "://") {
		return buildFromAddr(defaultScheme, raw, source)
	}
	u, err := url.Parse(raw)
	if err != nil {
		return "", fmt.Errorf("%s=%q: %w", source, raw, err)
	}
	scheme := strings.ToLower(u.Scheme)
	if !isSupportedScheme(scheme) {
		return "", fmt.Errorf("%s=%q: unsupported scheme %q", source, raw, u.Scheme)
	}
	if err := validateHostPort(u.Host); err != nil {
		return "", fmt.Errorf("%s=%q: %w", source, raw, err)
	}
	if u.User != nil || u.RawQuery != "" || u.Fragment != "" {
		return "", fmt.Errorf("%s=%q: userinfo, query, and fragment are not allowed", source, raw)
	}
	if u.Path != "" && u.Path != "/" {
		return "", fmt.Errorf("%s=%q: unexpected path %q", source, raw, u.Path)
	}
	return (&url.URL{Scheme: scheme, Host: u.Host}).String(), nil
}

func validateHostPort(addr string) error {
	if addr == "" {
		return fmt.Errorf("empty host")
	}
	if strings.Contains(addr, "://") {
		return fmt.Errorf("must be host[:port] without a scheme")
	}
	if strings.ContainsAny(addr, "/?# \t\r\n@") {
		return fmt.Errorf("invalid host[:port]")
	}
	if strings.Contains(addr, ":") {
		host, portStr, err := net.SplitHostPort(addr)
		if err != nil {
			return fmt.Errorf("invalid host:port: %w", err)
		}
		if host == "" {
			return fmt.Errorf("missing host")
		}
		port, err := strconv.Atoi(portStr)
		if err != nil || port < 1 || port > 65535 {
			return fmt.Errorf("invalid port %q", portStr)
		}
		return nil
	}
	if strings.ContainsAny(addr, "[]") {
		return fmt.Errorf("invalid host")
	}
	return nil
}
