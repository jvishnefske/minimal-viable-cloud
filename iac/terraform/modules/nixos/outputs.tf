output "vm_id" { value = proxmox_virtual_environment_vm.node.vm_id }
output "vm_ip" { value = var.vm_ip }
output "ssh_user" { value = local.ssh_user }
output "kubectl_cmd" { value = "sudo k3s kubectl" }
output "kubeconfig_cmd" { value = "sudo cat /etc/rancher/k3s/k3s.yaml" }
output "k8s_api_port" { value = 6443 }
output "config_sha256" { value = local.config_sha256 }
output "k8s_ready_id" { value = null_resource.k3s_bootstrap.id }
