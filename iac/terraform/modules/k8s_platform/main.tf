# OS-agnostic Kubernetes platform module:
# Installs Istio (when enable_istio = true) and minimal Flux CD offline from the airgap mirror.

resource "null_resource" "istio_and_flux" {
  triggers = {
    cluster_ready_id = var.cluster_ready_id
    enable_istio     = tostring(var.enable_istio)
  }

  provisioner "local-exec" {
    interpreter = ["bash", "-euo", "pipefail", "-c"]
    command = <<-EOT
      SSH_OPTS="-i ${var.ssh_private_key_path} -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10 -o BatchMode=yes -o LogLevel=ERROR"
      PROXY="ssh $SSH_OPTS -p ${var.proxmox_ssh_port} -W %h:%p root@${var.proxmox_ssh_host}"

      ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${var.ssh_user}@${var.vm_ip} bash -s <<'REMOTE'
        set -euxo pipefail
        KUBECTL="${var.kubectl_cmd}"

        if [ "${var.enable_istio}" = "true" ]; then
          curl -fsSL "${var.airgap_http_base}/manifests/istio-install.yaml" -o "$HOME/istio-install.yaml"
          $KUBECTL apply --server-side --force-conflicts -f - < "$HOME/istio-install.yaml" || true
          sleep 3
          $KUBECTL apply --server-side --force-conflicts -f - < "$HOME/istio-install.yaml"
          $KUBECTL -n istio-system wait --for=condition=Available deployment/istiod --timeout=4m
          rm -f "$HOME/istio-install.yaml"
        fi

        curl -fsSL "${var.airgap_http_base}/manifests/flux-install.yaml" -o "$HOME/flux-install.yaml"
        $KUBECTL apply -f - < "$HOME/flux-install.yaml" || true
        sleep 3
        $KUBECTL apply -f - < "$HOME/flux-install.yaml"
        rm -f "$HOME/flux-install.yaml"
        $KUBECTL -n flux-system wait --for=condition=Available deployment/source-controller --timeout=4m
        $KUBECTL -n flux-system wait --for=condition=Available deployment/kustomize-controller --timeout=4m
      REMOTE
    EOT
  }
}
