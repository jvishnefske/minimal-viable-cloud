# Minimal Viable Cloud (MVC)

On-prem Kubernetes with **Istio** service mesh and **gitless GitOps** (Flux pulling OCI artifacts), designed to run offline/airgapped on 1 to N servers and scale cleanly into hybrid cloud. Bring your HTTP/gRPC/Connect services; MVC handles immutable OS provisioning, `STRICT` mTLS, telemetry (Prometheus, Tempo, Grafana), and reproducible delivery without a Git server on prem.

## 10-Minute Quickstart (No VM Required)

Verify the repo, render the Kubernetes manifests, and validate Istio config offline (requires [Nix](https://nixos.org/) with flakes enabled):

```bash
# 1. Run fast unit tests and linters
nix develop --command bash -c 'ruff check . && ruff format --check . && pytest -m unit -q'

# 2. Render platform + app manifests and analyze Istio config offline
nix develop --command bash -c '
  tmp=$(mktemp -d) && trap "rm -rf $tmp" EXIT
  kubectl kustomize manifests/infra > "$tmp/infra.yaml"
  kubectl kustomize manifests/overlays/fedora-coreos > "$tmp/app.yaml"
  istioctl analyze --use-kube=false --all-namespaces "$tmp/infra.yaml" "$tmp/app.yaml"
'
```

Ready to boot your first 1-server cluster on Proxmox + Ceph? Follow [docs/getting-started.md](docs/getting-started.md).

## Pre-Merge Cloud Status for Service Repos

Any downstream service repo can get live **pre-merge Cloud Status** (workloads, Istio ambient mesh membership, `STRICT` mTLS, `istioctl analyze`, VirtualService routes, and HTTP probes through `mvc-ingressgateway`) posted as a Job Summary and sticky PR comment using this repo's GitHub Action:

```yaml
name: Cloud Status (pre-merge)
on:
  pull_request:

permissions:
  contents: read
  pull-requests: write

jobs:
  cloud-status:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: jvishnefske/minimal-viable-cloud@main
        with:
          command: preview
          manifests-path: flux/my-service
          probe-hosts: app.example.com/health
          write-summary: "true"
          comment-on-pr: auto
          # Optional: set keep-cluster: "true" if later steps hit ingress,
          # or fail-on-error: "false" for visibility when workloads need out-of-band secrets.
          # load-images: my-service:preview loads an image built earlier in this job into the kind cluster.
```

You can also run `command: status` against an existing cluster or `command: validate` for offline-only checks — both emit Markdown summaries, sticky PR comments, and structured JSON/ingress outputs.

## Choose Your Deployment Size

| Servers | Control Plane & HA Reality | Best For | Current IaC Status |
|---|---|---|---|
| **1** | **No HA.** Single node runs k3s/MicroK8s + workloads; any reboot or hardware fault is downtime. | Lab, edge, first deploy | Supported (`fedora-coreos`, `ubuntu-core`, `nixos`) |
| **2** | **No etcd quorum.** A 2-node embedded-etcd cluster needs 2/2 for writes — losing *either* server halts cluster writes (worse control-plane availability than 1 server). | Avoid for HA; use 1 or 3 | Documented only ([docs/topologies.md](docs/topologies.md)) |
| **3** | **Minimum HA.** 3-node embedded etcd tolerates 1 server loss with full quorum; 2 losses keep existing pods serving read-only data plane while writes pause. | Production on-prem baseline | Supported (`fedora-coreos`, `node_count = 3` + rolling test) |
| **N (4+)** | **Scale-out HA.** Keep a 3-server (or 5-server) control plane and add dedicated worker nodes for workload capacity. | Growing fleets | Planned ([docs/roadmap.md](docs/roadmap.md)) |

See [docs/topologies.md](docs/topologies.md) for diagrams, failure modes, sizing, and ports. Optional extra: [docs/edge-traefik.md](docs/edge-traefik.md) (Traefik ACME edge).

## What "Gitless GitOps" Means Here

- **No Git server or Git credentials on prem:** Clusters never need SSH keys, PATs, or network access to GitHub/GitLab.
- **OCI artifacts as the delivery unit:** CI renders manifests (`kubectl kustomize`) and pushes them to an OCI registry (`flux push artifact`). Each cluster reconciles via Flux `OCIRepository` + `Kustomization` ([iac/gitops/flux-infra.yaml.tftpl](iac/gitops/flux-infra.yaml.tftpl), [iac/gitops/flux-app.yaml.tftpl](iac/gitops/flux-app.yaml.tftpl)).
- **Promotion by tag/digest:** Promote a tested build from staging to production by re-tagging or updating the OCI reference — no branch-merge drift. Flux supports cosign/notation signature verification on `OCIRepository`; the local airgap test harness currently uses an unsigned local registry ([docs/roadmap.md](docs/roadmap.md)).

## What Istio Gives You (In Plain Words)

- **Automatic mTLS (`STRICT`), no sidecars:** Istio runs in ambient mode. A per-node `ztunnel` encrypts and authenticates pod-to-pod traffic for every pod in a namespace labelled `istio.io/dataplane-mode: ambient`. Pods keep a single container, and your app speaks plain HTTP and never manages TLS certificates.
- **Zero-code telemetry:** The namespace waypoint (an Envoy proxy that istiod deploys from a Gateway API `Gateway`) emits Prometheus request metrics, JSON access logs, and OpenTelemetry traces to Tempo + Grafana. ztunnel adds L4 connection metrics.
- **Built-in resilience:** Retries, timeouts, and outlier detection (circuit breaking) live in `VirtualService` and `DestinationRule`; the waypoint enforces them, so they are not copied into every service.

## Glossary

| Term | Plain Meaning |
|---|---|
| **Gitless GitOps** | Reconciling cluster state from versioned OCI artifacts instead of pulling from a Git repo. |
| **OCI artifact** | A tarball of rendered YAML manifests stored in a container registry alongside container images. |
| **Flux `OCIRepository`** | Flux resource that polls an OCI registry tag/digest and verifies its integrity before applying. |
| **Ambient mesh** | Istio without sidecars: `ztunnel` (one per node) carries pod traffic over mTLS; a waypoint adds L7 features. |
| **Waypoint** | Per-namespace Envoy proxy (`waypoint` in `mvc`) for L7 routing, retries, request metrics and spans. |
| **mTLS (`STRICT`)** | Mutual TLS where both ends (ztunnels) verify each other's cluster-issued workload identity. |
| **etcd quorum** | Majority (`floor(N/2) + 1`) of control-plane nodes required for Kubernetes API writes (2 of 3). |
| **Kustomize overlay** | Environment-specific YAML patches layered on top of shared `manifests/base/`. |

## Troubleshooting Top 10

1. **Connections reset under `STRICT` mTLS / pod not in the mesh:** The namespace is missing `istio.io/dataplane-mode: ambient`, so ztunnel does not capture the pod (check `kubectl get pod -o jsonpath='{.metadata.annotations.ambient\.istio\.io/redirection}'` prints `enabled`). No restart is needed after labelling.
2. **Calls fail with TLS / 503 under `STRICT` mTLS:** App code is calling `https://` in-mesh; switch to plain `http` (`host:port` via [services/internal/serviceurl](services/internal/serviceurl/serviceurl.go)) so ztunnel originates mTLS.
3. **No L7 metrics or retries for a new service:** The Service is not behind the waypoint (namespace needs `istio.io/use-waypoint: waypoint`), or its port lacks `name: http-*` and `appProtocol: http` ([docs/onboarding-istio.md](docs/onboarding-istio.md)).
4. **Missing spans in Tempo:** App did not forward W3C `traceparent` headers or `OTEL_EXPORTER_OTLP_ENDPOINT` is unset.
5. **`istioctl analyze` says "No validation issues" on broken YAML:** Pass `--all-namespaces` (or `-n mvc`); offline analysis defaults to `default`.
6. **Flux `mvc-app` stuck waiting:** `mvc-app` has `dependsOn: mvc-infra`; check `kubectl -n flux-system get kustomization,ocirepository`.
7. **2-node cluster hangs on `kubectl apply`:** One node down breaks 2-node etcd quorum; deploy 1 or 3 servers ([docs/topologies.md](docs/topologies.md)).
8. **ImagePullBackOff airgapped:** Image missing from `airgap-bundle/oci-images/` or `imagePullPolicy` is `Always` instead of `IfNotPresent`.
9. **`tofu init` fails offline:** Pass `-plugin-dir=airgap-bundle/terraform-plugins` (see [DESIGN.md](DESIGN.md)).
10. **Leftover VM overlays after an interrupted e2e run:** Clean up with `rm -rf output/session`.

## Where to Go Next

- **Onboarding guides:** [docs/getting-started.md](docs/getting-started.md) · [docs/topologies.md](docs/topologies.md) · [docs/onboarding-istio.md](docs/onboarding-istio.md) · [docs/adding-a-service.md](docs/adding-a-service.md) · [docs/hybrid-cloud.md](docs/hybrid-cloud.md) · [docs/databases.md](docs/databases.md) · [docs/flux-oci-examples.md](docs/flux-oci-examples.md) · [docs/cncf-projects.md](docs/cncf-projects.md) · [docs/backup-recovery.md](docs/backup-recovery.md) · [docs/roadmap.md](docs/roadmap.md)
- **Bootable USB image:** [docs/usb-image.md](docs/usb-image.md) — UEFI x86_64 zip image with single-file `mvc.env` Flux OCI config and optional offline airgap bundle support.
- **Architecture & airgap internals:** [DESIGN.md](DESIGN.md)
- **Repo layout:** [iac/](iac/README.md) (Terraform, Butane, NixOS, Flux templates) · [manifests/](manifests/README.md) (Kustomize infra, base, overlays) · [services/](services/README.md) (Go Connect RPC example services) · [harness/](harness/README.md) (Proxmox + Ceph test harness) · [tests/](tests/README.md) (unit, e2e, rolling HA tests) · [fuzz/](fuzz/README.md) (Atheris fuzz targets)
