provider "proxmox" {
  endpoint = var.proxmox_endpoint
  username = var.proxmox_username
  password = trimspace(file(var.proxmox_password_file))
  insecure = true

  ssh {
    agent       = false
    username    = "root"
    private_key = file(var.ssh_private_key_path)

    node {
      name    = var.proxmox_node
      address = var.proxmox_ssh_host
      port    = var.proxmox_ssh_port
    }
  }
}
