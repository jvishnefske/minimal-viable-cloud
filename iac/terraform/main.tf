locals {
  ssh_public_key = trimspace(file(var.ssh_public_key_path))
}

# Pluggable OS provisioning modules.
# Every OS module implements the uniform output contract:
#   (vm_id, vm_ip, ssh_user, kubectl_cmd, kubeconfig_cmd, k8s_api_port, config_sha256, k8s_ready_id)
# Adding a future NixOS replacement (`modules/nixos`) requires only a new module block
# exposing those exact outputs.

module "fedora_coreos" {
  count  = var.os_variant == "fedora-coreos" ? 1 : 0
  source = "./modules/fedora_coreos"

  proxmox_node         = var.proxmox_node
  proxmox_ssh_host     = var.proxmox_ssh_host
  proxmox_ssh_port     = var.proxmox_ssh_port
  ceph_storage_id      = var.ceph_storage_id
  template_vm_id       = var.template_vm_id
  vm_id                = var.vm_id
  vm_name              = var.vm_name
  vm_ip                = var.vm_ip
  vm_mac               = var.vm_mac
  vm_memory_mb         = var.vm_memory_mb
  vm_cpus              = var.vm_cpus
  ssh_private_key_path = var.ssh_private_key_path
  ssh_public_key       = local.ssh_public_key
  airgap_http_base     = var.airgap_http_base
  airgap_ca_pem        = var.airgap_ca_pem
  enable_istio         = var.enable_istio
  oci_images           = var.oci_images
}

module "fedora_coreos_ha" {
  count  = var.os_variant == "fedora-coreos-ha" ? 1 : 0
  source = "./modules/fedora_coreos_ha"

  proxmox_node         = var.proxmox_node
  proxmox_ssh_host     = var.proxmox_ssh_host
  proxmox_ssh_port     = var.proxmox_ssh_port
  ceph_storage_id      = var.ceph_storage_id
  template_vm_id       = var.template_vm_id
  ha_nodes             = var.ha_nodes
  cluster_token        = var.cluster_token
  vm_memory_mb         = var.vm_memory_mb
  vm_cpus              = var.vm_cpus
  ssh_private_key_path = var.ssh_private_key_path
  ssh_public_key       = local.ssh_public_key
  airgap_http_base     = var.airgap_http_base
  airgap_ca_pem        = var.airgap_ca_pem
  enable_istio         = var.enable_istio
  oci_images           = var.oci_images
}

module "ubuntu_core" {
  count  = var.os_variant == "ubuntu-core" ? 1 : 0
  source = "./modules/ubuntu_core"

  proxmox_node         = var.proxmox_node
  proxmox_ssh_host     = var.proxmox_ssh_host
  proxmox_ssh_port     = var.proxmox_ssh_port
  ceph_storage_id      = var.ceph_storage_id
  template_vm_id       = var.template_vm_id
  vm_id                = var.vm_id
  vm_name              = var.vm_name
  vm_ip                = var.vm_ip
  vm_mac               = var.vm_mac
  vm_memory_mb         = var.vm_memory_mb
  vm_cpus              = var.vm_cpus
  ssh_private_key_path = var.ssh_private_key_path
  ssh_public_key       = local.ssh_public_key
  airgap_http_base     = var.airgap_http_base
  oci_images           = var.oci_images
  snap_install_order   = var.snap_install_order
  work_dir             = var.work_dir
  dns_server           = var.airgap_dns_server
}

module "nixos" {
  count  = var.os_variant == "nixos" ? 1 : 0
  source = "./modules/nixos"

  proxmox_node         = var.proxmox_node
  proxmox_ssh_host     = var.proxmox_ssh_host
  proxmox_ssh_port     = var.proxmox_ssh_port
  ceph_storage_id      = var.ceph_storage_id
  template_vm_id       = var.template_vm_id
  vm_id                = var.vm_id
  vm_name              = var.vm_name
  vm_ip                = var.vm_ip
  vm_mac               = var.vm_mac
  vm_memory_mb         = var.vm_memory_mb
  vm_cpus              = var.vm_cpus
  ssh_private_key_path = var.ssh_private_key_path
  ssh_public_key       = local.ssh_public_key
  airgap_http_base     = var.airgap_http_base
  airgap_ca_pem        = var.airgap_ca_pem
  enable_istio         = var.enable_istio
  oci_images           = var.oci_images
  cluster_token        = var.cluster_token
}

locals {
  active_os = var.os_variant == "fedora-coreos" ? {
    vm_id          = module.fedora_coreos[0].vm_id
    vm_ip          = module.fedora_coreos[0].vm_ip
    ssh_user       = module.fedora_coreos[0].ssh_user
    kubectl_cmd    = module.fedora_coreos[0].kubectl_cmd
    kubeconfig_cmd = module.fedora_coreos[0].kubeconfig_cmd
    k8s_api_port   = module.fedora_coreos[0].k8s_api_port
    config_sha256  = module.fedora_coreos[0].config_sha256
    k8s_ready_id   = module.fedora_coreos[0].k8s_ready_id
    } : var.os_variant == "fedora-coreos-ha" ? {
    vm_id          = module.fedora_coreos_ha[0].vm_id
    vm_ip          = module.fedora_coreos_ha[0].vm_ip
    ssh_user       = module.fedora_coreos_ha[0].ssh_user
    kubectl_cmd    = module.fedora_coreos_ha[0].kubectl_cmd
    kubeconfig_cmd = module.fedora_coreos_ha[0].kubeconfig_cmd
    k8s_api_port   = module.fedora_coreos_ha[0].k8s_api_port
    config_sha256  = module.fedora_coreos_ha[0].config_sha256
    k8s_ready_id   = module.fedora_coreos_ha[0].k8s_ready_id
    } : var.os_variant == "nixos" ? {
    vm_id          = module.nixos[0].vm_id
    vm_ip          = module.nixos[0].vm_ip
    ssh_user       = module.nixos[0].ssh_user
    kubectl_cmd    = module.nixos[0].kubectl_cmd
    kubeconfig_cmd = module.nixos[0].kubeconfig_cmd
    k8s_api_port   = module.nixos[0].k8s_api_port
    config_sha256  = module.nixos[0].config_sha256
    k8s_ready_id   = module.nixos[0].k8s_ready_id
    } : {
    vm_id          = module.ubuntu_core[0].vm_id
    vm_ip          = module.ubuntu_core[0].vm_ip
    ssh_user       = module.ubuntu_core[0].ssh_user
    kubectl_cmd    = module.ubuntu_core[0].kubectl_cmd
    kubeconfig_cmd = module.ubuntu_core[0].kubeconfig_cmd
    k8s_api_port   = module.ubuntu_core[0].k8s_api_port
    config_sha256  = module.ubuntu_core[0].config_sha256
    k8s_ready_id   = module.ubuntu_core[0].k8s_ready_id
  }
}

# OS-agnostic Kubernetes platform layer: installs Istio (optional) + minimal Flux CD offline.
module "k8s_platform" {
  source = "./modules/k8s_platform"

  proxmox_ssh_host     = var.proxmox_ssh_host
  proxmox_ssh_port     = var.proxmox_ssh_port
  ssh_private_key_path = var.ssh_private_key_path
  vm_ip                = local.active_os.vm_ip
  ssh_user             = local.active_os.ssh_user
  kubectl_cmd          = local.active_os.kubectl_cmd
  airgap_http_base     = var.airgap_http_base
  enable_istio         = var.enable_istio
  cluster_ready_id     = local.active_os.k8s_ready_id
}
