# Flux OCI example: digest-pinned operator -> signed database

[manifests/examples/cnpg-postgres/flux/](../manifests/examples/cnpg-postgres/flux/) deploys the
[CloudNativePG example](databases.md) the same gitless way MVC deploys `mvc-infra` and `mvc-app`:
two Flux OCI artifacts, reconciled in order. The operator is upstream content, so it is pinned by
digest; the database is your content, so it is accepted only with a valid cosign signature.

| Flux object (`flux-system`) | Artifact content | Integrity | Gate |
|---|---|---|---|
| `OCIRepository` + `Kustomization` `cnpg-operator` | The unmodified CNPG 1.31.0 release manifest (`cnpg-1.31.0.yaml`), mirrored as a Flux OCI artifact. Nothing of it is committed to this repository | `spec.ref.digest`; the Kustomization's `images` runs the controller by digest | `wait: true`: CRDs Established, controller and webhook rolled out (5m timeout) |
| `OCIRepository` + `Kustomization` `example-db` | `kubectl kustomize manifests/examples/cnpg-postgres/cluster` (namespace, 3-instance `Cluster`, psql smoke Job) | `spec.verify` (`provider: cosign`, `secretRef: mvc-examples-cosign`) | `dependsOn: cnpg-operator`; healthy when the `Cluster` `Ready` condition is `True` (CEL `healthCheckExprs`, 15m timeout). The one-shot smoke Job is not part of the gate |

With a public key, source-controller verifies offline (no Rekor or Fulcio lookup), so the same
setup works against an airgapped registry. A revision that is unsigned, or signed by another key,
gets `SourceVerified=False`, no artifact, and nothing is applied.

## Mirror the operator manifest

`ci/manifests.lock` pins the release asset by sha256 and its Flux artifact by digest. One command
downloads the asset (refusing a checksum mismatch), pushes it with `flux push artifact
--reproducible`, and fails unless the pushed digest is the pinned one:

```bash
python -m harness.upstream_manifests mirror --registry ghcr.io/<owner>
# -> oci://ghcr.io/<owner>/mirror/cloudnative-pg/operator-manifests:v1.31.0@sha256:fc367d26...
```

The digest depends on the asset and the flux CLI version (v2.10.2, the one CI installs), not on
the registry, so every mirror serves the artifact under the digest already written in
[cnpg-operator.yaml](../manifests/examples/cnpg-postgres/flux/cnpg-operator.yaml); only `spec.url`
changes. CI runs this command against `ghcr.io/jvishnefske` before the kind e2e. That package is
private like the other `mirror/` packages: mirror into your own registry, or add a pull Secret.

## Publish and sign the database artifact

```bash
registry=ghcr.io/<owner>
cosign generate-key-pair                       # keep cosign.key offline; commit nothing
cosign signing-config create --out signing-config.json   # no tlog/Fulcio: key-only, airgap-safe
out=$(mktemp -d)
kubectl kustomize manifests/examples/cnpg-postgres/cluster > "$out/all.yaml"
digest=$(flux push artifact "oci://$registry/mvc-example-db:v1" --path="$out" \
  --source="$(git config --get remote.origin.url)" --revision="v1@sha1:$(git rev-parse HEAD)" \
  --output=json | jq -r .digest)
cosign sign --yes --key cosign.key --signing-config signing-config.json "$registry/mvc-example-db@$digest"
```

Sign the digest, not the tag: a tag can be moved to content nobody signed, and Flux then rejects it.

## Deploy

```bash
kubectl -n flux-system create secret generic mvc-examples-cosign --from-file=mvc-examples.pub=cosign.pub
# Private registry only: a pull Secret, then add spec.secretRef to both OCIRepositories.
kubectl apply -k manifests/examples/cnpg-postgres/flux   # edit spec.url (both) and example-db's spec.ref.tag
flux reconcile kustomization cnpg-operator --with-source --timeout=6m
flux reconcile kustomization example-db --with-source --timeout=16m
kubectl -n example-db get cluster example-pg
```

The key must have the `.pub` extension inside the Secret; source-controller ignores other keys.
Rotate by adding the new public key to the Secret before signing with it, then removing the old one.

## Airgap

`scripts/prepare_airgap_bundle.py` stores the verified release manifest in
`airgap-bundle/upstream-manifests/`. On the airgapped side, fill the in-cluster registry from it
with the same command, which yields the same digest:

```bash
python -m harness.upstream_manifests mirror --offline --registry <REGISTRY_HOST>:5000 --insecure-registry
```

Then push the database artifact and its signature to that registry, point both `spec.url`s at it
(add `insecure: true` for a plain-HTTP registry), and stage the CNPG controller and
`ghcr.io/cloudnative-pg/postgresql` images (both digest-pinned in the example) in the bundle: this
example is not part of `mvc-infra`, so the default bundle does not carry those images.

## Verification

- `pytest -m unit tests/test_unit_cnpg_flux.py tests/test_unit_upstream_manifests.py`: object
  layout, the operator digest equal to the lock's, the controller image pin applied to the release
  manifest, the verify policy, `dependsOn` and health gates, rendering, the mirror command (staged
  file, flags, digest refusal), public-key Secret shape and condition parsing.
- `pytest -m kind tests/test_kind_flux_cnpg.py` (run by `.github/workflows/kind-e2e.yml` after the
  mirror step): reconciles on kind and asserts the operator source and Kustomization at the pinned
  digest, the controller running by image digest, `SourceVerified=True` on the signed database
  digest, the dependent Kustomization Ready, 3 ready PostgreSQL instances, the smoke Job connecting
  to the primary with the generated credentials, and `SourceVerified=False` with no artifact for an
  unsigned revision under the same policy.

Not covered: a run on the nested-KVM Proxmox tier or from an airgapped registry (the digest was
reproduced against a local plain-HTTP registry), and backup/PITR against a real object store (see
[backup-recovery.md](backup-recovery.md)).
