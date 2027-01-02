# Fedora CoreOS k3s servers: one node, or three embedded-etcd servers (HA) when
# var.nodes has three entries. Node 0 bootstraps (--cluster-init when HA); the
# others join it one at a time.
locals {
  ssh_user   = "core"
  node_count = length(var.nodes)
  ha         = local.node_count > 1
  primary    = var.nodes[0]
  # The last node is the API endpoint callers use (it survives the rolling power-off test).
  survivor = var.nodes[local.node_count - 1]
  # --disable=gateway-api-crd: k3s >= 1.37 bundles Gateway API CRDs (and a VAP rejecting
  # older ones); Flux installs the version Istio is tested against (mvc-istio-crds).
  k3s_args = join(" ", concat(
    ["--write-kubeconfig-mode=644", "--disable=traefik", "--disable=servicelb", "--disable=gateway-api-crd", "--tls-san=127.0.0.1"],
    [for n in var.nodes : "--tls-san=${n.ip}"],
  ))
  # "vm_id ip k3s-exec-args" per node, consumed in order by the bootstrap loop below.
  node_specs = [
    for i, n in var.nodes : "${n.vm_id} ${n.ip} ${i == 0 ? (local.ha ? "--cluster-init " : "") : "--server https://${local.primary.ip}:6443 "}${local.k3s_args}"
  ]
}

# Stage 1 & 2: Butane (YAML) -> Ignition (JSON), per node
data "external" "ignition" {
  count   = local.node_count
  program = ["python3", "${path.module}/../../../butane/butane_compile.py"]
  query = {
    butane_yaml = templatefile("${path.module}/../../../butane/fedora-coreos.bu.tftpl", {
      ssh_user         = local.ssh_user
      ssh_public_key   = var.ssh_public_key
      hostname         = var.nodes[count.index].name
      airgap_http_base = var.airgap_http_base
      airgap_ca_pem    = var.airgap_ca_pem
    })
  }
}

# Immutable replacement trigger: any Butane/Ignition change forces VM replacement
resource "terraform_data" "ignition_config_hash" {
  count = local.node_count
  input = data.external.ignition[count.index].result.ignition_sha256
}

# Upload compiled Ignition JSON to Proxmox snippets datastore
resource "proxmox_virtual_environment_file" "ignition_snippet" {
  count        = local.node_count
  content_type = "snippets"
  datastore_id = "local"
  node_name    = var.proxmox_node
  overwrite    = true

  source_raw {
    data      = data.external.ignition[count.index].result.ignition_json
    file_name = "fcos-${var.nodes[count.index].vm_id}.ign"
  }
}

# Stage 3: Terraform Provisioning & Replacement on Proxmox Ceph RBD
resource "proxmox_virtual_environment_vm" "node" {
  count           = local.node_count
  node_name       = var.proxmox_node
  vm_id           = var.nodes[count.index].vm_id
  name            = var.nodes[count.index].name
  started         = true
  stop_on_destroy = true
  scsi_hardware   = "virtio-scsi-pci"
  boot_order      = ["scsi0"]
  kvm_arguments   = "-fw_cfg name=opt/com.coreos/config,file=/var/lib/vz/snippets/fcos-${var.nodes[count.index].vm_id}.ign"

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
    mac_address = var.nodes[count.index].mac
  }

  serial_device {}

  vga {
    type = "serial0"
  }

  depends_on = [proxmox_virtual_environment_file.ignition_snippet]

  lifecycle {
    replace_triggered_by = [
      terraform_data.ignition_config_hash[count.index]
    ]
  }
}

# Airgapped k3s + OCI image preload, node by node; node i waits until i+1 nodes are Ready.
resource "null_resource" "k3s_bootstrap" {
  triggers = merge(
    {
      vm_id          = proxmox_virtual_environment_vm.node[0].id
      ignition_hash  = data.external.ignition[0].result.ignition_sha256
      oci_images_sha = sha256(join(",", var.oci_images))
    },
    local.ha ? {
      vm_ids = join(",", proxmox_virtual_environment_vm.node[*].id)
    } : {},
  )

  provisioner "local-exec" {
    interpreter = ["bash", "-euo", "pipefail", "-c"]
    environment = {
      GUEST_SCRIPT = templatefile("${path.module}/k3s-server.sh.tftpl", {
        airgap_http_base = var.airgap_http_base
        oci_images       = var.oci_images
        # A conditional would mark "" sensitive too and hide single-node provisioner logs;
        # the empty for-expression never touches the token.
        k3s_token = join("", [for ha in(local.ha ? [true] : []) : var.cluster_token])
      })
    }
    command = <<-EOT
      SSH_OPTS="-F /dev/null -i ${var.ssh_private_key_path} -o IdentitiesOnly=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10 -o BatchMode=yes -o LogLevel=ERROR"
      PROXY="ssh $SSH_OPTS -p ${var.proxmox_ssh_port} -W %h:%p root@${var.proxmox_ssh_host}"
      ready=0
      while read -r vmid ip k3s_exec; do
        ready=$((ready + 1))
        echo "Waiting for SSH ${local.ssh_user}@$ip (k3s server $ready/${local.node_count}) ..."
        python3 "${path.module}/../../scripts/wait_guest_ssh.py" \
          --pve-host "${var.proxmox_ssh_host}" \
          --pve-port "${var.proxmox_ssh_port}" \
          --ssh-key "${var.ssh_private_key_path}" \
          --vm-id "$vmid" \
          --vm-ip "$ip" \
          --user "${local.ssh_user}" \
          --timeout 360 </dev/null
        printf '%s\n' "$GUEST_SCRIPT" | ssh $SSH_OPTS -o "ProxyCommand=$PROXY" "${local.ssh_user}@$ip" \
          "NODE_IP=$ip READY_NODES=$ready K3S_EXEC='$k3s_exec' bash -s"
      done <<'NODES'
      ${join("\n", local.node_specs)}
      NODES
    EOT
  }
}
