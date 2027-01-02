# Kubernetes & Istio Manifests (`manifests/`)

Kustomize sources deployed via gitless Flux OCI artifacts in two ordered layers (`mvc-app` depends on `mvc-infra`).
Flux also installs Istio: the `mvc-infra` artifact carries `istio-crds/` and `istiod/` (rendered from
`istio-operator.yaml` by `python -m minimal_viable_cloud.infra_artifact manifests OUT_DIR`) next to `platform/`
(`infra/`), reconciled as `mvc-istio-crds` -> `mvc-istiod` -> `mvc-infra`.

## Layout

- [istio-operator.yaml](istio-operator.yaml) — `IstioOperator` spec (pinned Istio `1.31.3`, JSON stdout access logs, Tempo OTel tracing provider, resource limits).
- `infra/` — Platform Flux Kustomization (`mvc-infra`): `mvc` namespace (ambient: `istio.io/dataplane-mode: ambient` + namespace `waypoint`), `STRICT` `PeerAuthentication`, mesh `Telemetry`, Tempo, Prometheus, and Grafana + provisioned `mvc-istio-mesh` dashboard, and the shared `mvc-ingressgateway` (a DaemonSet, one pod per node, NodePort `30080` / health `30021` with `externalTrafficPolicy: Local`) + `Gateway` `mvc-gateway`.
- `base/` — Shared application manifests (`time-server`, `time-interval-server`, `time-interval-client`) and Istio `DestinationRule` / `VirtualService` routing (`ISTIO_MUTUAL`).
- `overlays/` — Target overlays layered onto `base/`:
  - `fedora-coreos/`, `ubuntu-core/`, `nixos/` — 1-server distro overlays (patch `OS_DISTRO`).
  - `fedora-coreos-ha/` — 3-server HA overlay (3 replicas, host anti-affinity, PDBs, Istio retries + outlier detection).
- `examples/cnpg-postgres/` — Optional HA PostgreSQL example (CloudNativePG operator from its upstream release manifest, pinned by sha256 in `ci/manifests.lock` and fetched with `python -m harness.upstream_manifests fetch`; 3-instance cluster with operator-generated credentials, S3 `backup/` overlay, and PITR `restore/` bundle); see [docs/databases.md](../docs/databases.md) and [docs/backup-recovery.md](../docs/backup-recovery.md).
- `examples/flux-oci-cnpg/` — Optional Flux objects that deploy the CNPG example as two cosign-verified OCI artifacts, database `dependsOn` operator; see [docs/flux-oci-examples.md](../docs/flux-oci-examples.md).
- `edge/traefik/` — Optional public edge: Traefik with ACME (TLS-ALPN-01 + HTTP-01) forwarding to the Istio ingress gateway; see [docs/edge-traefik.md](../docs/edge-traefik.md).

## Validate Offline

```bash
nix develop --command bash -c '
  set -euo pipefail
  tmp=$(mktemp -d) && trap "rm -rf $tmp" EXIT
  kubectl kustomize manifests/infra > "$tmp/infra.yaml"
  kubectl kustomize manifests/overlays/fedora-coreos > "$tmp/app.yaml"
  istioctl analyze --use-kube=false --all-namespaces "$tmp/infra.yaml" "$tmp/app.yaml"
'
```

See [docs/onboarding-istio.md](../docs/onboarding-istio.md) and [docs/adding-a-service.md](../docs/adding-a-service.md).
