output "vm_id" { value = local.survivor.vm_id }
output "vm_ip" { value = local.survivor.ip }
output "ssh_user" { value = local.ssh_user }
output "kubectl_cmd" { value = "sudo /usr/local/bin/k3s kubectl" }
output "kubeconfig_cmd" { value = "sudo cat /etc/rancher/k3s/k3s.yaml" }
output "k8s_api_port" { value = 6443 }
output "config_sha256" {
  value = sha256(join(",", [for n in var.ha_nodes : data.external.ignition[n.name].result.ignition_sha256]))
}
output "k8s_ready_id" { value = null_resource.k3s_ha_join.id }
output "ha_nodes" {
  value = [
    for n in var.ha_nodes : {
      vm_id = proxmox_virtual_environment_vm.node[n.name].vm_id
      name  = n.name
      ip    = n.ip
    }
  ]
}
