# Public edge: Traefik with ACME (TLS-ALPN-01 / HTTP-01)

`manifests/edge/traefik` is an optional edge in front of the mesh. Traefik terminates TLS on
80/443, obtains certificates itself (Let's Encrypt via **TLS-ALPN-01** on 443, **HTTP-01** on 80 as
fallback), and forwards plain HTTP to `mvc/mvc-ingressgateway`. Service repos are unchanged: their
`VirtualService`s still bind `mvc/mvc-gateway`, and the original `Host` header is preserved.

```
client --TLS--> Traefik (traefik-edge, hostPort 80/443 -> containerPort 8000/8443) --HTTP--> mvc-ingressgateway --mTLS--> pods
```

k3s's bundled Traefik stays disabled (`iac/nixos/k3s-server.nix`); this is a separate pinned
Deployment (image pinned by digest; not in `ci/images.lock` because the kind preview never runs it).

## Deploy

```bash
kubectl apply -k manifests/edge/traefik
```

Defaults use Let's Encrypt **staging**. For production, overlay `config/static.conf`
(`email`, `caServer: https://acme-v02.api.letsencrypt.org/directory`) and add a `tls.certResolver: le`
with `domains` to the `to-mesh-https` router (or per-host routers) in `config/dynamic.conf`.

## Constraints

- **TLS-ALPN-01 needs port 443 reachable end to end, with L4 passthrough** to this pod. No L7 proxy
  (Cloudflare orange cloud, HTTP load balancers) in between, and no wildcards.
- **One replica.** OSS Traefik cannot share `acme.json` between instances; the PVC is RWO and the
  Deployment uses `Recreate`. For HA edge or wildcards, use cert-manager with DNS-01 instead
  (Traefik can then read the resulting Secret).
- `hostPort` 80/443 maps at L4 to unprivileged container ports 8000 (`web`) and 8443 (`websecure`),
  with `/ping` on 8080, so Traefik runs non-root with `capabilities.drop: [ALL]` and no added Linux
  capabilities (no `NET_BIND_SERVICE`). This still means one edge pod per node and free host ports
  80/443; the Istio gateway remains on NodePort 30080 for in-cluster/LAN use.
- Not part of `mvc-infra` or the kind preview: ACME cannot be validated from a throwaway cluster.

Tests: `tests/test_unit_traefik_edge.py`.
