# CNCF project status of MVC components

MVC prefers CNCF **graduated** projects where one provides the required capability, and records
each exception below. Maturity levels come from the `project:` field of
[cncf/landscape `landscape.yml`](https://github.com/cncf/landscape/blob/master/landscape.yml),
checked on 2027-01-01. Re-check before relying on a level: projects move between levels.

## Platform (in the default `mvc-infra` / `mvc-app` path)

| Component | Role in MVC | CNCF level |
|---|---|---|
| Kubernetes | Cluster API | Graduated |
| containerd | Container runtime (k3s / MicroK8s) | Graduated |
| CoreDNS | Cluster DNS | Graduated |
| etcd | k3s HA datastore | Graduated |
| Istio | Service mesh, STRICT mTLS, ingress gateway | Graduated |
| Envoy | Ingress gateway and ambient waypoint proxy | Graduated |
| Flux | Gitless OCI GitOps (`mvc-infra` -> `mvc-app`) and the signed examples | Graduated |
| Prometheus | Metrics | Graduated |
| OpenTelemetry | Service tracing SDK and OTLP export | Graduated |

## Exceptions and non-graduated components

| Component | Level | Why it stays |
|---|---|---|
| Traefik (optional public edge, [edge-traefik.md](edge-traefik.md)) | Not CNCF | The only supported ACME TLS-ALPN-01 path. cert-manager (graduated) implements HTTP-01 and DNS-01, not TLS-ALPN-01, so it is not a drop-in replacement. |
| Grafana Tempo | Not CNCF | Trace store behind the Istio `Telemetry` provider, the Grafana datasource and the trace e2e. Jaeger (graduated) would need persistent storage, the same query/evidence tests and airgap images first. |
| Grafana | Not CNCF | Dashboards and the Prometheus/Tempo datasources used by the screenshot tests; no CNCF project provides dashboards. |
| k3s | Sandbox | Lightweight distribution on NixOS and Fedora CoreOS. It ships graduated components (containerd, CoreDNS, etcd). |
| MicroK8s | Not CNCF | Ubuntu Core distribution. |
| Flannel | Not CNCF | k3s default CNI. |
| OpenTofu | Sandbox | Provisions test-owned Proxmox VMs. |
| CloudNativePG (optional example, [databases.md](databases.md)) | Incubating | PostgreSQL operator; no graduated project manages PostgreSQL. |
| cosign / Sigstore | Not CNCF (OpenSSF) | Signs the Flux example artifacts. Flux (graduated) does the verification; Flux's other provider, Notary Project, is incubating. |
| Ceph, Proxmox VE | Not CNCF | Hypervisor and VM storage for the nested e2e tier, outside the Kubernetes cluster. |

## Follow-ups that need more than a rename

Each needs its own end-to-end evidence before MVC can switch:

- **cert-manager edge:** Flux ordering (CRDs before `Issuer`), an HTTP-01 solver reachable through
  the Istio gateway, HTTPS gateway port and routes, secret delivery and renewal, and all images in
  the airgap bundle. It still could not replace TLS-ALPN-01, only add an HTTP-01/DNS-01 option.
- **Jaeger instead of Tempo:** non-volatile storage, updated Istio provider, Grafana datasource
  and docs, the trace e2e passing on kind and the nested tier, and airgap images.
