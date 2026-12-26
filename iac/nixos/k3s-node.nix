# Shared k3s node configuration (modeled on jvishnefske/nixos-x86-squashfs/modules/k3s/node.nix).
# State lives on /persist so tmpfs / stays clean across reboots while preloaded
# airgap images are linked from the read-only SquashFS /nix/store.
{ config, lib, pkgs, ... }:
{
  options.mvc.lanIP = lib.mkOption {
    type = lib.types.str;
    description = "Static/reserved IPv4 address of this k3s node on vmbr0.";
  };

  config = {
    services.k3s = {
      enable = true;
      tokenFile = "/persist/secrets/k3s-token";
      images = [ config.services.k3s.package.airgap-images ];
      extraFlags = [ "--node-ip=${config.mvc.lanIP}" ];
    };

    fileSystems."/var/lib/rancher" = {
      device = "/persist/rancher";
      fsType = "none";
      options = [ "bind" "nofail" "x-systemd.requires-mounts-for=/persist" ];
    };
    fileSystems."/etc/rancher" = {
      device = "/persist/etc-rancher";
      fsType = "none";
      options = [ "bind" "nofail" "x-systemd.requires-mounts-for=/persist" ];
    };
    fileSystems."/var/lib/kubelet" = {
      device = "/persist/kubelet";
      fsType = "none";
      options = [ "bind" "nofail" "x-systemd.requires-mounts-for=/persist" ];
    };

    systemd.services.k3s.unitConfig.RequiresMountsFor = [
      "/persist"
      "/etc/rancher"
      "/var/lib/rancher"
      "/var/lib/kubelet"
    ];

    networking.firewall = {
      checkReversePath = "loose";
      allowedTCPPorts = [ 80 443 10250 ];
      allowedTCPPortRanges = [ { from = 30000; to = 32767; } ];
      allowedUDPPorts = [ 8472 ]; # flannel VXLAN
      trustedInterfaces = [ "cni0" "flannel.1" ];
    };

    systemd.targets.sleep.enable = false;
    systemd.targets.suspend.enable = false;
    systemd.targets.hibernate.enable = false;
    systemd.targets.hybrid-sleep.enable = false;

    environment.systemPackages = [ pkgs.kubectl ];

    systemd.tmpfiles.rules = [
      "d /persist/rancher 0755 root root -"
      "d /persist/etc-rancher 0755 root root -"
      "d /persist/kubelet 0700 root root -"
      "d /persist/secrets 0711 root root -"
    ];
  };
}
