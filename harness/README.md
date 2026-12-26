# Airgapped Test Harness (`harness/`)

Python harness used exclusively by `tests/` to boot a nested-KVM Proxmox VE 8 + Ceph instance offline (`-netdev user,restrict=on`), serve the airgap bundle over HTTPS, and verify Istio + OTel observability. `iac/` has zero dependency on this directory.

## Key Modules

- [config.py](config.py) & [network.toml](network.toml) — Single source of truth for bundle paths, `MVC_*` env vars, bridge subnet (`10.20.0.0/24`), DHCP pool, and guest VM specs.
- [proxmox.py](proxmox.py) — QEMU Proxmox VE lifecycle, SSH/port-forward helpers, Ceph RBD template streaming, and cleanup handlers.
- [images.py](images.py) — Guest OS image preparation and Proxmox VM image helpers.
- [tls.py](tls.py) — Throwaway per-session CA issuing verified TLS certs for the Proxmox API and airgap artifact server.
- [airgap_http_server.py](airgap_http_server.py) — Confined HTTPS server exposing `airgap-bundle/` on the Proxmox bridge.
- [observability.py](observability.py) — Tempo exact-trace verification (including per-hop Istio Envoy spans), Prometheus metric checks, and Playwright Grafana screenshots.
- [rolling.py](rolling.py) — Continuous load generator, etcd quorum/health probe parser, and failure-window audit builder for 3-node HA rolling power-off tests.

See [DESIGN.md](../DESIGN.md) for host requirements and `MVC_*` configuration variables.
