# Flux OCI example: signed operator -> database dependency

[manifests/examples/flux-oci-cnpg/](../manifests/examples/flux-oci-cnpg/) deploys the
[CloudNativePG example](databases.md) the same gitless way MVC deploys `mvc-infra` and `mvc-app`:
two Flux OCI artifacts, reconciled in order, each accepted only with a valid cosign signature.

| Flux object (`flux-system`) | Artifact content | Gate |
|---|---|---|
| `OCIRepository` + `Kustomization` `cnpg-operator` | `kubectl kustomize manifests/examples/cnpg-postgres/operator` (CNPG 1.31.0 release manifest pinned by sha256 in `ci/manifests.lock`, digest-pinned controller) | `wait: true`: CRDs Established, controller and webhook rolled out (5m timeout) |
| `OCIRepository` + `Kustomization` `example-db` | `kubectl kustomize manifests/examples/cnpg-postgres/cluster` (namespace, 3-instance `Cluster`, psql smoke Job) | `dependsOn: cnpg-operator`; healthy when the `Cluster` `Ready` condition is `True` (CEL `healthCheckExprs`, 15m timeout). The one-shot smoke Job is not part of the gate |

Both sources set `spec.verify` (`provider: cosign`, `secretRef: mvc-examples-cosign`). With a
public key, source-controller verifies offline (no Rekor or Fulcio lookup), so the same setup works
against an airgapped registry. A revision that is unsigned, or signed by another key, gets
`SourceVerified=False`, no artifact, and nothing is applied.

## Publish and sign

```bash
registry=ghcr.io/<owner>
cosign generate-key-pair                       # keep cosign.key offline; commit nothing
cosign signing-config create --out signing-config.json   # no tlog/Fulcio: key-only, airgap-safe
python -m harness.upstream_manifests fetch    # the pinned CNPG release manifest the operator artifact renders
publish() {  # <repo suffix> <cnpg-postgres subdir> <tag>
  out=$(mktemp -d)
  kubectl kustomize "manifests/examples/cnpg-postgres/$2" > "$out/all.yaml"
  digest=$(flux push artifact "oci://$registry/mvc-example-$1:$3" --path="$out" \
    --source="$(git config --get remote.origin.url)" --revision="$3@sha1:$(git rev-parse HEAD)" \
    --output=json | jq -r .digest)
  cosign sign --yes --key cosign.key --signing-config signing-config.json "$registry/mvc-example-$1@$digest"
}
publish cnpg-operator operator 1.31.0
publish db cluster v1
```

Sign the digest, not the tag: a tag can be moved to content nobody signed, and Flux then rejects it.

## Deploy

```bash
kubectl -n flux-system create secret generic mvc-examples-cosign --from-file=mvc-examples.pub=cosign.pub
# Private registry only: a pull Secret, then add spec.secretRef to both OCIRepositories.
kubectl apply -k manifests/examples/flux-oci-cnpg     # edit spec.url / spec.ref.tag for your registry
flux reconcile kustomization cnpg-operator --with-source --timeout=6m
flux reconcile kustomization example-db --with-source --timeout=16m
kubectl -n example-db get cluster example-pg
```

The key must have the `.pub` extension inside the Secret; source-controller ignores other keys.
Rotate by adding the new public key to the Secret before signing with it, then removing the old one.

For an airgapped cluster, push the same artifacts and signatures to the in-cluster registry and
stage the CNPG controller and `ghcr.io/cloudnative-pg/postgresql` images (both digest-pinned in the
example's manifests) in the airgap bundle: this example is not part of `mvc-infra`, so the default
bundle does not carry them.

## Verification

- `pytest -m unit tests/test_unit_flux_oci_example.py`: object layout, verify policy on every
  source, `dependsOn` and health gates, rendering, public-key Secret shape and condition parsing.
- `pytest -m kind tests/test_kind_flux_cnpg.py` (run by `.github/workflows/kind-e2e.yml`): pushes
  both artifacts to GHCR, signs them with a throwaway key, reconciles on kind, and asserts
  `SourceVerified=True` on the signed digests, the dependent Kustomization Ready, 3 ready
  PostgreSQL instances, the smoke Job connecting to the primary with the generated credentials,
  and `SourceVerified=False` with no artifact for an unsigned revision under the same policy.

Not covered: a run on the nested-KVM Proxmox tier or from an airgapped registry, and backup/PITR
(see [backup-recovery.md](backup-recovery.md)).
