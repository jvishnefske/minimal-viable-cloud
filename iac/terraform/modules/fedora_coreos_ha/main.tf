locals {
  ssh_user  = "core"
  nodes_map = { for idx, n in var.ha_nodes : n.name => merge(n, { index = idx }) }
  primary   = var.ha_nodes[0]
  survivor  = var.ha_nodes[length(var.ha_nodes) - 1]
  tls_sans  = join(" ", concat(["--tls-san=127.0.0.1"], [for n in var.ha_nodes : "--tls-san=${n.ip}"]))
}

# Stage 1 & 2: Butane (YAML) -> Ignition (JSON) per HA node
data "external" "ignition" {
  for_each = local.nodes_map
  program  = ["python3", "${path.module}/../../../butane/butane_compile.py"]
  query = {
    butane_yaml = templatefile("${path.module}/../../../butane/fedora-coreos.bu.tftpl", {
      ssh_user         = local.ssh_user
      ssh_public_key   = var.ssh_public_key
      hostname         = each.value.name
      enable_istio     = tostring(var.enable_istio)
      airgap_http_base = var.airgap_http_base
      airgap_ca_pem    = var.airgap_ca_pem
    })
  }
}

resource "terraform_data" "ignition_config_hash" {
  for_each = local.nodes_map
  input    = data.external.ignition[each.key].result.ignition_sha256
}

resource "proxmox_virtual_environment_file" "ignition_snippet" {
  for_each     = local.nodes_map
  content_type = "snippets"
  datastore_id = "local"
  node_name    = var.proxmox_node
  overwrite    = true

  source_raw {
    data      = data.external.ignition[each.key].result.ignition_json
    file_name = "fcos-${each.value.vm_id}.ign"
  }
}

# Stage 3: Terraform Provisioning & Replacement of 3 HA nodes on Proxmox Ceph RBD
resource "proxmox_virtual_environment_vm" "node" {
  for_each        = local.nodes_map
  node_name       = var.proxmox_node
  vm_id           = each.value.vm_id
  name            = each.value.name
  started         = true
  stop_on_destroy = true
  scsi_hardware   = "virtio-scsi-pci"
  boot_order      = ["scsi0"]
  kvm_arguments   = "-fw_cfg name=opt/com.coreos/config,file=/var/lib/vz/snippets/fcos-${each.value.vm_id}.ign"

  agent {
    enabled = false
  }

  cpu {
    cores = var.vm_cpus
    type  = "host"
  }

  memory {
    dedicated = var.vm_memory_mb
  }

  clone {
    vm_id = var.template_vm_id
    full  = false
  }

  disk {
    datastore_id = var.ceph_storage_id
    interface    = "scsi0"
    size         = 20
    file_format  = "raw"
  }

  network_device {
    bridge      = "vmbr0"
    model       = "virtio"
    mac_address = each.value.mac
  }

  serial_device {}

  vga {
    type = "serial0"
  }

  depends_on = [proxmox_virtual_environment_file.ignition_snippet]

  lifecycle {
    replace_triggered_by = [
      terraform_data.ignition_config_hash[each.key]
    ]
  }
}

# Bootstrap node 1 with k3s embedded-etcd (--cluster-init) and preload OCI images
resource "null_resource" "k3s_primary_init" {
  triggers = {
    vm_id          = proxmox_virtual_environment_vm.node[local.primary.name].id
    ignition_hash  = data.external.ignition[local.primary.name].result.ignition_sha256
    oci_images_sha = sha256(join(",", var.oci_images))
  }

  provisioner "local-exec" {
    interpreter = ["bash", "-euo", "pipefail", "-c"]
    command     = <<-EOT
      SSH_OPTS="-F /dev/null -i ${var.ssh_private_key_path} -o IdentitiesOnly=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10 -o BatchMode=yes -o LogLevel=ERROR"
      PROXY="ssh $SSH_OPTS -p ${var.proxmox_ssh_port} -W %h:%p root@${var.proxmox_ssh_host}"

      echo "Waiting for SSH ${local.ssh_user}@${local.primary.ip} (HA primary)..."
      for i in $(seq 1 90); do
        if ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${local.ssh_user}@${local.primary.ip} "echo ready" >/dev/null 2>&1; then
          break
        fi
        sleep 4
      done

      ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${local.ssh_user}@${local.primary.ip} bash -s <<'REMOTE'
        set -euxo pipefail
        grep -q "CoreOS" /etc/os-release
        sudo setenforce 0 || true
        sudo mkdir -p /usr/local/bin /var/lib/rancher/k3s/agent/images
        sudo curl -fsSL "${var.airgap_http_base}/k3s/k3s" -o /usr/local/bin/k3s
        sudo chmod +x /usr/local/bin/k3s
        sudo curl -fsSL "${var.airgap_http_base}/k3s/k3s-airgap-images-amd64.tar.zst" \
          -o /var/lib/rancher/k3s/agent/images/k3s-airgap-images-amd64.tar.zst
        curl -fsSL "${var.airgap_http_base}/k3s/k3s-install.sh" -o /tmp/k3s-install.sh
        chmod +x /tmp/k3s-install.sh

        sudo env \
          INSTALL_K3S_SKIP_DOWNLOAD=true \
          INSTALL_K3S_SKIP_SELINUX_RPM=true \
          K3S_TOKEN="${var.cluster_token}" \
          INSTALL_K3S_EXEC="server --cluster-init --write-kubeconfig-mode=644 --disable=traefik --disable=servicelb --node-ip=${local.primary.ip} ${local.tls_sans}" \
          sh /tmp/k3s-install.sh

        for i in $(seq 1 60); do
          if sudo /usr/local/bin/k3s kubectl get nodes --no-headers 2>/dev/null | grep -q ' Ready '; then
            break
          fi
          sleep 3
        done

        for img in ${join(" ", var.oci_images)}; do
          case "$img" in
            *calico*|*coredns*|*pause*) continue ;;
          esac
          for attempt in 1 2 3; do
            if curl -fsSL "${var.airgap_http_base}/oci-images/$img" | sudo /usr/local/bin/k3s ctr images import -; then
              break
            fi
            sleep 3
          done
        done
      REMOTE
    EOT
  }
}

