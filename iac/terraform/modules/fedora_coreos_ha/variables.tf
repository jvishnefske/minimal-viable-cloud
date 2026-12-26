variable "proxmox_node" { type = string }
variable "proxmox_ssh_host" { type = string }
variable "proxmox_ssh_port" { type = number }
variable "ceph_storage_id" { type = string }
variable "template_vm_id" { type = number }
variable "ha_nodes" {
  type = list(object({
    vm_id = number
    name  = string
    ip    = string
    mac   = string
  }))
}
variable "cluster_token" {
  type      = string
  sensitive = true
}
variable "vm_memory_mb" { type = number }
variable "vm_cpus" { type = number }
variable "ssh_private_key_path" { type = string }
variable "ssh_public_key" { type = string }
variable "airgap_http_base" { type = string }
variable "airgap_ca_pem" { type = string }
variable "enable_istio" { type = bool }
variable "oci_images" { type = list(string) }
