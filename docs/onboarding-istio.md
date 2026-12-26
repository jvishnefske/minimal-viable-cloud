# Istio Onboarding for Newcomers

You do not need to learn all of Istio to ship services on Minimal Viable Cloud. This guide covers the mental model, the 5 resources you will actually touch, how to read `istioctl analyze`, and the mistakes that trip up nearly every team on day one.

## What to Learn First (The Mental Model)

```mermaid
flowchart LR
  subgraph podA["Pod A (time-interval-server)"]
    appA["App Container (plain HTTP)"] <-->|"localhost"| proxyA["istio-proxy (Envoy sidecar)"]
  end
  subgraph podB["Pod B (time-server)"]
    proxyB["istio-proxy (Envoy sidecar)"] <-->|"localhost"| appB["App Container (plain HTTP)"]
  end
  proxyA <-->|"STRICT mTLS (SPIFFE certs from istiod)"| proxyB
```

1. **Your app speaks plain HTTP.** Never configure TLS certificates or `https://` for service-to-service calls inside the mesh.
2. **Envoy (`istio-proxy`) handles the network.** When a namespace has `istio-injection: enabled`, Istio injects an Envoy sidecar into every pod. iptables intercepts inbound and outbound traffic transparently.
3. **`istiod` is the control plane.** It watches Kubernetes Services and Istio CRDs, pushes routing config to Envoy, and mints/rotates short-lived mTLS certificates automatically.
4. **Telemetry happens per hop.** Because both the caller's and callee's Envoy see HTTP headers (when ports are declared HTTP), Istio emits Prometheus metrics, JSON access logs, and OpenTelemetry trace spans automatically.

---

## The 5 Resources You Will Touch

Everything else in Istio can wait until you actually need it.

### 1. `Namespace` (Sidecar Injection Label)
Turns the mesh on for every pod created in that namespace. See [manifests/infra/namespace.yaml](../manifests/infra/namespace.yaml):

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: mvc
  labels:
    istio-injection: enabled
```

### 2. `PeerAuthentication` (mTLS Enforcement)
Tells Envoy to reject plaintext connections from outside the mesh. MVC enforces `STRICT` across `mvc` in [manifests/infra/istio-mesh.yaml](../manifests/infra/istio-mesh.yaml):

```yaml
apiVersion: security.istio.io/v1
kind: PeerAuthentication
metadata:
  name: mvc-strict-mtls
  namespace: mvc
spec:
  mtls:
    mode: STRICT
```

### 3. `DestinationRule` (How Clients Talk to a Service)
Configures client-side mTLS (`ISTIO_MUTUAL`), connection timeouts, and outlier detection (circuit breaking). See [manifests/base/istio-routing.yaml](../manifests/base/istio-routing.yaml) and [manifests/overlays/fedora-coreos-ha/ha-resilience.yaml](../manifests/overlays/fedora-coreos-ha/ha-resilience.yaml):

```yaml
apiVersion: networking.istio.io/v1
kind: DestinationRule
metadata:
  name: time-server
  namespace: mvc
spec:
  host: time-server.mvc.svc.cluster.local
  trafficPolicy:
    tls:
      mode: ISTIO_MUTUAL
```

> Note: For a non-mesh backend that does not run a sidecar (or receives plaintext OTLP like Tempo in [manifests/infra/istio-mesh.yaml](../manifests/infra/istio-mesh.yaml)), a `DestinationRule` can set `tls.mode: DISABLE` for that specific host.

### 4. `VirtualService` (Routing, Retries, Timeouts)
Controls how requests reach a service — retries on transient errors, timeouts, path routing, or traffic splits. See [manifests/base/istio-routing.yaml](../manifests/base/istio-routing.yaml) and [manifests/overlays/fedora-coreos-ha/ha-resilience.yaml](../manifests/overlays/fedora-coreos-ha/ha-resilience.yaml):

```yaml
apiVersion: networking.istio.io/v1
kind: VirtualService
metadata:
  name: time-server
  namespace: mvc
spec:
  hosts:
    - time-server.mvc.svc.cluster.local
  http:
    - retries:
        attempts: 3
        perTryTimeout: 1s
        retryOn: 5xx,reset,connect-failure,refused-stream
      route:
        - destination:
            host: time-server.mvc.svc.cluster.local
            port:
              number: 8080
```

### 5. `Gateway` (Ingress Entry Point)
Exposes services to clients outside the cluster (combined with a `VirtualService` that references the gateway). See [manifests/overlays/fedora-coreos-ha/istio-gateway.yaml](../manifests/overlays/fedora-coreos-ha/istio-gateway.yaml):

```yaml
apiVersion: networking.istio.io/v1
kind: Gateway
metadata:
  name: mvc-gateway
  namespace: mvc
spec:
  selector:
    istio: ingressgateway
  servers:
    - port:
        number: 80
        name: http
        protocol: HTTP
      hosts:
        - "*"
