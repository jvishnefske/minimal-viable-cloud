variable "proxmox_ssh_host" { type = string }
variable "proxmox_ssh_port" { type = number }
variable "ssh_private_key_path" { type = string }
variable "vm_ip" { type = string }
variable "ssh_user" { type = string }
variable "kubectl_cmd" { type = string }
variable "airgap_http_base" { type = string }
variable "cluster_ready_id" { type = string }
