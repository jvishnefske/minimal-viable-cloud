locals {
  ssh_user = "ubuntu"
  user_data = templatefile("${path.module}/../../../cloud-init/ubuntu-core.yaml.tftpl", {
    ssh_user       = local.ssh_user
    ssh_public_key = var.ssh_public_key
    hostname       = var.vm_name
  })
  meta_data       = "instance-id: ucore-${var.vm_id}\nlocal-hostname: ${var.vm_name}\n"
  cloud_init_hash = sha256("${local.user_data}\n---\n${local.meta_data}")
  iso_local_path  = "${var.work_dir}/ucore-${var.vm_id}-cidata.iso"
}

resource "terraform_data" "cloud_init_hash" {
  input = local.cloud_init_hash
}

resource "local_file" "user_data" {
  filename = "${var.work_dir}/ucore-${var.vm_id}/user-data"
  content  = local.user_data
}

resource "local_file" "meta_data" {
  filename = "${var.work_dir}/ucore-${var.vm_id}/meta-data"
  content  = local.meta_data
}

resource "null_resource" "build_cidata_iso" {
  triggers = {
    cloud_init_hash = local.cloud_init_hash
  }

  provisioner "local-exec" {
    command = <<-EOT
      xorriso -as genisoimage \
        -output "${local.iso_local_path}" \
        -volid cidata -joliet -rock \
        "${local_file.user_data.filename}" \
        "${local_file.meta_data.filename}"
    EOT
  }

  depends_on = [local_file.user_data, local_file.meta_data]
}

resource "proxmox_virtual_environment_file" "cidata_iso" {
  content_type = "iso"
  datastore_id = "local"
  node_name    = var.proxmox_node
  overwrite    = true

  source_file {
    path      = local.iso_local_path
    file_name = "ucore-${var.vm_id}-cidata.iso"
  }

  depends_on = [null_resource.build_cidata_iso]
}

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

  cdrom {
    file_id   = proxmox_virtual_environment_file.cidata_iso.id
    interface = "ide2"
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

  lifecycle {
    replace_triggered_by = [
      terraform_data.cloud_init_hash
    ]
  }
}

resource "null_resource" "microk8s_bootstrap" {
  triggers = {
    vm_id           = proxmox_virtual_environment_vm.node.id
    cloud_init_hash = local.cloud_init_hash
    oci_images_sha  = sha256(join(",", var.oci_images))
  }

  provisioner "local-exec" {
    interpreter = ["bash", "-euo", "pipefail", "-c"]
    command     = <<-EOT
      SSH_OPTS="-F /dev/null -i ${var.ssh_private_key_path} -o IdentitiesOnly=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10 -o BatchMode=yes -o LogLevel=ERROR"
      PROXY="ssh $SSH_OPTS -p ${var.proxmox_ssh_port} -W %h:%p root@${var.proxmox_ssh_host}"

      echo "Waiting for SSH ${local.ssh_user}@${var.vm_ip} (Ubuntu Core install + first boot)..."
      python3 "${path.module}/../../scripts/wait_guest_ssh.py" \
        --pve-host "${var.proxmox_ssh_host}" \
        --pve-port "${var.proxmox_ssh_port}" \
        --ssh-key "${var.ssh_private_key_path}" \
        --vm-id "${var.vm_id}" \
        --vm-ip "${var.vm_ip}" \
        --user "${local.ssh_user}" \
        --timeout 480

      ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${local.ssh_user}@${var.vm_ip} \
        "grep -q 'Ubuntu Core' /etc/os-release && sudo snap wait system seed.loaded"

      # Stream snaps + signed assertions over SSH from Proxmox (Ubuntu Core ships no curl)
      for snap_name in ${join(" ", var.snap_install_order)}; do
        echo "Installing airgapped snap $snap_name on Ubuntu Core..."
        ssh $SSH_OPTS -p ${var.proxmox_ssh_port} root@${var.proxmox_ssh_host} "cat /srv/airgap/snaps/$snap_name.assert" \
          | ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${local.ssh_user}@${var.vm_ip} "cat > /home/${local.ssh_user}/$snap_name.assert"
        ssh $SSH_OPTS -p ${var.proxmox_ssh_port} root@${var.proxmox_ssh_host} "cat /srv/airgap/snaps/$snap_name.snap" \
          | ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${local.ssh_user}@${var.vm_ip} "cat > /home/${local.ssh_user}/$snap_name.snap"
        ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${local.ssh_user}@${var.vm_ip} \
          "sudo snap ack /home/${local.ssh_user}/$snap_name.assert && sudo snap install /home/${local.ssh_user}/$snap_name.snap && rm -f /home/${local.ssh_user}/$snap_name.snap /home/${local.ssh_user}/$snap_name.assert"
      done

      ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${local.ssh_user}@${var.vm_ip} bash -s <<'WAITCTR'
        set -euo pipefail
        sudo systemctl start snap.microk8s.daemon-containerd.service
        if ! sudo microk8s ctr version >/dev/null 2>&1; then
          timeout 180 bash -c '
            exec 3< <(exec journalctl -u snap.microk8s.daemon-containerd.service -f -n 20 --no-pager)
            pid=$!
            trap "exec 3<&-; kill $pid 2>/dev/null || true" EXIT
            while read -r _line <&3; do
              sudo microk8s ctr version >/dev/null 2>&1 && exit 0
            done
            exit 1
          '
        fi
        sudo microk8s ctr version >/dev/null
      WAITCTR

      for img in ${join(" ", var.oci_images)}; do
        echo "Importing airgapped OCI image $img into MicroK8s..."
        ssh $SSH_OPTS -p ${var.proxmox_ssh_port} root@${var.proxmox_ssh_host} "cat /srv/airgap/oci-images/$img" \
          | ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${local.ssh_user}@${var.vm_ip} "sudo microk8s ctr image import -"
      done

      ssh $SSH_OPTS -o "ProxyCommand=$PROXY" ${local.ssh_user}@${var.vm_ip} bash -s <<'REMOTE'
        set -euxo pipefail
        sudo microk8s status --wait-ready --timeout 240
        sudo microk8s enable dns:${var.dns_server}

        timeout 300 bash -c '
          exec 3< <(exec sudo microk8s kubectl get nodes --watch --no-headers)
          pid=$!
          trap "exec 3<&-; kill $pid 2>/dev/null || true" EXIT
          grep -q -m 1 " Ready " <&3
        '
        timeout 300 bash -c '
          exec 3< <(exec sudo microk8s kubectl -n kube-system get pods -l k8s-app=kube-dns --watch --no-headers)
          pid=$!
          trap "exec 3<&-; kill $pid 2>/dev/null || true" EXIT
          grep -q -m 1 "Running" <&3
        '
        sudo microk8s kubectl get nodes
      REMOTE
    EOT
  }
}
