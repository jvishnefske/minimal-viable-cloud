# Offline plan tests (mocked providers) for the one fedora_coreos module at node_count 1 and 3.
# Run: tofu -chdir=iac/terraform test

mock_provider "proxmox" {}
mock_provider "null" {}
mock_provider "external" {
  mock_data "external" {
    defaults = {
      result = {
        ignition_json   = "{}"
        ignition_sha256 = "0000000000000000000000000000000000000000000000000000000000000000"
      }
    }
  }
}

variables {
  os_variant            = "fedora-coreos"
  proxmox_endpoint      = "https://127.0.0.1:8006/api2/json"
  proxmox_password_file = "/dev/null"
  vm_id                 = 201
  vm_name               = "fcos-1"
  vm_ip                 = "10.20.0.11"
  vm_mac                = "52:54:00:00:00:11"
  ssh_private_key_path  = "/dev/null"
  ssh_public_key_path   = "/dev/null"
  airgap_http_base      = "https://10.20.0.1:8090/airgap"
  airgap_ca_pem         = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
  airgap_dns_server     = "10.20.0.1"
  oci_images            = ["mvc-time-services.tar"]
  work_dir              = "/tmp"
  ha_nodes = [
    { vm_id = 211, name = "fcos-ha-1", ip = "10.20.0.21", mac = "52:54:00:00:00:21" },
    { vm_id = 212, name = "fcos-ha-2", ip = "10.20.0.22", mac = "52:54:00:00:00:22" },
    { vm_id = 213, name = "fcos-ha-3", ip = "10.20.0.23", mac = "52:54:00:00:00:23" },
  ]
}

run "single_node" {
  command = plan

  assert {
    condition     = output.vm_ip == "10.20.0.11" && output.vm_id == 201
    error_message = "node_count = 1 must report the vm_* node."
  }
  assert {
    condition     = length(output.ha_nodes) == 0
    error_message = "node_count = 1 must not report ha_nodes."
  }
}

run "three_node_ha" {
  command = plan

  variables {
    node_count = 3
  }

  assert {
    condition     = [for n in output.ha_nodes : n.name] == ["fcos-ha-1", "fcos-ha-2", "fcos-ha-3"]
    error_message = "node_count = 3 must create the three ha_nodes in order."
  }
  assert {
    condition     = output.vm_ip == "10.20.0.23" && output.vm_id == 213
    error_message = "HA must report the last (surviving) node as the API endpoint."
  }
}

run "two_nodes_rejected" {
  command = plan

  variables {
    node_count = 2
  }

  expect_failures = [var.node_count]
}

run "ha_needs_fedora_coreos" {
  command = plan

  variables {
    os_variant = "nixos"
    node_count = 3
  }

  expect_failures = [var.node_count]
}
