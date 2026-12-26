locals {
  ssh_user = "nixos"
  nixos_src_sha256 = sha256(join("\n", [
    for f in sort(fileset("${path.module}/../../../nixos", "*.nix")) :
    "${f}:${filesha256("${path.module}/../../../nixos/${f}")}"
  ]))
  fwcfg_json = jsonencode({
    hostname       = var.vm_name
    ip             = var.vm_ip
    ssh_public_key = var.ssh_public_key
    k3s_token      = var.cluster_token
  })
  config_sha256   = nonsensitive(sha256("${local.nixos_src_sha256}\n${local.fwcfg_json}"))
  fwcfg_file_name = "nixos-${var.vm_id}.json"
}

# Immutable replacement trigger: any NixOS module or fw_cfg change forces VM replacement
resource "terraform_data" "nixos_config_hash" {
  input = local.config_sha256
}

# Upload runtime fw_cfg JSON (SSH key + k3s token) to Proxmox snippets datastore
resource "proxmox_virtual_environment_file" "fwcfg_snippet" {
  content_type = "snippets"
  datastore_id = "local"
  node_name    = var.proxmox_node
  overwrite    = true

  source_raw {
    data      = local.fwcfg_json
    file_name = local.fwcfg_file_name
  }
}

# Provision immutable SquashFS NixOS VM (UEFI systemd-boot UKI) on Proxmox Ceph RBD
resource "proxmox_virtual_environment_vm" "node" {
  node_name       = var.proxmox_node
  vm_id           = var.vm_id
  name            = var.vm_name
  started         = true
  stop_on_destroy = true
  bios            = "ovmf"
  machine         = "q35"
  scsi_hardware   = "virtio-scsi-pci"
  boot_order      = ["scsi0"]
  kvm_arguments   = "-fw_cfg name=opt/mvc/config,file=/var/lib/vz/snippets/${local.fwcfg_file_name}"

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

  efi_disk {
    datastore_id      = var.ceph_storage_id
    file_format       = "raw"
    type              = "4m"
    pre_enrolled_keys = false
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

  depends_on = [proxmox_virtual_environment_file.fwcfg_snippet]

  lifecycle {
    replace_triggered_by = [
      terraform_data.nixos_config_hash
    ]
  }
}

# Wait for declarative NixOS k3s server (preloaded with SquashFS airgap images) and load app/mesh OCI images
resource "null_resource" "k3s_bootstrap" {
  triggers = {
    vm_id          = proxmox_virtual_environment_vm.node.id
    config_sha256  = local.config_sha256
    oci_images_sha = sha256(join(",", var.oci_images))
  }

  provisioner "local-exec" {
    interpreter = ["bash", "-euo", "pipefail", "-c"]
    command     = <<-EOT
      SSH_OPTS="-F /dev/null -i ${var.ssh_private_key_path} -o IdentitiesOnly=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10 -o BatchMode=yes -o LogLevel=ERROR"
      PROXY="ssh $SSH_OPTS -p ${var.proxmox_ssh_port} -W %h:%p root@${var.proxmox_ssh_host}"

      echo "Waiting for SSH ${local.ssh_user}@${var.vm_ip} ..."
      for i in $(seq 1 90); do
        if ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${local.ssh_user}@${var.vm_ip} "echo ready" >/dev/null 2>&1; then
          break
        fi
        sleep 4
      done

      ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${local.ssh_user}@${var.vm_ip} bash -s <<'REMOTE'
        set -euxo pipefail
        grep -q "NixOS" /etc/os-release
        findmnt -no FSTYPE / | grep -q "^tmpfs$"
        findmnt -no FSTYPE /nix/.ro-store | grep -q "^squashfs$"

        for i in $(seq 1 90); do
          if sudo k3s kubectl get nodes --no-headers 2>/dev/null | grep -q ' Ready '; then
            break
          fi
          sleep 3
        done
        sudo k3s kubectl get nodes

        printf '%s\n' '${trimspace(var.airgap_ca_pem)}' > /tmp/airgap-ca.pem

        for img in ${join(" ", var.oci_images)}; do
          case "$img" in
            *calico*|*coredns*|*pause*) continue ;;
          esac
          imported=0
          for attempt in 1 2 3; do
            if curl -fsSL --cacert /tmp/airgap-ca.pem "${var.airgap_http_base}/oci-images/$img" | sudo k3s ctr images import -; then
              imported=1
              break
            fi
            sleep 3
          done
          if [ "$imported" -ne 1 ]; then
            echo "Failed to import OCI image $img after 3 attempts" >&2
            exit 1
          fi
        done
REMOTE
    EOT
  }
}
