# On-Prem Deployment Topologies (1 / 2 / 3 / N Servers)

Minimal Viable Cloud is built for teams deploying on physical or virtual servers on prem. This guide is blunt about what actually survives failures at each server count, how to size hardware, which ports must be open, and what the current IaC supports today versus what is on the [roadmap](roadmap.md).

## Quick Comparison

| Topology | Control Plane | Etcd Quorum (`floor(M/2)+1`) | Fault Tolerance | Current IaC Support |
|---|---|---|---|---|
| **1 server** | 1 server (k3s or MicroK8s) | 1 of 1 (SQLite or single etcd) | **None** (any host failure = total outage) | `os_variant`: `fedora-coreos`, `ubuntu-core`, `nixos` |
| **2 servers** | 2 servers (embedded etcd) | **2 of 2** | **None for writes** (worse than 1 server!) | Not recommended; no dedicated overlay |
| **3 servers** | 3 servers (embedded etcd) | 2 of 3 | **1 server failure** (full HA); 2 failures = read-only data plane | `os_variant = "fedora-coreos"`, `node_count = 3` + `manifests/overlays/fedora-coreos-ha` |
| **N servers (4+)** | 3 (or 5) control-plane servers + `N - 3` workers | 2 of 3 (or 3 of 5) | 1 (or 2) control-plane losses + worker capacity loss | Gap — worker module & topology selector tracked in [roadmap.md](roadmap.md) |

---

## 1 Server (Single Node — Dev, Lab, Edge)

```mermaid
flowchart TD
  client["Clients / Operators"] --> node1["Server 1 (k3s or MicroK8s)"]
  subgraph node1_box["Single Server"]
    node1 --> istiod["istiod + Flux controllers"]
    node1 --> apps["App pods (ambient: ztunnel + waypoint, no sidecars)"]
    node1 --> obs["Tempo + Prometheus + Grafana"]
  end
  reg["OCI Registry (on-host or LAN)"] -. "Flux OCIRepository pull" .-> istiod
```

- **What works:** Full Istio `STRICT` mTLS, gitless Flux reconciliation, OTel tracing, Prometheus, and Grafana.
- **What fails:** Losing the server (hardware fault, OS reboot, kernel upgrade) takes down both the control plane and all services.
- **How to run today:** Set `os_variant` to `fedora-coreos`, `ubuntu-core`, or `nixos` in [iac/terraform/variables.tf](../iac/terraform/variables.tf), paired with the matching overlay under [manifests/overlays/](../manifests/README.md).

---

## 2 Servers (The Quorum Trap)

```mermaid
flowchart LR
  subgraph s1["Server 1"]
    etcd1["k3s server + etcd (1)"]
    app1["App replica 1"]
  end
  subgraph s2["Server 2"]
    etcd2["k3s server + etcd (2)"]
    app2["App replica 2"]
  end
  etcd1 <-->|"Quorum needs 2/2"| etcd2
```

- **Why 2 servers is NOT HA:** Raft/etcd requires a strict majority (`floor(2/2) + 1 = 2`). If **either** server reboots or loses power, only 1 of 2 etcd members remains, so **etcd immediately loses write quorum**. The Kubernetes API becomes read-only/unavailable, pods cannot be rescheduled onto the survivor, and Flux cannot reconcile. Statistically, two servers have *twice* the failure rate of one server for control-plane availability.
- **When people still use 2 physical hosts:**
  - Put a **1-server** control plane on Host 1 and a **worker agent** on Host 2 (apps have 2 replicas across hosts, but Host 1 is still a single point of control-plane failure; pods on Host 2 keep serving existing traffic while Host 1 reboots).
  - Or add a tiny **3rd witness/arbiter** (even a small VM/mini-PC running k3s server with a `NoSchedule` taint for workloads, plus external Ceph/storage witness if using distributed storage) to reach a real 3-member etcd quorum.
- **Current IaC status:** MVC intentionally does not ship a 2-server HA overlay. Start with 1 server for non-HA or jump to 3 servers for HA.

---

## 3 Servers (Minimum True HA — Supported Today)

