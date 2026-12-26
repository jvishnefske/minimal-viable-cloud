output "os_variant" {
  value = var.os_variant
}

output "vm_id" {
  value = local.active_os.vm_id
}

output "vm_ip" {
  value = local.active_os.vm_ip
}

output "ssh_user" {
  value = local.active_os.ssh_user
}

output "k8s_api_port" {
  value = local.active_os.k8s_api_port
}

output "kubeconfig_cmd" {
  value = local.active_os.kubeconfig_cmd
}

output "config_sha256" {
  value = local.active_os.config_sha256
}

output "istio_enabled" {
  value = var.enable_istio
}

output "platform_ready_id" {
  value = module.k8s_platform.platform_ready_id
}

output "ha_nodes" {
  value = var.os_variant == "fedora-coreos-ha" ? module.fedora_coreos_ha[0].ha_nodes : []
}
