# Immutable NixOS x86_64 disk image with SquashFS /nix/store, tmpfs /, and
# writable /persist (modeled on jvishnefske/nixos-x86-squashfs):
#   1  ESP        vfat      systemd-boot + UKI + Nix DB registration
#   2  nix-store  squashfs  read-only lower layer of /nix/store
#   3  persist    ext4      writable: /nix upper layer, Nix DB, SSH, k3s, secrets
{ config, lib, pkgs, modulesPath, ... }:

let
  efiArch = pkgs.stdenv.hostPlatform.efiArch; # "x64"
  regInfo = pkgs.closureInfo { rootPaths = [ config.system.build.toplevel ]; };
  persistSkeleton = pkgs.runCommand "mvc-persist-skeleton" { } ''
    mkdir -p \
      $out/nix/rw-store/store \
      $out/nix/rw-store/work \
      $out/nix/var \
      $out/ssh \
      $out/secrets \
      $out/rancher \
      $out/etc-rancher \
      $out/kubelet \
      $out/home
    chmod 755 $out $out/nix $out/nix/rw-store $out/nix/rw-store/store \
      $out/nix/var $out/ssh $out/rancher $out/etc-rancher $out/home
    chmod 700 $out/kubelet $out/secrets
  '';
in
{
  imports = [
    "${modulesPath}/image/repart.nix"
  ];

  image.repart.enable = true;
  image.repart.name = lib.mkDefault "nixos-mvc";
  image.repart.compression = {
    enable = true;
    algorithm = "zstd";
  };

  boot.loader.grub.enable = false;
  boot.loader.systemd-boot.enable = true;
  boot.loader.systemd-boot.configurationLimit = 10;
  boot.loader.efi.canTouchEfiVariables = false;

  boot.initrd.availableKernelModules = [
    "squashfs"
    "overlay"
    "ext4"
    "vfat"
    "virtio_pci"
    "virtio_blk"
    "virtio_scsi"
    "virtio_net"
    "sd_mod"
  ];

  fileSystems."/" = {
    fsType = "tmpfs";
    options = [ "mode=0755" "size=50%" ];
  };
  fileSystems."/boot" = {
    device = "/dev/disk/by-partlabel/ESP";
    fsType = "vfat";
    options = [ "umask=0077" "nofail" ];
  };
  fileSystems."/persist" = {
    device = "/dev/disk/by-partlabel/persist";
    fsType = "ext4";
    options = [ "noatime" "x-systemd.device-timeout=15s" ];
    neededForBoot = true;
  };
  fileSystems."/nix/.ro-store" = {
    device = "/dev/disk/by-partlabel/nix-store";
    fsType = "squashfs";
    options = [ "ro" ];
    neededForBoot = true;
  };
  fileSystems."/nix/store" = lib.mkForce {
    overlay = {
      lowerdir = [ "/nix/.ro-store" ];
      upperdir = "/persist/nix/rw-store/store";
      workdir = "/persist/nix/rw-store/work";
    };
    neededForBoot = true;
  };
  fileSystems."/nix/var" = {
    device = "/persist/nix/var";
    fsType = "none";
    options = [ "bind" "x-systemd.requires-mounts-for=/persist" ];
  };
  fileSystems."/home" = {
    device = "/persist/home";
    fsType = "none";
    options = [ "bind" "nofail" "x-systemd.requires-mounts-for=/persist" ];
  };

  nix.enable = lib.mkForce true;
  nix.settings = {
    experimental-features = [ "nix-command" "flakes" ];
    trusted-users = [ "root" "@wheel" ];
  };
  system.switch.enable = lib.mkForce true;

  # Expand /persist partition to fill the Proxmox Ceph RBD disk on first boot.
  systemd.services.grow-persist = {
    description = "Grow /persist partition and ext4 filesystem to fill disk";
    wantedBy = [ "multi-user.target" ];
    before = [ "k3s.service" ];
    unitConfig.RequiresMountsFor = [ "/persist" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    path = [ pkgs.cloud-utils pkgs.gptfdisk pkgs.e2fsprogs pkgs.util-linux pkgs.gawk pkgs.gnused ];
    script = ''
      set -euo pipefail
      dev=$(readlink -f /dev/disk/by-partlabel/persist)
      disk=$(lsblk -no pkname "$dev" | head -n1)
      partnum=$(cat "/sys/class/block/$(basename "$dev")/partition")
      if [ -n "$disk" ] && [ -n "$partnum" ]; then
        growpart "/dev/$disk" "$partnum" || true
        resize2fs "$dev" || true
      fi
    '';
  };

  # Register SquashFS store paths in the Nix DB once per flashed image.
  systemd.services.nix-load-image-db = {
    description = "Register squashfs store paths in the Nix DB";
    wantedBy = [ "multi-user.target" ];
    before = [ "nix-daemon.service" ];
    unitConfig.RequiresMountsFor = [ "/nix/var" "/nix/store" "/boot" ];
    unitConfig.ConditionPathExists = "/boot/nixos/registration";
    serviceConfig.Type = "oneshot";
    path = [ config.nix.package pkgs.coreutils ];
    script = ''
      marker=/nix/var/nix/.image-db-$(sha256sum /boot/nixos/registration | cut -c1-16)
      if [ ! -e "$marker" ]; then
        mkdir -p /nix/var/nix/profiles
        nix-store --load-db < /boot/nixos/registration
        nix-env -p /nix/var/nix/profiles/system --set "$(readlink -f /run/current-system)"
        touch "$marker"
      fi
    '';
  };

  image.repart.partitions = {
    "10-esp" = {
      contents = {
        "/EFI/BOOT/BOOT${lib.toUpper efiArch}.EFI".source =
          "${pkgs.systemd}/lib/systemd/boot/efi/systemd-boot${efiArch}.efi";
        "/EFI/systemd/systemd-boot${efiArch}.efi".source =
          "${pkgs.systemd}/lib/systemd/boot/efi/systemd-boot${efiArch}.efi";
        "/EFI/Linux/${config.system.boot.loader.ukiFile}".source =
          "${config.system.build.uki}/${config.system.boot.loader.ukiFile}";
        "/loader/loader.conf".source = pkgs.writeText "loader.conf" ''
          timeout 1
        '';
        "/nixos/registration".source = "${regInfo}/registration";
      };
      repartConfig = {
        Type = "esp";
        Format = "vfat";
        Label = "ESP";
        SizeMinBytes = "256M";
      };
    };
    "20-store" = {
      storePaths = [ config.system.build.toplevel ];
      nixStorePrefix = "/";
      repartConfig = {
        Type = "linux-generic";
        Label = "nix-store";
        Format = "squashfs";
        Minimize = "best";
      };
    };
    "30-persist" = {
      contents."/".source = persistSkeleton;
      repartConfig = {
        Type = "linux-generic";
        Label = "persist";
        Format = "ext4";
        SizeMinBytes = "128M";
      };
    };
  };
}
