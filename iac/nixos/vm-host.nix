# Proxmox VM host configuration combining SquashFS /nix/store + tmpfs / + k3s server.
# Runtime SSH authorized key and k3s join token are injected via QEMU fw_cfg
# (`-fw_cfg name=opt/mvc/config,file=...`) so no secrets enter the Nix store.
{ pkgs, ... }:
{
  imports = [
    ./squashfs-root.nix
    ./k3s-node.nix
    ./k3s-server.nix
  ];

  system.stateVersion = "26.05";
  networking.hostName = "nixos-node";
  mvc.lanIP = "10.20.0.30";

  # DHCP only on the VM's virtio NIC (never match pod veth/cni0 interfaces!)
  networking.useDHCP = false;
  systemd.network = {
    enable = true;
    wait-online.anyInterface = true;
    networks."10-lan" = {
      matchConfig.Name = "en* eth*";
      networkConfig.DHCP = "ipv4";
    };
  };

  boot.kernelParams = [ "console=tty0" "console=ttyS0,115200n8" ];
  boot.kernelModules = [
    "qemu_fw_cfg"
    "br_netfilter"
    "overlay"
    "ip_tables"
    "iptable_nat"
    "xt_TPROXY"
    "xt_REDIRECT"
  ];
  boot.kernel.sysctl = {
    "net.ipv4.ip_forward" = 1;
    "net.bridge.bridge-nf-call-iptables" = 1;
  };
  zramSwap = { enable = true; memoryPercent = 50; };
  documentation.enable = false;

  users.mutableUsers = false;
  # SSH authorized key is injected at boot via QEMU fw_cfg into /persist/ssh/authorized_keys
  users.allowNoPasswordLogin = true;
  users.users.nixos = {
    isNormalUser = true;
    extraGroups = [ "wheel" ];
  };
  security.sudo.wheelNeedsPassword = false;

  services.openssh = {
    enable = true;
    settings = {
      PasswordAuthentication = false;
      PermitRootLogin = "prohibit-password";
      AuthorizedKeysFile = "/persist/ssh/authorized_keys .ssh/authorized_keys";
    };
    hostKeys = [
      { type = "ed25519"; path = "/persist/ssh/ssh_host_ed25519_key"; }
    ];
  };

  # Read runtime SSH public key & k3s token from QEMU fw_cfg into /persist
  systemd.services.mvc-fwcfg-init = {
    description = "Apply QEMU fw_cfg SSH key and k3s token into /persist";
    wantedBy = [ "multi-user.target" ];
    before = [ "sshd.service" "k3s.service" ];
    unitConfig.RequiresMountsFor = [ "/persist" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    path = [ pkgs.jq pkgs.coreutils pkgs.kmod ];
    script = ''
      set -euo pipefail
      modprobe qemu_fw_cfg || true
      mkdir -p /persist/ssh /persist/secrets /persist/home/nixos
      chmod 755 /persist/ssh /persist/home
      chown nixos:users /persist/home/nixos
      chmod 700 /persist/home/nixos /persist/secrets

      cfg=/sys/firmware/qemu_fw_cfg/by_name/opt/mvc/config/raw
      if [ -r "$cfg" ]; then
        pubkey=$(jq -r '.ssh_public_key // empty' "$cfg")
        if [ -n "$pubkey" ]; then
          printf '%s\n' "$pubkey" > /persist/ssh/authorized_keys
          chmod 644 /persist/ssh/authorized_keys
        fi
        token=$(jq -r '.k3s_token // empty' "$cfg")
        if [ -n "$token" ]; then
          printf '%s\n' "$token" > /persist/secrets/k3s-token
          chmod 600 /persist/secrets/k3s-token
        fi
      fi

      if [ ! -s /persist/secrets/k3s-token ]; then
        head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > /persist/secrets/k3s-token
        chmod 600 /persist/secrets/k3s-token
      fi
    '';
  };

  systemd.services.k3s = {
    after = [ "network-online.target" "mvc-fwcfg-init.service" "grow-persist.service" ];
    wants = [ "network-online.target" "mvc-fwcfg-init.service" "grow-persist.service" ];
  };

  environment.systemPackages = with pkgs; [ curl jq ];
}