```mermaid
flowchart TD
  ext["External TCP/HTTP Load Balancer (port 8088 -> NodePort 30080)"]
  ext --> gw1["Node 1: fcos-ha-1 (10.20.0.11)"]
  ext --> gw2["Node 2: fcos-ha-2 (10.20.0.12)"]
  ext --> gw3["Node 3: fcos-ha-3 (10.20.0.13)"]

  subgraph cluster["3-Node Embedded-etcd k3s Cluster (fedora-coreos-ha)"]
    gw1 <-->|"etcd Raft 2379/2380 + VXLAN 8472"| gw2
    gw2 <-->|"etcd Raft 2379/2380 + VXLAN 8472"| gw3
    gw1 <-->|"etcd Raft 2379/2380 + VXLAN 8472"| gw3
  end

  reg["OCI Registry (10.20.0.1:5000)"] -. "Flux OCIRepository pull" .-> cluster
```

MVC ships and tests this topology in [iac/terraform/modules/fedora_coreos/main.tf](../iac/terraform/modules/fedora_coreos/main.tf) (`node_count = 3`), [manifests/overlays/fedora-coreos-ha/kustomization.yaml](../manifests/overlays/fedora-coreos-ha/kustomization.yaml), and [tests/test_rolling_poweroff.py](../tests/test_rolling_poweroff.py):

- **Control plane:** 3 Fedora CoreOS nodes running `k3s server --cluster-init` (node 1) and `k3s server --server https://<node1>:6443` (nodes 2 & 3) with embedded etcd (`quorum = 2/3`).
- **Workloads & Ingress:** `manifests/overlays/fedora-coreos-ha/` sets `replicas: 3` with hard pod anti-affinity (`kubernetes.io/hostname`) on `time-server` and `time-interval-server`, plus `PodDisruptionBudget` (`minAvailable: 1`) and Istio retries + outlier detection ([ha-resilience.yaml](../manifests/overlays/fedora-coreos-ha/ha-resilience.yaml)). The shared `mvc-ingressgateway` in [manifests/infra/istio-gateway.yaml](../manifests/infra/istio-gateway.yaml) is a DaemonSet (one pod per node) behind NodePort `30080` / health `30021` with `externalTrafficPolicy: Local`, so every node passes the LB health check on any node count.
- **What fails and what survives (verified design in `tests/test_rolling_poweroff.py`):**
  - **1 server hard power-off (2/3 remaining):** Full etcd quorum holds; API stays read/write; external LB drops the dead NodePort backend; Istio retries and outlier detection eject dead endpoints in ~1 s; traffic keeps flowing.
  - **2 servers hard power-off (1/3 remaining):** Embedded etcd loses write quorum (no scheduling, no API writes, no Flux applies), **but** the surviving node's local `mvc-ingressgateway`, `time-interval-server`, and `time-server` pods continue serving existing data-plane requests until the powered-off nodes return and quorum recovers.
  - **All 3 servers lost / simultaneous storage loss:** Total outage; recover from etcd snapshot + re-reconcile gitless OCI artifacts via Flux.

---

## N Servers (4+ Servers — Scale-Out HA)

```mermaid
flowchart TD
  lb["External LB (k8s API :6443 + Ingress :30080)"]
  subgraph cp["Control Plane (3 servers, embedded etcd)"]
    cp1["Control Plane 1"]
    cp2["Control Plane 2"]
    cp3["Control Plane 3"]
  end
  subgraph workers["Worker Pool (N - 3 servers, k3s agent)"]
    w1["Worker 1"]
    w2["Worker 2"]
    wn["Worker N-3"]
  end
  lb --> cp
  lb --> workers
  cp --- workers
```

- **Keep the etcd control plane odd and small (3 servers up to ~50 workers; 5 servers only for very large clusters):** Adding more etcd members *slows* write consensus without improving read throughput.
- **Scale workload capacity with worker nodes (`k3s agent`):** Workers join the control plane over port `6443`, do not run etcd, and can be added/drained/replaced freely without affecting Raft quorum.
- **Current IaC gap:** Today, `iac/terraform/modules/fedora_coreos` with `node_count = 3` joins every node in `var.ha_nodes` as a `k3s server`, and `manifests/overlays/fedora-coreos-ha` pins `replicas: 3` with hard host anti-affinity. Adding a dedicated worker module and a topology-selecting variable (`server_count` / `worker_count`) is tracked in [docs/roadmap.md](roadmap.md).