# Join secondary HA control-plane + etcd nodes (nodes 2 & 3) and preload OCI images
resource "null_resource" "k3s_ha_join" {
  triggers = {
    primary_ready  = null_resource.k3s_primary_init.id
    vm_ids         = join(",", [for n in var.ha_nodes : proxmox_virtual_environment_vm.node[n.name].id])
    oci_images_sha = sha256(join(",", var.oci_images))
  }

  provisioner "local-exec" {
    interpreter = ["bash", "-euo", "pipefail", "-c"]
    command     = <<-EOT
      SSH_OPTS="-F /dev/null -i ${var.ssh_private_key_path} -o IdentitiesOnly=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10 -o BatchMode=yes -o LogLevel=ERROR"
      PROXY="ssh $SSH_OPTS -p ${var.proxmox_ssh_port} -W %h:%p root@${var.proxmox_ssh_host}"

      for NODE_IP in ${join(" ", [for n in slice(var.ha_nodes, 1, length(var.ha_nodes)) : n.ip])}; do
        echo "Waiting for SSH ${local.ssh_user}@$NODE_IP (HA join)..."
        for i in $(seq 1 90); do
          if ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${local.ssh_user}@$NODE_IP "echo ready" >/dev/null 2>&1; then
            break
          fi
          sleep 4
        done

        ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${local.ssh_user}@$NODE_IP "NODE_IP=$NODE_IP bash -s" <<'REMOTE'
set -euxo pipefail
grep -q "CoreOS" /etc/os-release
sudo setenforce 0 || true
sudo mkdir -p /usr/local/bin /var/lib/rancher/k3s/agent/images
sudo curl -fsSL "${var.airgap_http_base}/k3s/k3s" -o /usr/local/bin/k3s
sudo chmod +x /usr/local/bin/k3s
sudo curl -fsSL "${var.airgap_http_base}/k3s/k3s-airgap-images-amd64.tar.zst" \
  -o /var/lib/rancher/k3s/agent/images/k3s-airgap-images-amd64.tar.zst
curl -fsSL "${var.airgap_http_base}/k3s/k3s-install.sh" -o /tmp/k3s-install.sh
chmod +x /tmp/k3s-install.sh

sudo env \
  INSTALL_K3S_SKIP_DOWNLOAD=true \
  INSTALL_K3S_SKIP_SELINUX_RPM=true \
  K3S_TOKEN="${var.cluster_token}" \
  INSTALL_K3S_EXEC="server --server https://${local.primary.ip}:6443 --write-kubeconfig-mode=644 --disable=traefik --disable=servicelb --node-ip=$NODE_IP ${local.tls_sans}" \
  sh /tmp/k3s-install.sh

for img in ${join(" ", var.oci_images)}; do
  case "$img" in
    *calico*|*coredns*|*pause*) continue ;;
  esac
  for attempt in 1 2 3; do
    if curl -fsSL "${var.airgap_http_base}/oci-images/$img" | sudo /usr/local/bin/k3s ctr images import -; then
      break
    fi
    sleep 3
  done
done
REMOTE
      done

      # Wait until all 3 HA nodes report Ready
      ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${local.ssh_user}@${local.survivor.ip} bash -s <<'WAITALL'
set -euxo pipefail
for i in $(seq 1 90); do
  READY=$(sudo /usr/local/bin/k3s kubectl get nodes --no-headers 2>/dev/null | grep -c ' Ready ' || true)
  if [ "$READY" -ge ${length(var.ha_nodes)} ]; then
    break
  fi
  sleep 3
done
sudo /usr/local/bin/k3s kubectl get nodes -o wide
test "$(sudo /usr/local/bin/k3s kubectl get nodes --no-headers | grep -c ' Ready ')" -eq ${length(var.ha_nodes)}
WAITALL
    EOT
  }
}