```

*(Bonus: the platform also defines one `Telemetry` resource in [manifests/infra/istio-mesh.yaml](../manifests/infra/istio-mesh.yaml) to wire Envoy access logging, Prometheus metrics, and Tempo tracing — app teams rarely need to edit it.)*

---

## How to Read `istioctl analyze`

`istioctl analyze` checks Istio and Kubernetes manifests for misconfigurations **before** you push an OCI artifact, and can also inspect a live cluster.

### Offline Check (Verified in This Repo, No Cluster Needed)

Always pass `--all-namespaces` (or `-n mvc`), because `--use-kube=false` defaults to analyzing only the `default` namespace:

```bash
nix develop --command bash -c '
  set -euo pipefail
  tmp=$(mktemp -d) && trap "rm -rf $tmp" EXIT
  kubectl kustomize manifests/infra > "$tmp/infra.yaml"
  kubectl kustomize manifests/overlays/fedora-coreos-ha > "$tmp/app-ha.yaml"
  istioctl analyze --use-kube=false --all-namespaces "$tmp/infra.yaml" "$tmp/app-ha.yaml"
'
```

Expected output when clean:

```text
✔ No validation issues found when analyzing:
  - .../infra.yaml
  - .../app-ha.yaml
```

### Live Cluster Check (Untested Without Cluster)

```bash
istioctl analyze -n mvc
```

### Reading Output Messages

Every finding follows the format `<Level> [<Code>] (<Kind> <ns>/<name> <file>:<line>) <message>`:

- **`Error`** (non-zero exit code): Broken config that will reject traffic or fail validation. Examples observed against Istio 1.31.3:
  - `Error [IST0101]`: Referenced `Gateway` or resource not found (e.g. typo in `VirtualService.spec.gateways`).
  - `Error [IST0106]`: Schema validation error (e.g. setting `consecutiveLocalOriginFailures` in `DestinationRule` without `splitExternalLocalOriginErrors: true`).
- **`Warning`**: Likely unintended behavior (e.g. `Warning [IST0132]`: a `VirtualService` host is not listed on the referenced `Gateway`).
- **`Info`**: Advisory notices (for example, namespaces without injection enabled).

---

## Common Mistakes (and How MVC Prevents Them)

### 1. Unnamed or Misnamed Kubernetes `Service` Ports

**The mistake:** Leaving `ports[].name` blank or naming it `web` / `api` without `appProtocol`.

**What happens:** Istio falls back to opaque TCP routing. You silently lose L7 Prometheus request metrics, HTTP retries, path routing, and per-hop traces.

**The fix:** Always declare both an `http` / `http-*` port name and `appProtocol: http` (or `grpc` / `http2` as appropriate). MVC enforces this in [tests/test_unit_manifests.py](../tests/test_unit_manifests.py):

```yaml
# Good (from manifests/base/time-server.yaml)
ports:
  - name: http-rpc
    appProtocol: http
    port: 8080
    targetPort: 8080
```

### 2. Using `https://` in App Code for In-Mesh Calls

**The mistake:** Configuring `TIME_SERVER_URL=https://time-server:8080` or hardcoding `https://` in an HTTP client.

**What happens:** The app initiates TLS inside the pod before the packet reaches Envoy. Envoy sees encrypted bytes instead of HTTP, cannot inspect headers or apply retries, and fails or double-encrypts against `STRICT` mTLS.

**The fix:** Pass bare `host:port` env vars (`TIME_SERVER_ADDR=time-server:8080`) and resolve them through [services/internal/serviceurl/serviceurl.go](../services/internal/serviceurl/serviceurl.go), which defaults to `http` and rejects embedded `://` schemes in `*_ADDR`. MVC enforces this in `test_time_services_use_env_driven_service_addrs_without_url_schemes`.

### 3. Missing `istio-injection: enabled` Namespace Label (or Forgetting to Restart Pods)

**The mistake:** Deploying pods into a namespace that does not have `istio-injection: enabled`, or adding the label *after* pods are already running.

**What happens:** `kubectl -n mvc get pods` shows `1/1` instead of `2/2` (`app` + `istio-proxy`). Under `STRICT` mTLS, injected pods reject traffic from uninjected pods with connection reset / TLS errors.

**The fix:** Ensure `manifests/infra/namespace.yaml` is reconciled first (`mvc-app` has `dependsOn: mvc-infra` in [iac/gitops/flux-app.yaml.tftpl](../iac/gitops/flux-app.yaml.tftpl)). If you labeled an existing namespace later, restart its workloads (untested):

```bash
kubectl -n mvc rollout restart deployment
```

### 4. Dropping Trace Headers Between Hops

**The mistake:** Creating a fresh `context.Background()` for outbound HTTP calls instead of passing the incoming request `ctx`.

**What happens:** Each service emits disconnected single-span traces in Tempo instead of one end-to-end waterfall across `client → interval-server → time-server`.

**The fix:** Propagate W3C `traceparent` headers using the OpenTelemetry interceptor/middleware (see [services/internal/telemetry/otel.go](../services/internal/telemetry/otel.go) and [services/cmd/time-interval-server/main.go](../services/cmd/time-interval-server/main.go)).
