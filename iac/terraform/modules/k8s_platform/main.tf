# OS-agnostic Kubernetes platform module: installs minimal Flux CD offline from the airgap mirror.
# Flux then installs Istio and the platform from the mvc-infra OCI artifact (iac/gitops/flux-infra.yaml.tftpl).

resource "null_resource" "flux" {
  triggers = {
    cluster_ready_id = var.cluster_ready_id
  }

  provisioner "local-exec" {
    interpreter = ["bash", "-euo", "pipefail", "-c"]
    command     = <<-EOT
      SSH_OPTS="-F /dev/null -i ${var.ssh_private_key_path} -o IdentitiesOnly=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10 -o BatchMode=yes -o LogLevel=ERROR"
      PROXY="ssh $SSH_OPTS -p ${var.proxmox_ssh_port} -W %h:%p root@${var.proxmox_ssh_host}"
      KUBECTL="${var.kubectl_cmd}"
      MANIFEST=/srv/airgap/manifests/flux-install.yaml

      # Apply CRDs first (wait for Established), then the controllers.
      split() {
        ssh $SSH_OPTS -p ${var.proxmox_ssh_port} root@${var.proxmox_ssh_host} \
          "python3 -c 'import sys,re; docs=re.split(r\"(?m)^---\\s*$\", open(sys.argv[1]).read()); crd=sys.argv[2]==\"crds\"; print(\"\\n---\\n\".join(d for d in docs if d.strip() and crd == bool(re.search(r\"(?m)^kind:\\s*CustomResourceDefinition\\b\", d))))' $MANIFEST $1"
      }
      on_vm() { ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${var.ssh_user}@${var.vm_ip} "$@"; }

      split crds | on_vm "$KUBECTL apply -f -"
      on_vm "$KUBECTL wait --for=condition=Established crd --all --timeout=2m"
      split rest | on_vm "$KUBECTL apply -f -"
      if ! on_vm "$KUBECTL -n flux-system wait --for=condition=Available deployment/source-controller deployment/kustomize-controller --timeout=4m"; then
        on_vm "$KUBECTL -n flux-system get pods -o wide; $KUBECTL -n flux-system describe pods || true" >&2 || true
        exit 1
      fi
    EOT
  }
}
