locals {
  ssh_user = "core"
  butane_yaml = templatefile("${path.module}/../../../butane/fedora-coreos.bu.tftpl", {
    ssh_user         = local.ssh_user
    ssh_public_key   = var.ssh_public_key
    hostname         = var.vm_name
    enable_istio     = tostring(var.enable_istio)
    airgap_http_base = var.airgap_http_base
    airgap_ca_pem    = var.airgap_ca_pem
  })
  ignition_file_name = "fcos-${var.vm_id}.ign"
}

# Stage 1 & 2: Butane (YAML) -> Ignition (JSON)
data "external" "ignition" {
  program = ["python3", "${path.module}/../../../butane/butane_compile.py"]
  query = {
    butane_yaml = local.butane_yaml
  }
}

# Immutable replacement trigger: any Butane/Ignition change forces VM replacement
resource "terraform_data" "ignition_config_hash" {
  input = data.external.ignition.result.ignition_sha256
}

# Upload compiled Ignition JSON to Proxmox snippets datastore
resource "proxmox_virtual_environment_file" "ignition_snippet" {
  content_type = "snippets"
  datastore_id = "local"
  node_name    = var.proxmox_node
  overwrite    = true

  source_raw {
    data      = data.external.ignition.result.ignition_json
    file_name = local.ignition_file_name
  }
}

# Stage 3: Terraform Provisioning & Replacement on Proxmox Ceph RBD
resource "proxmox_virtual_environment_vm" "node" {
  node_name       = var.proxmox_node
  vm_id           = var.vm_id
  name            = var.vm_name
  started         = true
  stop_on_destroy = true
  scsi_hardware   = "virtio-scsi-pci"
  boot_order      = ["scsi0"]
  kvm_arguments   = "-fw_cfg name=opt/com.coreos/config,file=/var/lib/vz/snippets/${local.ignition_file_name}"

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
    size         = 24
    file_format  = "raw"
  }

  network_device {
    bridge      = "vmbr0"
    model       = "virtio"
    mac_address = var.vm_mac
  }

  serial_device {}

  vga {
    type = "serial0"
  }

  depends_on = [proxmox_virtual_environment_file.ignition_snippet]

  lifecycle {
    replace_triggered_by = [
      terraform_data.ignition_config_hash
    ]
  }
}

# Airgapped k3s + OCI image preload onto the provisioned Fedora CoreOS node
resource "null_resource" "k3s_bootstrap" {
  triggers = {
    vm_id          = proxmox_virtual_environment_vm.node.id
    ignition_hash  = data.external.ignition.result.ignition_sha256
    oci_images_sha = sha256(join(",", var.oci_images))
  }

  provisioner "local-exec" {
    interpreter = ["bash", "-euo", "pipefail", "-c"]
    command     = <<-EOT
      SSH_OPTS="-F /dev/null -i ${var.ssh_private_key_path} -o IdentitiesOnly=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10 -o BatchMode=yes -o LogLevel=ERROR"
      PROXY="ssh $SSH_OPTS -p ${var.proxmox_ssh_port} -W %h:%p root@${var.proxmox_ssh_host}"

      echo "Waiting for SSH ${local.ssh_user}@${var.vm_ip} ..."
      python3 "${path.module}/../../scripts/wait_guest_ssh.py" \
        --pve-host "${var.proxmox_ssh_host}" \
        --pve-port "${var.proxmox_ssh_port}" \
        --ssh-key "${var.ssh_private_key_path}" \
        --vm-id "${var.vm_id}" \
        --vm-ip "${var.vm_ip}" \
        --user "${local.ssh_user}" \
        --timeout 360

      ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${local.ssh_user}@${var.vm_ip} bash -s <<'REMOTE'
        set -euxo pipefail
        grep -q "CoreOS" /etc/os-release
        test -s /etc/mvc/airgap-ca.pem
        sudo setenforce 0 || true
        sudo mkdir -p /usr/local/bin /var/lib/rancher/k3s/agent/images
        sudo curl --cacert /etc/mvc/airgap-ca.pem -fsSL "${var.airgap_http_base}/k3s/k3s" -o /usr/local/bin/k3s
        sudo chmod +x /usr/local/bin/k3s
        sudo curl --cacert /etc/mvc/airgap-ca.pem -fsSL "${var.airgap_http_base}/k3s/k3s-airgap-images-amd64.tar.zst" \
          -o /var/lib/rancher/k3s/agent/images/k3s-airgap-images-amd64.tar.zst
        curl --cacert /etc/mvc/airgap-ca.pem -fsSL "${var.airgap_http_base}/k3s/k3s-install.sh" -o /tmp/k3s-install.sh
        chmod +x /tmp/k3s-install.sh

        sudo env \
          INSTALL_K3S_SKIP_DOWNLOAD=true \
          INSTALL_K3S_SKIP_SELINUX_RPM=true \
          INSTALL_K3S_EXEC="server --write-kubeconfig-mode=644 --disable=traefik --disable=servicelb --tls-san=127.0.0.1 --tls-san=${var.vm_ip}" \
          sh /tmp/k3s-install.sh

        timeout 180 bash -c '
          exec 3< <(exec sudo /usr/local/bin/k3s kubectl get nodes --watch --no-headers)
          pid=$!
          trap "exec 3<&-; kill $pid 2>/dev/null || true" EXIT
          grep -q -m 1 " Ready " <&3
        '
        sudo /usr/local/bin/k3s kubectl get nodes

        for img in ${join(" ", var.oci_images)}; do
          curl --cacert /etc/mvc/airgap-ca.pem -fsSL "${var.airgap_http_base}/oci-images/$img" | sudo /usr/local/bin/k3s ctr images import -
        done
      REMOTE
    EOT
  }
}
