output "vm_id" { value = proxmox_virtual_environment_vm.node.vm_id }
output "vm_ip" { value = var.vm_ip }
output "ssh_user" { value = local.ssh_user }
output "kubectl_cmd" { value = "sudo microk8s kubectl" }
output "kubeconfig_cmd" { value = "sudo microk8s config" }
output "k8s_api_port" { value = 16443 }
output "cloud_init_sha256" { value = local.cloud_init_hash }
output "k8s_ready_id" { value = null_resource.microk8s_bootstrap.id }
