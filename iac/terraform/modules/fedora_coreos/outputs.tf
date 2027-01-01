output "vm_id" { value = proxmox_virtual_environment_vm.node[local.node_count - 1].vm_id }
output "vm_ip" { value = local.survivor.ip }
output "ssh_user" { value = local.ssh_user }
output "kubectl_cmd" { value = "sudo /usr/local/bin/k3s kubectl" }
output "kubeconfig_cmd" { value = "sudo cat /etc/rancher/k3s/k3s.yaml" }
output "k8s_api_port" { value = 6443 }
output "config_sha256" {
  value = local.ha ? sha256(join(",", data.external.ignition[*].result.ignition_sha256)) : data.external.ignition[0].result.ignition_sha256
}
output "k8s_ready_id" { value = null_resource.k3s_bootstrap.id }
output "nodes" {
  value = [
    for i, n in var.nodes : {
      vm_id = proxmox_virtual_environment_vm.node[i].vm_id
      name  = n.name
      ip    = n.ip
    }
  ]
}
