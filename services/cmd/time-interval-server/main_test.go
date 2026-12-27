package main

import (
	"context"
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
	timev1 "github.com/minimal-viable-cloud/services/gen/time/v1"
	"github.com/minimal-viable-cloud/services/gen/time/v1/timev1connect"
	"github.com/minimal-viable-cloud/services/internal/testenv"
)

// fakeTime answers GetTime with a clock that advances by step per call and can fail on call failOn.
type fakeTime struct {
	timev1connect.UnimplementedTimeServiceHandler
	start  time.Time
	step   time.Duration
	calls  atomic.Int64
	failOn int64
}

func (f *fakeTime) GetTime(
	_ context.Context, _ *connect.Request[timev1.GetTimeRequest],
) (*connect.Response[timev1.GetTimeResponse], error) {
	n := f.calls.Add(1)
	if n == f.failOn {
		return nil, connect.NewError(connect.CodeUnavailable, errors.New("time-server down"))
	}
	now := f.start.Add(time.Duration(n-1) * f.step)
	return connect.NewResponse(&timev1.GetTimeResponse{
		CurrentTime: timestamppb.New(now),
		OsDistro:    "ubuntu-core",
		Hostname:    "time-1",
	}), nil
}

func startFakeTime(t *testing.T, fake *fakeTime) string {
	t.Helper()
	mux := http.NewServeMux()
	mux.Handle(timev1connect.NewTimeServiceHandler(fake))
	srv := httptest.NewServer(mux)
	t.Cleanup(srv.Close)
	return srv.URL
}

func newServer(t *testing.T, fake *fakeTime) *intervalServer {
	t.Helper()
	url := startFakeTime(t, fake)
	return &intervalServer{
		osDistro:   "nixos",
		hostname:   "interval-1",
		timeClient: timev1connect.NewTimeServiceClient(http.DefaultClient, url),
	}
}

func TestGetIntervalMeasuresBetweenTwoTimeCalls(t *testing.T) {
	fake := &fakeTime{start: time.Date(2026, 12, 27, 3, 0, 0, 0, time.UTC), step: 250 * time.Millisecond}
	svc := newServer(t, fake)
	resp, err := svc.GetInterval(context.Background(), connect.NewRequest(&intervalv1.GetIntervalRequest{DelayMs: 5}))
	if err != nil {
		t.Fatalf("GetInterval: %v", err)
	}
	msg := resp.Msg
	if msg.GetDurationMs() != 250 {
		t.Errorf("duration %d ms, want 250", msg.GetDurationMs())
	}
	if !msg.GetStartTime().AsTime().Equal(fake.start) {
		t.Errorf("start %v", msg.GetStartTime().AsTime())
	}
	if msg.GetOsDistro() != "nixos" || msg.GetTimeServerHost() != "time-1" || msg.GetIntervalServerHost() != "interval-1" {
		t.Errorf("got %+v", msg)
	}
	if fake.calls.Load() != 2 {
		t.Errorf("time-server called %d times, want 2", fake.calls.Load())
	}
}

func TestGetIntervalDefaultDelay(t *testing.T) {
	svc := newServer(t, &fakeTime{start: time.Unix(0, 0), step: time.Second})
	began := time.Now()
	if _, err := svc.GetInterval(context.Background(), connect.NewRequest(&intervalv1.GetIntervalRequest{})); err != nil {
		t.Fatalf("GetInterval: %v", err)
	}
	if waited := time.Since(began); waited < 50*time.Millisecond {
		t.Errorf("waited %v, want the 50ms default", waited)
	}
}

func TestGetIntervalTimeServerFailures(t *testing.T) {
	for _, tc := range []struct {
		failOn int64
		want   string
	}{{1, "fetch start time: "}, {2, "fetch end time: "}} {
		svc := newServer(t, &fakeTime{start: time.Unix(0, 0), step: time.Second, failOn: tc.failOn})
		_, err := svc.GetInterval(context.Background(), connect.NewRequest(&intervalv1.GetIntervalRequest{DelayMs: 1}))
		if err == nil || !strings.HasPrefix(err.Error(), tc.want) {
			t.Errorf("failure on call %d: got %v, want prefix %q", tc.failOn, err, tc.want)
		}
	}
}

func TestGetIntervalStopsWhenCancelled(t *testing.T) {
	svc := newServer(t, &fakeTime{start: time.Unix(0, 0), step: time.Second})
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	_, err := svc.GetInterval(ctx, connect.NewRequest(&intervalv1.GetIntervalRequest{DelayMs: 60_000}))
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("got %v, want the context's deadline error", err)
	}
}

func TestRunServesIntervalsFromTheConfiguredTimeServer(t *testing.T) {
	testenv.NewOTLPSink(t)
	timeURL := startFakeTime(t, &fakeTime{start: time.Unix(100, 0), step: 75 * time.Millisecond})
	addr := testenv.FreeAddr(t)
	t.Setenv("LISTEN_ADDR", addr)
	t.Setenv("OS_DISTRO", "")
	t.Setenv("OTEL_SERVICE_NAME", "interval-under-test")
	t.Setenv("TIME_SERVER_ADDR", strings.TrimPrefix(timeURL, "http://"))
	t.Setenv("TIME_SERVER_SCHEME", "http")
	t.Setenv("TIME_SERVER_URL", "")

	stop := testenv.Run(t, run)
	testenv.WaitHealthy(t, "http://"+addr+"/healthz")

	client := intervalv1connect.NewTimeIntervalServiceClient(http.DefaultClient, "http://"+addr)
	resp, err := client.GetInterval(context.Background(), connect.NewRequest(&intervalv1.GetIntervalRequest{DelayMs: 1}))
	if err != nil {
		t.Fatalf("GetInterval over HTTP: %v", err)
	}
	if resp.Msg.GetDurationMs() != 75 || resp.Msg.GetOsDistro() != "unknown" {
		t.Errorf("got %+v", resp.Msg)
	}
	if err := stop(); err != nil {
		t.Fatalf("run returned %v after cancel", err)
	}
}

func TestRunRejectsBadConfiguration(t *testing.T) {
	testenv.NewOTLPSink(t)
	t.Setenv("TIME_SERVER_URL", "")
	t.Setenv("TIME_SERVER_SCHEME", "gopher")
	t.Setenv("TIME_SERVER_ADDR", "time-server:8080")
	if err := run(context.Background()); err == nil || !strings.HasPrefix(err.Error(), "resolve time-server address: ") {
		t.Fatalf("bad scheme: got %v", err)
	}
	t.Setenv("TIME_SERVER_SCHEME", "http")
	t.Setenv("LISTEN_ADDR", "256.0.0.1:1")
	if err := run(context.Background()); err == nil || !strings.HasPrefix(err.Error(), "listen: ") {
		t.Fatalf("bad listen address: got %v", err)
	}
}
