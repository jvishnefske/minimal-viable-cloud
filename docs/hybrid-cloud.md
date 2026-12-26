# Hybrid Cloud Architecture (On-Prem + Public Cloud)

> **Design guidance (untested):** Nothing in this document has been executed or verified in this repository's CI or e2e test suite. Treat every architecture pattern, manifest sketch, and failure-mode note below as design guidance until automated multi-cluster tests land (see [roadmap.md](roadmap.md)).

Many teams start on prem with 1–3 servers and later add a public cloud cluster (EKS, GKE, AKS, or cloud VMs) for burst capacity, external-facing APIs, managed cloud services, or disaster recovery. MVC's two core building blocks — **gitless OCI artifacts** and **Istio** — extend naturally across on-prem and cloud without exposing a Git server or duplicating your base service manifests.

---

## 1. Mesh Topology Options

Choose the simplest option that meets your security and blast-radius requirements.

### Option A: Single Mesh, Multi-Cluster with East-West Gateways (Primary-Primary on Different Networks)

```mermaid
flowchart LR
  subgraph onprem["On-Prem Cluster (network-onprem)"]
    op_istiod["istiod (local control plane)"]
    op_svc["On-Prem Services + Sidecars"]
    op_ew["East-West Gateway (:15443)"]
    op_svc --> op_ew
  end

  subgraph cloud["Public Cloud Cluster (network-cloud)"]
    cl_istiod["istiod (local control plane)"]
    cl_svc["Cloud Services + Sidecars"]
    cl_ew["East-West Gateway (:15443)"]
    cl_ew --> cl_svc
  end

  op_ew <-->|"mTLS Passthrough (SNI auto-passthrough, shared Root CA)"| cl_ew
```

- **How it works:** Both clusters run their own local `istiod` (primary-primary, never remote-only over a WAN) and share a common trust root. Each cluster exposes an Istio east-west gateway (`:15443`, `AUTO_PASSTHROUGH`), and services call each other using normal Kubernetes DNS names (e.g. `orders.mvc.svc.cluster.local`). Envoy routes locally first and fails over across the WAN via the east-west gateway.
- **Pros:** Transparent service discovery, uniform `AuthorizationPolicy` using SPIFFE identities, seamless locality failover.
- **Cons:** Requires cross-cluster API-server endpoint discovery (remote kubeconfig secrets) or DNS federation, tighter Istio version coupling across sites, and larger blast radius if a bad mesh-wide policy is pushed.

### Option B: Separate Meshes with `ServiceEntry` + Explicit Gateway Federation

```mermaid
flowchart LR
  subgraph onprem["On-Prem Mesh (independent)"]
    op_app["On-Prem App"] --> op_egress["Egress / Direct TLS"]
  end

  subgraph cloud["Public Cloud Mesh (independent)"]
    cl_igw["Cloud Ingress Gateway (:443 mTLS)"] --> cl_app["Cloud App"]
  end

  op_egress -->|"ServiceEntry + DestinationRule (mTLS over WAN)"| cl_igw
```

- **How it works:** Each cluster runs an independent Istio mesh with no cross-cluster kubeconfig secrets. Only explicitly chosen APIs cross the boundary: the provider exposes a `Gateway` + `VirtualService` over TLS/mTLS, and the caller declares a `ServiceEntry` + `DestinationRule` pointing at the remote gateway hostname.
- **Pros:** Small blast radius, independent Kubernetes and Istio upgrade schedules, zero API-server connectivity required across the WAN, simpler firewall rules and ownership boundaries.
- **Cons:** You explicitly declare each cross-site dependency (`ServiceEntry`) instead of automatic mesh-wide discovery.

### Which Option Should You Pick?

| Criterion | Option A: Single Mesh (East-West) | Option B: Separate Meshes (`ServiceEntry`) |
|---|---|---|
| Cross-site APIs | Many services calling across sites | A handful of well-defined APIs |
| Team & upgrade cadence | Same platform team upgrades both sites together | Independent teams or staggered maintenance windows |
| WAN reliability | Stable low-latency VPN / Direct Connect / Interconnect | Intermittent or high-latency WAN / strict firewall |
| Blast radius | Larger (shared mesh config & endpoint discovery) | Smaller (explicit gateway boundary) |

**Recommendation for newcomers:** Start with **Option B (Separate Meshes)** unless you specifically need transparent cross-cluster pod failover. Both options benefit from a shared trust root and shared gitless OCI delivery.

---

## 2. Shared Trust Root: Three-Layer PKI

Whether you pick Option A (required for seamless pod-to-pod mTLS) or Option B (recommended for clean gateway-to-gateway mTLS), both sites should chain up to a **single organization trust root** without ever copying the root private key into any cluster.

```mermaid
flowchart TD
  root["Layer 1: Offline Root CA (airgapped / HSM, long-lived)"]
  root --> int_op["Layer 2: On-Prem Intermediate CA (istio-system/cacerts)"]
  root --> int_cl["Layer 2: Cloud Intermediate CA (istio-system/cacerts)"]
  int_op --> leaf_op["Layer 3: On-Prem Workload Leaf SVIDs (istiod auto-rotated, hours)"]
  int_cl --> leaf_cl["Layer 3: Cloud Workload Leaf SVIDs (istiod auto-rotated, hours)"]
```

