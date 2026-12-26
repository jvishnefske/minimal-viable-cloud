# Adding a Service to Minimal Viable Cloud

This step-by-step guide shows how to add a new service (using a fictional `greeter` service that calls `time-server`) following MVC's conventions: env-driven service hosts via [services/internal/serviceurl](../services/internal/serviceurl/serviceurl.go), `manifests/base/` layout, Istio routing, offline validation, and gitless OCI deployment.

---

## Step 1: Write the Service Using the Env-Driven Host Pattern

For Istio to handle mTLS, retries, and L7 telemetry transparently, your service must:

1. **Read upstream addresses as bare `host:port` env vars** (no `https://` scheme in code or manifests).
2. **Listen on plain HTTP / h2c** and expose a `/healthz` endpoint for Kubernetes readiness probes.
3. **Propagate OpenTelemetry trace context** across outbound requests.

In Go, reuse [services/internal/serviceurl/serviceurl.go](../services/internal/serviceurl/serviceurl.go) and [services/internal/telemetry/otel.go](../services/internal/telemetry/otel.go) — the exact pattern used by [services/cmd/time-interval-server/main.go](../services/cmd/time-interval-server/main.go):

```go
timeServerURL, err := serviceurl.FromEnv(serviceurl.Spec{
	AddrEnv:     "TIME_SERVER_ADDR",   // e.g. "time-server:8080"
	SchemeEnv:   "TIME_SERVER_SCHEME", // optional; defaults to "http"
	DefaultAddr: "time-server:8080",
})
if err != nil {
	log.Fatalf("resolve time-server address: %v", err)
}
```

Why this pattern works everywhere:
- **Local dev:** `TIME_SERVER_ADDR=127.0.0.1:8080`
- **Same-namespace Kubernetes/Istio:** `TIME_SERVER_ADDR=time-server:8080` (resolved via CoreDNS + Istio sidecar mTLS)
- **Cross-namespace or hybrid-cloud federation:** Override only the env var in an overlay (e.g. `time-server.prod.svc.cluster.local:8080` or a federated gateway hostname) with zero code changes.

If your service is written in another language (Python, Rust, Node, Java), mirror the same rule: accept `<UPSTREAM>_ADDR` as `host:port`, default the scheme to `http://`, pass W3C `traceparent` headers, and export OTLP traces to `OTEL_EXPORTER_OTLP_ENDPOINT` (`tempo:4318`).

---

## Step 2: Build and Test Your Binary / Image

If adding a Go command under `services/cmd/greeter/`:

```bash
# Run Go vet, unit tests, and compile (verified for existing services)
nix develop --command bash -c 'cd services && go vet ./... && go test -v ./... && go build ./...'
```

To package Go binaries into an offline docker-save tarball without a Docker daemon, follow [services/build_oci.py](../services/build_oci.py) (which compiles static Linux `amd64` binaries into a single image tagged `docker.io/library/mvc-time-services:0.1.0`). For an independent service image:

- Pin an immutable image tag (never `:latest`; `tests/test_security_helpers.py` checks pinned tags).
- Use `imagePullPolicy: IfNotPresent` so airgapped nodes load pre-imported images without hitting the internet.
- For airgapped deployments, include the image tarball in `airgap-bundle/oci-images/` or mirror it into your on-prem OCI registry.

---

## Step 3: Add Base Kubernetes Manifests (`manifests/base/`)

Create `manifests/base/greeter.yaml` matching [manifests/base/time-server.yaml](../manifests/base/time-server.yaml):

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: greeter
  namespace: mvc
spec:
  replicas: 1
  selector:
    matchLabels:
      app: greeter
  template:
    metadata:
      labels:
        app: greeter
    spec:
      containers:
        - name: greeter
          image: <REGISTRY_HOST>/greeter:0.1.0
          imagePullPolicy: IfNotPresent
          env:
            - name: LISTEN_ADDR
              value: ":8082"
            - name: TIME_SERVER_ADDR
              value: "time-server:8080"
            - name: OTEL_EXPORTER_OTLP_ENDPOINT
              value: "tempo:4318"
          ports:
            - name: http
              containerPort: 8082
          readinessProbe:
            httpGet:
              path: /healthz
              port: 8082
            initialDelaySeconds: 2
            periodSeconds: 3
---
apiVersion: v1
kind: Service
metadata:
  name: greeter
  namespace: mvc
