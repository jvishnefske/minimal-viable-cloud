// Package testenv holds helpers for the services' tests: an OTLP/HTTP sink to export
// traces to, free loopback ports, and waiting for a server to answer.
package testenv

import (
	"context"
	"net"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"
)

// OTLPSink is an OTLP/HTTP trace receiver that accepts every export.
type OTLPSink struct {
	Server  *httptest.Server
	exports atomic.Int64
}

// NewOTLPSink starts a sink and points OTEL_EXPORTER_OTLP_ENDPOINT at it for the test.
func NewOTLPSink(t *testing.T) *OTLPSink {
	t.Helper()
	sink := &OTLPSink{}
	sink.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/traces" {
			sink.exports.Add(1)
		}
		w.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(sink.Server.Close)
	t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", sink.Server.URL)
	return sink
}

// Exports is the number of trace export requests received so far.
func (s *OTLPSink) Exports() int64 {
	return s.exports.Load()
}

// FreeAddr returns a loopback host:port that was free a moment ago.
func FreeAddr(t *testing.T) string {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	addr := ln.Addr().String()
	if err := ln.Close(); err != nil {
		t.Fatalf("close: %v", err)
	}
	return addr
}

// WaitHealthy polls url until it answers 200 OK or the deadline passes.
func WaitHealthy(t *testing.T, url string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	for {
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
		if err != nil {
			t.Fatalf("request: %v", err)
		}
		resp, err := http.DefaultClient.Do(req)
		if err == nil {
			_ = resp.Body.Close()
			if resp.StatusCode == http.StatusOK {
				return
			}
		}
		select {
		case <-ctx.Done():
			t.Fatalf("%s never became healthy: %v", url, err)
		case <-time.After(20 * time.Millisecond):
		}
	}
}

// Run starts fn in a goroutine and returns a function that cancels its context and
// returns its error.
func Run(t *testing.T, fn func(context.Context) error) (stop func() error) {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- fn(ctx) }()
	stopped := false
	stop = func() error {
		if !stopped {
			stopped = true
			cancel()
		}
		select {
		case err := <-done:
			return err
		case <-time.After(15 * time.Second):
			t.Fatal("did not stop within 15s")
			return nil
		}
	}
	t.Cleanup(func() {
		if !stopped {
			_ = stop()
		}
	})
	return stop
}
