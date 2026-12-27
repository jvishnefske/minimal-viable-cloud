package main

import (
	"context"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	"connectrpc.com/connect"

	timev1 "github.com/minimal-viable-cloud/services/gen/time/v1"
	"github.com/minimal-viable-cloud/services/gen/time/v1/timev1connect"
	"github.com/minimal-viable-cloud/services/internal/testenv"
)

func TestGetTimeReportsDistroHostAndUTCNow(t *testing.T) {
	svc := &timeServer{osDistro: "nixos", hostname: "node-a"}
	before := time.Now().UTC()
	resp, err := svc.GetTime(context.Background(), connect.NewRequest(&timev1.GetTimeRequest{}))
	if err != nil {
		t.Fatalf("GetTime: %v", err)
	}
	got := resp.Msg.GetCurrentTime().AsTime()
	if got.Before(before) || got.After(time.Now().UTC()) {
		t.Errorf("current time %v is not between the call's start and end", got)
	}
	if resp.Msg.GetOsDistro() != "nixos" || resp.Msg.GetHostname() != "node-a" {
		t.Errorf("got distro %q host %q", resp.Msg.GetOsDistro(), resp.Msg.GetHostname())
	}
}

func TestRunServesTimeAndHealthUntilCancelled(t *testing.T) {
	sink := testenv.NewOTLPSink(t)
	addr := testenv.FreeAddr(t)
	t.Setenv("LISTEN_ADDR", addr)
	t.Setenv("OS_DISTRO", "fedora-coreos")
	t.Setenv("OTEL_SERVICE_NAME", "")

	stop := testenv.Run(t, run)
	testenv.WaitHealthy(t, "http://"+addr+"/healthz")

	resp, err := http.Get("http://" + addr + "/healthz")
	if err != nil {
		t.Fatalf("healthz: %v", err)
	}
	body, _ := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if string(body) != "ok" {
		t.Errorf("healthz body %q", body)
	}

	client := timev1connect.NewTimeServiceClient(http.DefaultClient, "http://"+addr)
	got, err := client.GetTime(context.Background(), connect.NewRequest(&timev1.GetTimeRequest{}))
	if err != nil {
		t.Fatalf("GetTime over HTTP: %v", err)
	}
	if got.Msg.GetOsDistro() != "fedora-coreos" {
		t.Errorf("distro %q", got.Msg.GetOsDistro())
	}

	if err := stop(); err != nil {
		t.Fatalf("run returned %v after cancel", err)
	}
	if sink.Exports() == 0 {
		t.Error("no spans were exported on shutdown")
	}
}

func TestRunDefaultsAndListenError(t *testing.T) {
	testenv.NewOTLPSink(t)
	t.Setenv("OS_DISTRO", "")
	t.Setenv("LISTEN_ADDR", "256.0.0.1:1")
	err := run(context.Background())
	if err == nil || !strings.HasPrefix(err.Error(), "listen: ") {
		t.Fatalf("run with an unusable address returned %v", err)
	}
}