spec:
  selector:
    app: greeter
  ports:
    - name: http-rpc
      appProtocol: http
      port: 8082
      targetPort: 8082
```

Register the new file in [manifests/base/kustomization.yaml](../manifests/base/kustomization.yaml):

```yaml
resources:
  - istio-routing.yaml
  - time-server.yaml
  - time-interval-server.yaml
  - time-interval-client.yaml
  - greeter.yaml
```

Key checklist for the manifest:
- `metadata.namespace: mvc` (inherits `istio-injection: enabled` and `STRICT` mTLS from `manifests/infra/`).
- `Service.spec.ports[].name` starts with `http-` (or `http`) **and** `appProtocol: http`.
- No `http://` or `https://` URLs inside `env` values.

---

## Step 4: Add Istio Routing (and Optional HA Overrides)

Add a `DestinationRule` and `VirtualService` to [manifests/base/istio-routing.yaml](../manifests/base/istio-routing.yaml):

```yaml
---
apiVersion: networking.istio.io/v1
kind: DestinationRule
metadata:
  name: greeter
  namespace: mvc
spec:
  host: greeter.mvc.svc.cluster.local
  trafficPolicy:
    tls:
      mode: ISTIO_MUTUAL
---
apiVersion: networking.istio.io/v1
kind: VirtualService
metadata:
  name: greeter
  namespace: mvc
spec:
  hosts:
    - greeter.mvc.svc.cluster.local
  http:
    - route:
        - destination:
            host: greeter.mvc.svc.cluster.local
            port:
              number: 8082
```

If you deploy on a **3-server HA cluster** (`manifests/overlays/fedora-coreos-ha/`), also add:
- `replicas: 3` + `podAntiAffinity` (`topologyKey: kubernetes.io/hostname`) in [manifests/overlays/fedora-coreos-ha/kustomization.yaml](../manifests/overlays/fedora-coreos-ha/kustomization.yaml)
- A `PodDisruptionBudget` (`minAvailable: 1`) in [manifests/overlays/fedora-coreos-ha/pdbs.yaml](../manifests/overlays/fedora-coreos-ha/pdbs.yaml)
- Retries and `outlierDetection` (remember `splitExternalLocalOriginErrors: true` whenever `consecutiveLocalOriginFailures` is set) in [manifests/overlays/fedora-coreos-ha/ha-resilience.yaml](../manifests/overlays/fedora-coreos-ha/ha-resilience.yaml)
- An ingress route in [manifests/overlays/fedora-coreos-ha/istio-gateway.yaml](../manifests/overlays/fedora-coreos-ha/istio-gateway.yaml) if external clients call the service directly.

---

## Step 5: Validate Locally Without a Cluster (Verified Pattern)

Render every overlay and validate Istio config and unit invariants locally before pushing anything:

```bash
nix develop --command bash -c '
  set -euo pipefail
  tmp=$(mktemp -d) && trap "rm -rf $tmp" EXIT
  kubectl kustomize manifests/infra > "$tmp/infra.yaml"
  for overlay in fedora-coreos fedora-coreos-ha ubuntu-core nixos; do
    kubectl kustomize "manifests/overlays/$overlay" > "$tmp/$overlay.yaml"
    istioctl analyze --use-kube=false --all-namespaces "$tmp/infra.yaml" "$tmp/$overlay.yaml"
  done
  pytest -m unit -q
'
```

---

## Step 6: Publish and Reconcile via Gitless GitOps (Untested Without Cluster)

> **Untested:** Requires a reachable OCI registry and live Kubernetes cluster with Flux installed.

```bash
mkdir -p /tmp/gitless-app
kubectl kustomize manifests/overlays/fedora-coreos > /tmp/gitless-app/all.yaml

flux push artifact oci://<REGISTRY_HOST>:5000/mvc-app:v0.2.0 \
  --path=/tmp/gitless-app \
  --source=gitless://minimal-viable-cloud \
  --revision=v0.2.0

# Update the tag in your applied OCIRepository (or re-apply rendered flux-app.yaml.tftpl), then reconcile:
flux reconcile source oci mvc-app --timeout=3m
flux reconcile kustomization mvc-app --with-source --timeout=5m
kubectl -n mvc get pods -l app=greeter
```

Promote the exact same artifact from staging to production by re-tagging or pinning its `@sha256:...` digest in the production cluster's `OCIRepository`.
