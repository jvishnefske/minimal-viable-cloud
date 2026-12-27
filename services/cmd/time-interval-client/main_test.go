package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"connectrpc.com/connect"
	"google.golang.org/protobuf/types/known/timestamppb"

	intervalv1 "github.com/minimal-viable-cloud/services/gen/interval/v1"
	"github.com/minimal-viable-cloud/services/gen/interval/v1/intervalv1connect"
	"github.com/minimal-viable-cloud/services/internal/testenv"
)

type fakeInterval struct {
	intervalv1connect.UnimplementedTimeIntervalServiceHandler
	calls   atomic.Int64
	delays  chan int64
	failAll bool
}

func (f *fakeInterval) GetInterval(
	_ context.Context, req *connect.Request[intervalv1.GetIntervalRequest],
) (*connect.Response[intervalv1.GetIntervalResponse], error) {
	f.calls.Add(1)
	if f.delays != nil {
		select {
		case f.delays <- req.Msg.GetDelayMs():
		default:
		}
	}
	if f.failAll {
		return nil, connect.NewError(connect.CodeInternal, errors.New("interval broken"))
	}
	start := time.Date(2026, 12, 27, 4, 0, 0, 0, time.UTC)
	return connect.NewResponse(&intervalv1.GetIntervalResponse{
		StartTime:          timestamppb.New(start),
		EndTime:            timestamppb.New(start.Add(80 * time.Millisecond)),
		DurationMs:         80,
		OsDistro:           "nixos",
		TimeServerHost:     "time-1",
		IntervalServerHost: "interval-1",
	}), nil
}

func pointAt(t *testing.T, fake *fakeInterval) {
	t.Helper()
	mux := http.NewServeMux()
	mux.Handle(intervalv1connect.NewTimeIntervalServiceHandler(fake))
	srv := httptest.NewServer(mux)
	t.Cleanup(srv.Close)
	testenv.NewOTLPSink(t)
	t.Setenv("TIME_INTERVAL_SERVER_URL", "")
	t.Setenv("TIME_INTERVAL_SERVER_SCHEME", "http")
	t.Setenv("TIME_INTERVAL_SERVER_ADDR", strings.TrimPrefix(srv.URL, "http://"))
}

func TestEnvInt64(t *testing.T) {
	t.Setenv("MVC_TEST_INT", "")
	if got := envInt64("MVC_TEST_INT", 7); got != 7 {
		t.Errorf("unset: %d", got)
	}
	t.Setenv("MVC_TEST_INT", "125")
	if got := envInt64("MVC_TEST_INT", 7); got != 125 {
		t.Errorf("set: %d", got)
	}
	t.Setenv("MVC_TEST_INT", "12ms")
	if got := envInt64("MVC_TEST_INT", 7); got != 7 {
		t.Errorf("not a number: %d", got)
	}
}

func TestRunOncePrintsTheResultAsJSON(t *testing.T) {
	fake := &fakeInterval{delays: make(chan int64, 1)}
	pointAt(t, fake)
	t.Setenv("INTERVAL_DELAY_MS", "33")
	t.Setenv("OS_DISTRO", "")
	t.Setenv("OTEL_SERVICE_NAME", "")

	var out bytes.Buffer
	if err := run(context.Background(), true, &out); err != nil {
		t.Fatalf("run --once: %v", err)
	}
	var got map[string]any
	if err := json.Unmarshal(out.Bytes(), &got); err != nil {
		t.Fatalf("output %q is not JSON: %v", out.String(), err)
	}
	want := map[string]any{
		"os_distro": "nixos", "duration_ms": 80.0, "time_server_host": "time-1",
		"interval_server_host": "interval-1", "start_time": "2026-12-27T04:00:00Z",
		"end_time": "2026-12-27T04:00:00.08Z",
	}
	for k, v := range want {
		if got[k] != v {
			t.Errorf("%s = %v, want %v", k, got[k], v)
		}
	}
	if traceID, _ := got["trace_id"].(string); len(traceID) != 32 {
		t.Errorf("trace_id %q", got["trace_id"])
	}
	if d := <-fake.delays; d != 33 {
		t.Errorf("requested delay %d, want 33", d)
	}
}

func TestRunOnceReturnsTheCallError(t *testing.T) {
	pointAt(t, &fakeInterval{failAll: true})
	var out bytes.Buffer
	err := run(context.Background(), true, &out)
	if err == nil || !strings.HasPrefix(err.Error(), "GetInterval error: ") {
		t.Fatalf("got %v", err)
	}
	if out.Len() != 0 {
		t.Errorf("printed %q on failure", out.String())
	}
}

func TestRunPollsUntilCancelled(t *testing.T) {
	for _, failAll := range []bool{false, true} {
		fake := &fakeInterval{failAll: failAll}
		pointAt(t, fake)
		t.Setenv("POLL_INTERVAL_MS", "10")
		stop := testenv.Run(t, func(ctx context.Context) error { return run(ctx, false, &bytes.Buffer{}) })
		deadline := time.Now().Add(10 * time.Second)
		for fake.calls.Load() < 3 && time.Now().Before(deadline) {
			time.Sleep(5 * time.Millisecond)
		}
		if err := stop(); err != nil {
			t.Fatalf("polling (failing=%v) returned %v", failAll, err)
		}
		if fake.calls.Load() < 3 {
			t.Errorf("only %d calls while polling every 10ms (failing=%v)", fake.calls.Load(), failAll)
		}
	}
}

func TestRunRejectsBadAddress(t *testing.T) {
	testenv.NewOTLPSink(t)
	t.Setenv("TIME_INTERVAL_SERVER_URL", "")
	t.Setenv("TIME_INTERVAL_SERVER_SCHEME", "ftp")
	t.Setenv("TIME_INTERVAL_SERVER_ADDR", "time-interval-server:8081")
	err := run(context.Background(), true, &bytes.Buffer{})
	if err == nil || !strings.HasPrefix(err.Error(), "resolve time-interval-server address: ") {
		t.Fatalf("got %v", err)
	}
}
