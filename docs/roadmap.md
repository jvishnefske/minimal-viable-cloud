# Roadmap & Known Gaps

This file tracks concrete gaps between what the repository currently implements/tests and the full multi-server + hybrid-cloud target state described in the onboarding docs.

## 1. Topology-Selecting IaC Variable & Worker-Node Support (1 / 2 / 3 / N Servers)

- **Current state:** [iac/terraform/variables.tf](../iac/terraform/variables.tf) selects the OS through `var.os_variant` (`fedora-coreos`, `ubuntu-core`, `nixos`) and the server count through `var.node_count` (`1`, or `3` with `var.ha_nodes`, Fedora CoreOS only). In [iac/terraform/modules/fedora_coreos/main.tf](../iac/terraform/modules/fedora_coreos/main.tf), every node joins as a `k3s server` (embedded etcd), and [manifests/overlays/fedora-coreos-ha/kustomization.yaml](../manifests/overlays/fedora-coreos-ha/kustomization.yaml) hardcodes `replicas: 3` with hard hostname anti-affinity.
- **Gap:**
  - Add a first-class topology input (e.g. `control_plane_count` of `1 | 3 | 5` and `worker_count` of `0..N`, rejecting `control_plane_count = 2` with a clear validation error about etcd quorum).
  - Add a worker-node (`k3s agent`) Terraform module so 4+ server clusters keep a 3-node etcd control plane while scaling compute horizontally.
  - Decouple Kustomize topology overlays (`single-node` vs `ha`) from OS distro overlays (`fedora-coreos`, `ubuntu-core`, `nixos`).
  - Extend HA provisioning beyond Fedora CoreOS to `ubuntu-core` and `nixos`.

## 2. Production OCI Registry TLS & Signed Gitless Artifacts

- **Current state:** [iac/gitops/flux-infra.yaml.tftpl](../iac/gitops/flux-infra.yaml.tftpl) and [iac/gitops/flux-app.yaml.tftpl](../iac/gitops/flux-app.yaml.tftpl) set `insecure: true` against the local airgap HTTP registry (`10.20.0.1:5000`) and do not configure `spec.verify`.
- **Gap:**
  - Serve the on-prem OCI registry over TLS using the session/cluster CA and remove `insecure: true`.
  - Sign OCI artifacts with Cosign (or Notation) and enable Flux `OCIRepository.spec.verify` so clusters reject unsigned or tampered bundles.

## 3. Three-Layer PKI & Hybrid-Cloud Multi-Cluster Automation

- **Current state:** [harness/tls.py](../harness/tls.py) builds a throwaway 2-layer CA only for Proxmox API and airgap HTTP downloads, and [manifests/istio-operator.yaml](../manifests/istio-operator.yaml) uses Istio's default self-signed CA. [docs/hybrid-cloud.md](hybrid-cloud.md) is untested design guidance.
- **Gap:**
  - Add documented, reproducible tooling (or cert-manager / Vault integration) for the offline root CA → per-cluster intermediate CA (`istio-system/cacerts`) → `istiod` workload leaf certificate hierarchy.
  - Add automated multi-cluster validation for both separate-mesh (`ServiceEntry` + gateway mTLS) and single-mesh (east-west gateway `:15443`) hybrid-cloud patterns.
