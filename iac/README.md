# Infrastructure as Code (`iac/`)

Standalone, pytest-free OpenTofu/Terraform modules, immutable OS configs, and Flux gitless GitOps templates.

## Layout

- `terraform/` — Root OpenTofu configuration ([main.tf](terraform/main.tf), [variables.tf](terraform/variables.tf), [outputs.tf](terraform/outputs.tf)) dispatching on `var.os_variant` (`fedora-coreos`, `ubuntu-core`, `nixos`; Fedora CoreOS takes `node_count` 1 or 3 for embedded-etcd HA) over a uniform OS module output contract, followed by the OS-agnostic `modules/k8s_platform` (offline Istio + Flux CRDs and controllers).
- `butane/` — Fedora CoreOS Butane YAML template ([fedora-coreos.bu.tftpl](butane/fedora-coreos.bu.tftpl)) and Terraform external data-source compiler ([butane_compile.py](butane/butane_compile.py)) producing Ignition JSON + SHA-256 replacement hash.
- `cloud-init/` — Ubuntu Core 26 NoCloud template ([ubuntu-core.yaml.tftpl](cloud-init/ubuntu-core.yaml.tftpl)).
- `nixos/` — NixOS k3s VM image definitions ([vm-host.nix](nixos/vm-host.nix), [k3s-server.nix](nixos/k3s-server.nix), [k3s-node.nix](nixos/k3s-node.nix)).
- `gitops/` — Flux `OCIRepository` + `Kustomization` templates ([flux-infra.yaml.tftpl](gitops/flux-infra.yaml.tftpl), [flux-app.yaml.tftpl](gitops/flux-app.yaml.tftpl)).

## Validate Offline

```bash
nix develop --command bash -c '
  set -euo pipefail
  tofu fmt -check -recursive iac/terraform
  tmp=$(mktemp -d) && trap "rm -rf $tmp" EXIT
  cp -r iac "$tmp/iac"
  cd "$tmp/iac/terraform"
  tofu init -backend=false -input=false
  tofu validate
'
```

See [DESIGN.md](../DESIGN.md) for architecture details and [docs/topologies.md](../docs/topologies.md) for server topologies.
