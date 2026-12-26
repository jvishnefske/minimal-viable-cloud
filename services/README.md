# Example Services (`services/`)

Three minimal Go Connect RPC services that exercise Istio `STRICT` mTLS, env-driven service discovery, and end-to-end OpenTelemetry tracing (`time-interval-client` → `time-interval-server` → `time-server`).

## Layout

- `cmd/time-server/` — Serves `TimeService/GetTime` over plain HTTP/h2c (`:8080`) + `/healthz`.
- `cmd/time-interval-server/` — Serves `TimeIntervalService/GetInterval` (`:8081`), calling `time-server` twice around a configurable delay via `TIME_SERVER_ADDR`.
- `cmd/time-interval-client/` — Calls `time-interval-server` on a loop (or once with `--once`) via `TIME_INTERVAL_SERVER_ADDR`.
- `internal/serviceurl/` — Resolves `host[:port]` env vars into validated `http://` URLs so Istio sidecars handle L7 routing and mTLS without `https://` in app code.
- `internal/telemetry/` — Initializes OTLP/HTTP trace export (`OTEL_EXPORTER_OTLP_ENDPOINT`) and W3C trace propagation.
- `proto/` & `gen/` — Protobuf definitions and generated Go / Connect stubs.
- [build_oci.py](build_oci.py) — Compiles static Linux `amd64` binaries and writes a docker-save OCI archive (`mvc-time-services.tar`) with no Docker daemon required.

## Test & Build

```bash
nix develop --command bash -c 'cd services && go vet ./... && go test -v ./... && go build ./...'
```

See [docs/adding-a-service.md](../docs/adding-a-service.md) for how to add your own service following this pattern.
