package app

import (
	"context"
	"errors"
	"io"
	"net/http"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/minimal-viable-cloud/services/internal/testenv"
)

func TestRunReportsTheExitStatus(t *testing.T) {
	if got := run(func(context.Context) error { return nil }); got != 0 {
		t.Errorf("success: status %d", got)
	}
	if got := run(func(context.Context) error { return errors.New("boom") }); got != 1 {
		t.Errorf("failure: status %d", got)
	}
}

func TestRunCancelsTheContextOnASignal(t *testing.T) {
	status := run(func(ctx context.Context) error {
		if err := syscall.Kill(syscall.Getpid(), syscall.SIGUSR1); err != nil {
			return err
		}
		select {
		case <-ctx.Done():
			return nil
		case <-time.After(10 * time.Second):
			return errors.New("the signal did not cancel the context")
		}
	}, syscall.SIGUSR1)
	if status != 0 {
		t.Fatalf("status %d", status)
	}
}

func TestIdentity(t *testing.T) {
	t.Setenv("OS_DISTRO", "")
	t.Setenv("OTEL_SERVICE_NAME", "")
	if distro, name := Identity("time-server"); distro != "unknown" || name != "time-server-unknown" {
		t.Errorf("defaults: %q %q", distro, name)
	}
	t.Setenv("OS_DISTRO", "nixos")
	if _, name := Identity("time-server"); name != "time-server-nixos" {
		t.Errorf("distro in the default name: %q", name)
	}
	t.Setenv("OTEL_SERVICE_NAME", "custom")
	if distro, name := Identity("time-server"); distro != "nixos" || name != "custom" {
		t.Errorf("from the environment: %q %q", distro, name)
	}
}

func TestTracingFlushesOnStop(t *testing.T) {
	sink := testenv.NewOTLPSink(t)
	interceptor, stop, err := Tracing(context.Background(), "app-test")
	if err != nil {
		t.Fatalf("Tracing: %v", err)
	}
	if interceptor == nil {
		t.Fatal("no interceptor")
	}
	stop()
	// Nothing was traced, so there is nothing to export; stopping twice is harmless.
	stop()
	if sink.Exports() != 0 {
		t.Errorf("%d exports without spans", sink.Exports())
	}
}

func TestServeAnswersHealthAndTheHandlerUntilCancelled(t *testing.T) {
	addr := testenv.FreeAddr(t)
	t.Setenv("LISTEN_ADDR", addr)
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, "hello "+r.URL.Path)
	})
	stop := testenv.Run(t, func(ctx context.Context) error {
		return Serve(ctx, "app-test", ":1", "/greet/", handler)
	})
	testenv.WaitHealthy(t, "http://"+addr+"/healthz")

	resp, err := http.Get("http://" + addr + "/greet/world")
	if err != nil {
		t.Fatalf("GET: %v", err)
	}
	body, _ := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if string(body) != "hello /greet/world" {
		t.Errorf("body %q", body)
	}
	if err := stop(); err != nil {
		t.Fatalf("Serve returned %v after cancel", err)
	}
	if _, err := http.Get("http://" + addr + "/healthz"); err == nil {
		t.Error("still serving after cancel")
	}
}

func TestServeReportsAListenError(t *testing.T) {
	t.Setenv("LISTEN_ADDR", "")
	err := Serve(context.Background(), "app-test", "256.0.0.1:1", "/", http.NotFoundHandler())
	if err == nil || !strings.HasPrefix(err.Error(), "listen: ") {
		t.Fatalf("got %v", err)
	}
}
