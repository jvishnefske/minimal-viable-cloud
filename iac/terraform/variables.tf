variable "os_variant" {
  type        = string
  description = "Immutable OS implementation to provision: 'fedora-coreos', 'ubuntu-core', or 'nixos'."
  validation {
    condition     = contains(["fedora-coreos", "ubuntu-core", "nixos"], var.os_variant)
    error_message = "os_variant must be one of: fedora-coreos, ubuntu-core, nixos."
  }
}

variable "node_count" {
  type        = number
  default     = 1
  description = "k3s servers: 1 (vm_* variables), or 3 embedded-etcd HA servers from ha_nodes (fedora-coreos only)."
  validation {
    condition     = contains([1, 3], var.node_count)
    error_message = "node_count must be 1 or 3 (2 servers have no etcd quorum)."
  }
  validation {
    condition     = var.node_count == 1 || (var.os_variant == "fedora-coreos" && length(var.ha_nodes) == var.node_count)
    error_message = "node_count = 3 needs os_variant = \"fedora-coreos\" and exactly 3 ha_nodes entries."
  }
}

variable "enable_istio" {
  type        = bool
  default     = true
  description = "Install the Istio service mesh control plane (istiod) with OTel tracing and mTLS support."
}

variable "proxmox_endpoint" {
  type        = string
  description = "Proxmox VE API endpoint URL (e.g. https://127.0.0.1:8006/api2/json)."
}

variable "proxmox_username" {
  type        = string
  default     = "root@pam"
  description = "Proxmox VE API username."
}

variable "proxmox_password_file" {
  type        = string
  description = "Path to file containing the Proxmox VE password."
}

variable "proxmox_node" {
  type        = string
  default     = "pve-node"
  description = "Target Proxmox VE node name."
}

variable "proxmox_ssh_host" {
  type        = string
  default     = "127.0.0.1"
  description = "SSH host for reaching the Proxmox VE node."
}

variable "proxmox_ssh_port" {
  type        = number
  default     = 22
  description = "SSH port for reaching the Proxmox VE node."
}

variable "ceph_storage_id" {
  type        = string
  default     = "vm-pool"
  description = "Proxmox Ceph RBD storage pool ID for VM disks."
}

variable "template_vm_id" {
  type        = number
  default     = 901
  description = "Proxmox Ceph RBD template VM ID cloned via Copy-on-Write (`clone { full = false }`)."
}

variable "vm_id" {
  type        = number
  description = "Proxmox VM ID."
}

variable "vm_name" {
  type        = string
  description = "VM name and guest hostname."
}

variable "vm_ip" {
  type        = string
  description = "Static/reserved IP address assigned to the guest VM on vmbr0."
}

variable "vm_mac" {
  type        = string
  description = "MAC address for deterministic DHCP assignment on vmbr0."
}

variable "vm_memory_mb" {
  type        = number
  default     = 4608
  description = "VM RAM in MiB."
}

variable "vm_cpus" {
  type        = number
  default     = 4
  description = "VM vCPU count."
}

variable "ssh_private_key_path" {
  type        = string
  description = "Path to SSH private key used for provisioning."
}

variable "ssh_public_key_path" {
  type        = string
  description = "Path to SSH public key injected into guest OS."
}

variable "airgap_http_base" {
  type        = string
  description = "Internal airgap HTTPS artifact server base URL reachable from guest VMs."

  validation {
    condition     = startswith(var.airgap_http_base, "https://")
    error_message = "airgap_http_base must be an https:// URL; guests verify it against airgap_ca_pem."
  }
}

variable "airgap_ca_pem" {
  type        = string
  description = "PEM certificate of the session CA that signed the airgap artifact server certificate."

  validation {
    condition     = can(regex("-----BEGIN CERTIFICATE-----", var.airgap_ca_pem))
    error_message = "airgap_ca_pem must contain a PEM certificate."
  }
}

variable "airgap_dns_server" {
  type        = string
  description = "Upstream DNS server on the Proxmox bridge that in-cluster DNS forwards to."

  validation {
    condition     = can(cidrhost("${var.airgap_dns_server}/32", 0))
    error_message = "airgap_dns_server must be an IPv4 address."
  }
}

variable "oci_images" {
  type        = list(string)
  description = "List of OCI image tarball filenames staged under airgap_http_base/oci-images/."
}

variable "snap_install_order" {
  type        = list(string)
  default     = ["core22", "microk8s"]
  description = "Ordered list of snaps to ack & install offline on Ubuntu Core."
}

variable "work_dir" {
  type        = string
  description = "Per-run writable scratch directory outside the source tree for generated artifacts (e.g. cidata ISO)."
}

variable "ha_nodes" {
  type = list(object({
    vm_id = number
    name  = string
    ip    = string
    mac   = string
  }))
  default     = []
  description = "3-node HA node specifications used when node_count = 3."
}

variable "cluster_token" {
  type        = string
  default     = "mvc-ha-airgap-cluster-token"
  sensitive   = true
  description = "Shared k3s embedded-etcd HA join token."
}
