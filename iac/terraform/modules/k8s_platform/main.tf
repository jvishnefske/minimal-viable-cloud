# OS-agnostic Kubernetes platform module:
# Installs Istio (when enable_istio = true) and minimal Flux CD offline from the airgap mirror.

resource "null_resource" "istio_and_flux" {
  triggers = {
    cluster_ready_id = var.cluster_ready_id
    enable_istio     = tostring(var.enable_istio)
  }

  provisioner "local-exec" {
    interpreter = ["bash", "-euo", "pipefail", "-c"]
    command     = <<-EOT
      SSH_OPTS="-F /dev/null -i ${var.ssh_private_key_path} -o IdentitiesOnly=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10 -o BatchMode=yes -o LogLevel=ERROR"
      PROXY="ssh $SSH_OPTS -p ${var.proxmox_ssh_port} -W %h:%p root@${var.proxmox_ssh_host}"
      KUBECTL="${var.kubectl_cmd}"

      # Apply CRDs first (wait for Established), then remaining resources cleanly with no blind `|| true`.
      apply_split_manifest() {
        local remote_yaml="$1"
        local extra_flags="$2"

        ssh $SSH_OPTS -p ${var.proxmox_ssh_port} root@${var.proxmox_ssh_host} \
          "python3 -c 'import sys,re; docs=re.split(r\"(?m)^---\\s*$\", open(sys.argv[1]).read()); print(\"\\n---\\n\".join(d for d in docs if re.search(r\"(?m)^kind:\\s*CustomResourceDefinition\\b\", d)))' $remote_yaml" \
          | ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${var.ssh_user}@${var.vm_ip} "$KUBECTL apply $extra_flags -f -"

        ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${var.ssh_user}@${var.vm_ip} \
          "$KUBECTL wait --for=condition=Established crd --all --timeout=2m"

        ssh $SSH_OPTS -p ${var.proxmox_ssh_port} root@${var.proxmox_ssh_host} \
          "python3 -c 'import sys,re; docs=re.split(r\"(?m)^---\\s*$\", open(sys.argv[1]).read()); print(\"\\n---\\n\".join(d for d in docs if d.strip() and not re.search(r\"(?m)^kind:\\s*CustomResourceDefinition\\b\", d)))' $remote_yaml" \
          | ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${var.ssh_user}@${var.vm_ip} "$KUBECTL apply $extra_flags -f -"
      }

      if [ "${var.enable_istio}" = "true" ]; then
        apply_split_manifest /srv/airgap/manifests/istio-install.yaml "--server-side --force-conflicts"
        if ! ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${var.ssh_user}@${var.vm_ip} bash -s <<WAITISTIO
set -euo pipefail
$KUBECTL -n istio-system wait --for=condition=Available deployment/istiod --timeout=4m
timeout 60 bash -c '
  exec 3< <(exec $KUBECTL get mutatingwebhookconfiguration istio-sidecar-injector --watch --no-headers -o custom-columns=CA:.webhooks[0].clientConfig.caBundle)
  pid=\$!
  trap "exec 3<&-; kill \$pid 2>/dev/null || true" EXIT
  grep -q -m 1 "^[A-Za-z0-9]" <&3
'
WAITISTIO
        then
          ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${var.ssh_user}@${var.vm_ip} \
            "$KUBECTL -n kube-system get pods -o wide; $KUBECTL -n istio-system get pods -o wide; $KUBECTL -n istio-system describe pods; $KUBECTL -n istio-system logs deploy/istiod --tail=50 || true" >&2 || true
          exit 1
        fi
      fi

      apply_split_manifest /srv/airgap/manifests/flux-install.yaml ""
      if ! ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${var.ssh_user}@${var.vm_ip} \
        "$KUBECTL -n flux-system wait --for=condition=Available deployment/source-controller deployment/kustomize-controller --timeout=4m"; then
        ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${var.ssh_user}@${var.vm_ip} \
          "$KUBECTL -n flux-system get pods -o wide; $KUBECTL -n flux-system describe pods || true" >&2 || true
        exit 1
      fi
    EOT
  }
}