---

## Resource Sizing

| Tier | Per-Node Test Harness Default (`harness/config.py`) | Recommended Production Baseline (Per Node) | Notes |
|---|---|---|---|
| **1 server** | 4 vCPU, 4.5 GiB RAM (`4608 MiB`), 20 GB disk | 4–8 vCPU, 16 GiB RAM, 100 GB SSD/NVMe | Runs k3s + Istio + Flux + Prometheus/Tempo/Grafana + your apps |
| **3 servers (HA)** | 2 vCPU, 3.5 GiB RAM (`3584 MiB`), 20 GB disk | 4–8 vCPU, 16–32 GiB RAM, 100+ GB SSD/NVMe | Fast disk IOPS matters for embedded etcd (`fsync` latency < 10 ms) |
| **N servers (workers)** | *(planned)* | Control plane: 4 vCPU / 8–16 GiB; Workers: size to app workloads (no per-pod sidecar; one ztunnel per node, one waypoint per namespace) | Istio proxy defaults in [istio-operator.yaml](../manifests/istio-operator.yaml): `10m`/`64Mi` request, `500m`/`256Mi` limit |

Also plan for the **airgap / OCI infrastructure** if running disconnected: ~11 GB for `airgap-bundle/` plus registry storage for your service images and OCI manifest artifacts.

---

## Networking & Required Ports

The local harness address plan lives in [harness/network.toml](../harness/network.toml) (`10.20.0.0/24` on `vmbr0`, gateway `10.20.0.1`). For physical/VLAN on-prem deployments, allow the following traffic between nodes and from operators:

| Port / Protocol | Direction | Purpose |
|---|---|---|
| `6443/TCP` (k3s) or `16443/TCP` (MicroK8s) | Operators, workers, LB → Control plane | Kubernetes API server |
| `2379–2380/TCP` | Control plane ↔ Control plane | Embedded etcd client & peer Raft traffic (3+ servers) |
| `10250/TCP` | Control plane ↔ All nodes | Kubelet API (logs, exec, metrics) |
| `8472/UDP` | All nodes ↔ All nodes | k3s Flannel VXLAN pod overlay network |
| `15012/TCP`, `15017/TCP` | All nodes → `istiod` | Istio xDS config (ztunnel, waypoint, gateway) & gateway injector webhook |
| `30080/TCP`, `30021/TCP` | External LB → Nodes | `mvc-ingressgateway` NodePort HTTP/2 & `/healthz/ready` (DaemonSet: every node has a local gateway) |
| `30300/TCP`, `30320/TCP` | Operators → Nodes (internal) | Grafana & Tempo NodePorts (observability) |
| `5000/TCP` (or `443/TCP`) | All nodes → OCI registry | Flux `OCIRepository` pulls & container image pulls |
| `8090/TCP` (HTTPS) | Provisioning nodes → Airgap server | Offline bootstrap downloads (k3s binary, images) in airgapped runs |

For **3+ servers**, place an external TCP load balancer (HAProxy, keepalived + Envoy, F5, or hardware LB) in front of the control-plane nodes on `:6443` and in front of ingress nodes on `:30080` (health-checking `:30021/healthz/ready`).

## What Exists Today vs. Roadmap

Today, you choose between single-node and 3-node HA via `var.node_count` in [iac/terraform/variables.tf](../iac/terraform/variables.tf):

- `fedora-coreos`, `ubuntu-core`, `nixos` → 1-server cluster + matching overlay under `manifests/overlays/<distro>`
- `fedora-coreos` + `node_count = 3` + `var.ha_nodes` (3 nodes) → 3-server HA cluster + `manifests/overlays/fedora-coreos-ha`

Decoupling a `servers` count (`1 | 2 | 3 | N`) from OS selection and adding worker-node pools is documented as an open item in [docs/roadmap.md](roadmap.md).