- **Layer 1 — Offline Root CA:** Long-lived root key kept offline (HSM or airgapped signing workstation). Only the public `root-cert.pem` is distributed to clusters.
- **Layer 2 — Per-Cluster Issuing / Intermediate CA:** Each cluster gets its **own** intermediate certificate and private key signed by the offline root, mounted as `Secret/cacerts` in `istio-system` (or issued dynamically via cert-manager + Vault / KMS). Compromising a cloud cluster only requires revoking/rotating that cluster's intermediate — the on-prem intermediate and offline root stay intact.
- **Layer 3 — Workload Leaf Certificates (SPIFFE SVIDs):** `istiod` automatically signs short-lived (default 24 h) workload leaf certs for every Envoy sidecar and rotates them with zero downtime.

> **Current state in this repo:** No three-layer PKI documentation or Istio `cacerts` automation exists in this repository yet. Today, [harness/tls.py](../harness/tls.py) generates a 2-layer throwaway session CA strictly for the test harness's Proxmox API and airgap HTTP server, and [manifests/istio-operator.yaml](../manifests/istio-operator.yaml) uses Istio's default self-signed CA. Three-layer PKI setup is tracked in [docs/roadmap.md](roadmap.md).

---

## 3. Gitless OCI Artifact Delivery Across On-Prem and Cloud

Gitless GitOps shines in hybrid cloud because neither cluster needs Git access, and both reconcile the exact same versioned OCI bundles:

```mermaid
flowchart LR
  ci["CI Pipeline (kustomize + flux push + cosign sign)"] --> reg["Primary OCI Registry (e.g. GHCR / Harbor / Cloud Registry)"]
  reg -->|"Direct pull (TLS + signature verify)"| cloud["Cloud Cluster (Flux OCIRepository)"]
  reg -->|"Pull-through mirror OR skopeo/airgap sync"| mirror["On-Prem OCI Mirror (Harbor / CNCF distribution)"]
  mirror -->|"LAN pull (survives WAN outage)"| onprem["On-Prem Cluster (Flux OCIRepository)"]
```

- **One base, two overlays:** Keep shared service YAML in `manifests/base/` and add site-specific overlays (e.g. `manifests/overlays/onprem-ha/` and `manifests/overlays/cloud-prod/`) for differences like ingress class, replica count, or `ServiceEntry` endpoints.
- **Connected hybrid:** Both clusters pull `oci://<REGISTRY>/mvc-infra:<TAG>` and `oci://<REGISTRY>/mvc-app:<TAG>` directly over TLS.
- **Intermittent or airgapped on-prem:** Run an on-prem pull-through mirror (or replicate artifacts with `skopeo copy` / `oras cp` / an airgap bundle transfer) so on-prem pods and Flux reconciliations never stall when the WAN drops.
- **Integrity & promotion:** Pin artifacts by immutable tag or `@sha256:...` digest, sign them in CI (Cosign/Notation), and enable Flux `OCIRepository.spec.verify` in production (tracked in [docs/roadmap.md](roadmap.md)).

---

## 4. Failure, Latency, and Operations Considerations

1. **Surviving WAN partitions (autonomy first):**
   - Always run a **local `istiod` and local Flux controllers** on prem. Never rely on a cloud-hosted control plane to serve xDS or admit pods on prem — if the VPN drops, on-prem pods would fail to restart or rotate certs.
   - Mirror container images and OCI artifacts locally so pod rescheduling works offline.
2. **Latency and locality-weighted routing:**
   - Keep chatty RPC loops (like `time-interval-server` → `time-server`) inside the same site. Round-trip WAN latency (10–80 ms vs <1 ms LAN) multiplies quickly on sequential calls.
   - In Option A, configure Istio `localityLbSetting` alongside `outlierDetection` (see [ha-resilience.yaml](../manifests/overlays/fedora-coreos-ha/ha-resilience.yaml)) so Envoy prefers local-region/local-zone endpoints and only spills over to the remote cluster when local pods fail health checks.
3. **Egress cost and data gravity:**
   - Cloud egress fees add up fast for high-volume telemetry. Keep raw Prometheus scraping, Envoy access logs, and full Tempo traces local to each site, and federate only aggregated metrics or sampled traces if you need a single pane of glass.
4. **Clock synchronization:**
   - Run NTP/chrony on both sides. Significant clock skew breaks mTLS certificate `NotBefore`/`NotAfter` validation and scrambles cross-site OpenTelemetry trace timelines.
5. **Service naming and `serviceurl`:**
   - Keep services configured via host-only environment variables (see [services/internal/serviceurl/serviceurl.go](../services/internal/serviceurl/serviceurl.go)) so switching an upstream from a local Service (`time-server:8080`) to a federated hostname (`time-server.cloud.internal:8080`) requires only an overlay env patch, with zero code changes.
