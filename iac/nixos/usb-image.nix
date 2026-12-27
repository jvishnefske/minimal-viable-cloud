# Minimal UEFI-bootable NixOS x86_64 USB image for Minimal Viable Cloud (MVC).
#
# GPT partition layout shipped in mvc-usb.img (inside mvc-usb.zip):
#   1  ESP        vfat      systemd-boot + UKI (unsigned; Secure Boot must be OFF)
#   2  nix-store  squashfs  xz+x86-BCJ compressed read-only /nix/store
#   3  MVC-DATA   vfat      Microsoft Basic Data (auto-mounted on Windows/macOS/Linux):
#                           holds ONE editable plain-text file `mvc.env` and `airgap/`
#
# Auto-created on first boot in remaining USB free space by systemd-repart:
#   4  persist    ext4      writable k3s state, SSH host keys, verified airgap binaries
#   5  MVC-AIRGAP vfat      user-writable FAT32 data partition for offline airgap bundles
{ config, lib, pkgs, modulesPath, ... }:

let
  efiArch = pkgs.stdenv.hostPlatform.efiArch; # "x64"
  kernel = config.boot.kernelPackages.kernel;
  kernelVer = kernel.modDirVersion;

  # Strip desktop/multimedia/wireless/non-server kernel modules without recompiling Linux.
  # Retains all USB/NVMe/SATA/SCSI/virtio storage, wired Ethernet, netfilter, bridge,
  # overlayfs, squashfs, vfat/exfat/ext4, loop, zram, and HID console drivers.
  trimmedModules = pkgs.runCommand "mvc-usb-trimmed-modules-${kernelVer}" {
    nativeBuildInputs = [ pkgs.kmod ];
  } ''
    mkdir -p "$out/lib/modules/${kernelVer}"
    cp -r "${kernel.modules}/lib/modules/${kernelVer}/." "$out/lib/modules/${kernelVer}/"
    chmod -R u+w "$out/lib/modules/${kernelVer}"

    rm -rf \
      "$out/lib/modules/${kernelVer}/kernel/sound" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/gpu" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/media" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/iio" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/infiniband" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/staging" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/bluetooth" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/net/wireless" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/net/can" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/net/wwan" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/nfc" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/isdn" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/comedi" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/fpga" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/greybus" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/thunderbolt" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/firewire" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/atm" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/pcmcia" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/memstick" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/w1" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/gnss" \
      "$out/lib/modules/${kernelVer}/kernel/drivers/accessibility"

    depmod -b "$out" "${kernelVer}"
  '';

  usbConfigPy = ../../src/minimal_viable_cloud/usb_config.py;
  usbAirgapPy = ../../src/minimal_viable_cloud/usb_airgap.py;

  # Generate the default mvc.env directly from usb_config.py so defaults stay single-sourced.
  defaultMvcEnv = pkgs.runCommand "mvc.env" {
    nativeBuildInputs = [ pkgs.python3Minimal ];
  } ''
    python3 -c '
import importlib.util, pathlib, sys
spec = importlib.util.spec_from_file_location("usb_config", "${usbConfigPy}")
mod = importlib.util.module_from_spec(spec)
sys.modules["usb_config"] = mod
spec.loader.exec_module(mod)
pathlib.Path("'"$out"'").write_text(mod.DEFAULT_MVC_ENV, encoding="utf-8")
'
  '';

  airgapReadme = pkgs.writeText "airgap-README.txt" ''
    Minimal Viable Cloud (MVC) Airgap Directory

    Place files exported by `scripts/prepare_airgap_bundle.py --usb <mount>` here
    (or on the auto-created MVC-AIRGAP partition, or on a second USB drive).

    Expected layout:
      bundle-manifest.json
      k3s/k3s
      k3s/k3s-airgap-images-amd64.tar.zst
      manifests/flux-install.yaml
      manifests/istio-install.yaml
      oci-images/*.tar
      oci/<repo>.tar  (or oci/<repo>/oci-layout + index.json + blobs/)

    At boot, every file listed in bundle-manifest.json is SHA-256 verified before
    any binary or container image is imported. Tampered bundles are refused.
  '';

  # systemd-repart definitions for first-boot auto-expansion (persist + MVC-AIRGAP).
  repartFullDir = pkgs.linkFarm "mvc-repart-full" [
    {
      name = "10-esp.conf";
      path = pkgs.writeText "10-esp.conf" ''
        [Partition]
        Type=esp
        Label=ESP
        SizeMaxBytes=100M
      '';
    }
    {
      name = "20-store.conf";
      path = pkgs.writeText "20-store.conf" ''
        [Partition]
        Type=linux-generic
        Label=nix-store
      '';
    }
    {
      name = "30-data.conf";
      path = pkgs.writeText "30-data.conf" ''
        [Partition]
        Type=EBD0A0A2-B9E5-4433-87C0-68B6B72699C7
        Label=MVC-DATA
        SizeMaxBytes=8M
      '';
    }
    {
      name = "40-persist.conf";
      path = pkgs.writeText "40-persist.conf" ''
        [Partition]
        Type=linux-generic
        Label=persist
        Format=ext4
        SizeMinBytes=128M
        Weight=500
      '';
    }
    {
      name = "50-airgap.conf";
      path = pkgs.writeText "50-airgap.conf" ''
        [Partition]
        Type=EBD0A0A2-B9E5-4433-87C0-68B6B72699C7
        Label=MVC-AIRGAP
        Format=vfat
        SizeMinBytes=128M
        Weight=500
      '';
    }
  ];

  # Fallback repart definitions when the USB stick has enough free space for persist only.
  repartPersistOnlyDir = pkgs.linkFarm "mvc-repart-persist-only" [
    {
      name = "10-esp.conf";
      path = pkgs.writeText "10-esp.conf" ''
        [Partition]
        Type=esp
        Label=ESP
        SizeMaxBytes=100M
      '';
    }
    {
      name = "20-store.conf";
      path = pkgs.writeText "20-store.conf" ''
        [Partition]
        Type=linux-generic
        Label=nix-store
      '';
    }
    {
      name = "30-data.conf";
      path = pkgs.writeText "30-data.conf" ''
        [Partition]
        Type=EBD0A0A2-B9E5-4433-87C0-68B6B72699C7
        Label=MVC-DATA
        SizeMaxBytes=8M
      '';
    }
    {
      name = "40-persist.conf";
      path = pkgs.writeText "40-persist.conf" ''
        [Partition]
        Type=linux-generic
        Label=persist
        Format=ext4
        SizeMinBytes=64M
        Weight=1000
      '';
    }
  ];
in
{
  imports = [
    "${modulesPath}/image/repart.nix"
  ];

  system.stateVersion = "26.05";
  networking.hostName = "mvc-node";

  # Immutable appliance optimizations: no Nix store writes, no Perl, no docs, minimal locales.
  nix.enable = false;
  system.switch.enable = false;
  system.etc.overlay.enable = true;
  services.userborn.enable = true;
  boot.initrd.compressor = "xz";
  boot.initrd.compressorArgs = [ "--check=crc32" "-9" ];
  boot.enableContainers = false;
  documentation.enable = false;
  documentation.man.enable = false;
  documentation.info.enable = false;
  documentation.doc.enable = false;
  documentation.nixos.enable = false;
  environment.defaultPackages = lib.mkForce [ ];
  programs.less.enable = false;
  programs.nano.enable = false;
  services.logrotate.enable = false;
  services.udisks2.enable = false;
  security.polkit.enable = false;
  xdg.sounds.enable = false;
  xdg.mime.enable = false;
  xdg.icons.enable = false;
  i18n.supportedLocales = [ "C.UTF-8/UTF-8" ];
  i18n.defaultLocale = "C.UTF-8";

  # Trim unused filesystems & kernel modules without recompiling the kernel.
  boot.supportedFilesystems = lib.mkForce [ "ext4" "vfat" "exfat" "squashfs" "overlay" ];
  system.modulesTree = lib.mkForce [ trimmedModules ];

  boot.loader.grub.enable = false;
  boot.loader.systemd-boot.enable = true;
  boot.loader.efi.canTouchEfiVariables = false;

  boot.kernelParams = [ "console=tty0" "console=ttyS0,115200n8" ];
  boot.initrd.includeDefaultModules = false;
  boot.initrd.availableKernelModules = [
    "xhci_pci"
    "ehci_pci"
    "ohci_pci"
    "usb_storage"
    "uas"
    "ahci"
    "nvme"
    "sd_mod"
    "virtio_pci"
    "virtio_blk"
    "virtio_scsi"
    "virtio_net"
    "squashfs"
    "overlay"
    "ext4"
    "vfat"
    "exfat"
    "nls_cp437"
    "nls_iso8859_1"
    "nls_utf8"
    "loop"
  ];
  boot.kernelModules = [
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
  zramSwap = {
    enable = true;
    memoryPercent = 50;
  };

  fileSystems."/" = {
    fsType = "tmpfs";
    options = [ "mode=0755" "size=50%" ];
  };
  fileSystems."/nix/store" = lib.mkForce {
    device = "/dev/disk/by-partlabel/nix-store";
    fsType = "squashfs";
    options = [ "ro" ];
    neededForBoot = true;
  };
  fileSystems."/boot" = {
    device = "/dev/disk/by-partlabel/ESP";
    fsType = "vfat";
    options = [ "umask=0077" "nofail" ];
  };

  # DHCP on wired NICs only (never match pod cni0/veth interfaces).
  networking.useDHCP = false;
  systemd.network = {
    enable = true;
    wait-online.enable = false;
    networks."10-lan" = {
      matchConfig.Name = "en* eth*";
      networkConfig.DHCP = "ipv4";
    };
  };

  networking.firewall = {
    enable = true;
    checkReversePath = "loose";
    allowedTCPPorts = [ 22 80 443 2379 2380 6443 10250 ];
    allowedTCPPortRanges = [ { from = 30000; to = 32767; } ];
    allowedUDPPorts = [ 8472 ]; # flannel VXLAN
    # Port 5000 (local OCI airgap registry) is NOT opened externally; only lo/cni0/flannel.1.
    trustedInterfaces = [ "cni0" "flannel.1" ];
  };

  systemd.targets.sleep.enable = false;
  systemd.targets.suspend.enable = false;
  systemd.targets.hibernate.enable = false;
  systemd.targets.hybrid-sleep.enable = false;

  # Key-only SSH login (no passwords or baked-in SSH keys).
  users.mutableUsers = false;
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
      KbdInteractiveAuthentication = false;
      PermitRootLogin = "prohibit-password";
      AuthorizedKeysFile = "/persist/ssh/authorized_keys .ssh/authorized_keys";
    };
    hostKeys = [
      { type = "ed25519"; path = "/persist/ssh/ssh_host_ed25519_key"; }
    ];
  };

  systemd.services.sshd = {
    after = [ "mvc-storage-init.service" "mvc-usb-init.service" ];
    wants = [ "mvc-storage-init.service" ];
  };

  # Expose minimal CLI tools (`k3s` already includes `kubectl` and `ctr` symlinks).
  environment.systemPackages = with pkgs; [
    k3s
    curl
  ];

  environment.etc."mvc-usb/usb_config.py".source = usbConfigPy;
  environment.etc."mvc-usb/usb_airgap.py".source = usbAirgapPy;
  environment.etc."mvc-usb/repart-full".source = repartFullDir;
  environment.etc."mvc-usb/repart-persist-only".source = repartPersistOnlyDir;

  # 1. Auto-expand stick on first boot via systemd-repart and mount /persist + FAT data/airgap areas.
  systemd.services.mvc-storage-init = {
    description = "Auto-partition USB free space (systemd-repart) and mount MVC storage";
    wantedBy = [ "multi-user.target" ];
    before = [ "mvc-usb-init.service" "sshd.service" "k3s.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      StandardOutput = "journal+console";
      StandardError = "journal+console";
    };
    path = with pkgs; [
      systemd
      util-linux
      e2fsprogs
      dosfstools
      coreutils
      gnugrep
    ];
    script = ''
      set -euo pipefail
      mkdir -p /persist /mnt/mvc-data /mnt/mvc-airgap /run/mvc-usb /run/mvc-airgap-scan \
               /var/lib/rancher /etc/rancher /var/lib/kubelet /home

      store_dev=$(readlink -f /dev/disk/by-partlabel/nix-store 2>/dev/null || true)
      boot_disk=""
      if [ -n "$store_dev" ]; then
        boot_disk=$(lsblk -no pkname "$store_dev" | head -n1 || true)
      fi

      if [ -n "$boot_disk" ] && [ -b "/dev/$boot_disk" ]; then
        echo "[mvc-usb] Running systemd-repart on /dev/$boot_disk"
        if ! systemd-repart --definitions=/etc/mvc-usb/repart-full --dry-run=no --empty=refuse --discard=no "/dev/$boot_disk"; then
          echo "[mvc-usb] Retrying systemd-repart with persist-only layout on /dev/$boot_disk"
          systemd-repart --definitions=/etc/mvc-usb/repart-persist-only --dry-run=no --empty=refuse --discard=no "/dev/$boot_disk" || true
        fi
        udevadm settle --timeout=10 || true
      fi

      if [ -e /dev/disk/by-partlabel/persist ]; then
        mount -t ext4 -o noatime /dev/disk/by-partlabel/persist /persist
        echo "[mvc-usb] Mounted /persist from /dev/disk/by-partlabel/persist"
      else
        mount -t tmpfs -o mode=0755,size=50% tmpfs /persist
        echo "[mvc-usb] WARNING: No free disk space for persist partition; using ephemeral tmpfs /persist"
      fi

      mkdir -p /persist/ssh /persist/secrets /persist/rancher /persist/etc-rancher \
               /persist/kubelet /persist/bin /persist/home/nixos
      chmod 755 /persist/ssh /persist/rancher /persist/etc-rancher /persist/bin /persist/home
      chmod 700 /persist/secrets /persist/kubelet /persist/home/nixos
      chown nixos:users /persist/home/nixos

      mount --bind /persist/rancher /var/lib/rancher
      mount --bind /persist/etc-rancher /etc/rancher
      mount --bind /persist/kubelet /var/lib/kubelet
      mount --bind /persist/home /home

      if [ -e /dev/disk/by-partlabel/MVC-DATA ]; then
        mount -t vfat -o ro,utf8 /dev/disk/by-partlabel/MVC-DATA /mnt/mvc-data || \
          mount -t vfat -o ro /dev/disk/by-partlabel/MVC-DATA /mnt/mvc-data
        echo "[mvc-usb] Mounted MVC-DATA at /mnt/mvc-data"
      fi

      if [ -e /dev/disk/by-partlabel/MVC-AIRGAP ]; then
        mount -t vfat -o ro,utf8 /dev/disk/by-partlabel/MVC-AIRGAP /mnt/mvc-airgap || \
          mount -t vfat -o ro /dev/disk/by-partlabel/MVC-AIRGAP /mnt/mvc-airgap || true
      fi

      # Also scan any attached external data/airgap partitions (e.g. a second USB stick or disk).
      while IFS= read -r line; do
        dev="" fstype="" partlabel="" mountpoint=""
        eval "$line"
        [ -n "$dev" ] || continue
        [ -z "$mountpoint" ] || continue
        case "$partlabel" in
          ESP|nix-store|MVC-DATA|MVC-AIRGAP|persist) continue ;;
        esac
        case "$fstype" in
          vfat|exfat|ext4)
            mp="/run/mvc-airgap-scan/$(basename "$dev")"
            mkdir -p "$mp"
            if mount -t "$fstype" -o ro "$dev" "$mp" 2>/dev/null; then
              echo "[mvc-usb] Mounted external candidate $dev ($fstype) at $mp"
            fi
            ;;
        esac
      done < <(lsblk -P -o PATH,FSTYPE,PARTLABEL,MOUNTPOINT | sed 's/PATH=/dev=/; s/FSTYPE=/fstype=/; s/PARTLABEL=/partlabel=/; s/MOUNTPOINT=/mountpoint=/')
    '';
  };

  # 2. Validate mvc.env and verify/stage any airgap bundle BEFORE starting SSH/OCI registry/k3s.
  # Fails cleanly with Restart=no on invalid config or tampered airgap bundle (never boot-loops).
  systemd.services.mvc-usb-init = {
    description = "Validate MVC USB mvc.env configuration and airgap bundle";
    wantedBy = [ "multi-user.target" ];
    requires = [ "mvc-storage-init.service" ];
    after = [ "mvc-storage-init.service" "systemd-networkd.service" ];
    before = [ "sshd.service" "mvc-oci-registry.service" "k3s.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      Restart = "no";
      StandardOutput = "journal+console";
      StandardError = "journal+console";
    };
    path = with pkgs; [
      python3Minimal
      iproute2
      nettools
      gawk
      coreutils
      systemd
    ];
    script = ''
      set -euo pipefail

      env_file=""
      if [ -f /mnt/mvc-data/mvc.env ]; then
        env_file=/mnt/mvc-data/mvc.env
      elif [ -f /boot/mvc.env ]; then
        env_file=/boot/mvc.env
      else
        echo "============================================================" >&2
        echo "MVC USB CONFIG ERROR — mvc.env not found on MVC-DATA or /boot" >&2
        echo "============================================================" >&2
        exit 1
      fi

      node_ip=""
      for _ in 1 2 3 4 5 6; do
        node_ip=$(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n1 || true)
        [ -n "$node_ip" ] && break
        sleep 0.5
      done

      python3 /etc/mvc-usb/usb_config.py apply "$env_file" \
        --k3s-config /etc/rancher/k3s/config.yaml \
        --k3s-role-env /run/mvc-usb/runtime.env \
        --token-out /persist/secrets/k3s-token \
        --ssh-keys-out /persist/ssh/authorized_keys \
        --flux-manifest-out /var/lib/rancher/k3s/server/manifests/30-mvc-flux-source.yaml \
        --status-out /run/mvc-usb/status.json

      # authorized_keys is written mode 0640 (root:root); let the login user's group read it for sshd.
      if [ -f /persist/ssh/authorized_keys ]; then
        chgrp users /persist/ssh/authorized_keys
      fi

      # shellcheck disable=SC1091
      source /run/mvc-usb/runtime.env
      if [ -n "''${MVC_HOSTNAME:-}" ]; then
        hostname "$MVC_HOSTNAME" || true
      fi

      search_args=(--search /mnt/mvc-data --search /mnt/mvc-airgap)
      for d in /run/mvc-airgap-scan/*; do
        [ -d "$d" ] && search_args+=(--search "$d")
      done

      python3 /etc/mvc-usb/usb_airgap.py stage \
        "''${search_args[@]}" \
        --images-dest /var/lib/rancher/k3s/agent/images \
        --manifests-dest /var/lib/rancher/k3s/server/manifests \
        --bin-dest /persist/bin \
        --oci-dest /run/mvc-oci-registry \
        --status-out /run/mvc-usb/airgap-status.json \
        --role "''${MVC_K3S_ROLE:-server}"

      if python3 -c '
import json, pathlib, sys
data = json.loads(pathlib.Path("/run/mvc-usb/airgap-status.json").read_text())
sys.exit(0 if data.get("oci_repos") else 1)
'; then
        touch /run/mvc-usb/oci-registry-enabled
        reg_ip="''${node_ip:-127.0.0.1}"
        python3 /etc/mvc-usb/usb_config.py apply "$env_file" \
          --k3s-config /etc/rancher/k3s/config.yaml \
          --k3s-role-env /run/mvc-usb/runtime.env \
          --token-out /persist/secrets/k3s-token \
          --ssh-keys-out /persist/ssh/authorized_keys \
          --flux-manifest-out /var/lib/rancher/k3s/server/manifests/30-mvc-flux-source.yaml \
          --status-out /run/mvc-usb/status.json \
          --local-registry-ip "$reg_ip"
      fi
    '';
  };

  # 3. Local read-only OCI v2 registry server (started only when airgap/oci/ provides OCI artifacts).
  systemd.services.mvc-oci-registry = {
    description = "MVC Airgap Local OCI Distribution v2 Registry";
    wantedBy = [ "multi-user.target" ];
    requires = [ "mvc-usb-init.service" ];
    after = [ "mvc-usb-init.service" ];
    before = [ "k3s.service" ];
    unitConfig.ConditionPathExists = "/run/mvc-usb/oci-registry-enabled";
    serviceConfig = {
      Type = "simple";
      EnvironmentFile = "/run/mvc-usb/runtime.env";
      ExecStart = "${pkgs.python3Minimal}/bin/python3 /etc/mvc-usb/usb_airgap.py serve --oci-dir /run/mvc-oci-registry --host 0.0.0.0 --port \${MVC_AIRGAP_REGISTRY_PORT}";
      Restart = "on-failure";
      RestartSec = "3s";
      StandardOutput = "journal+console";
      StandardError = "journal+console";
    };
  };

  # 4. k3s service (supports init/join server or agent role from mvc.env, and optional airgap k3s binary).
  systemd.services.k3s = {
    description = "Lightweight Kubernetes (k3s) configured from MVC USB mvc.env";
    wantedBy = [ "multi-user.target" ];
    requires = [ "mvc-usb-init.service" "mvc-storage-init.service" ];
    after = [ "mvc-usb-init.service" "mvc-oci-registry.service" "firewall.service" "systemd-networkd.service" ];
    wants = [ "firewall.service" ];
    path = with pkgs; [
      k3s
      iptables
      iproute2
      conntrack-tools
      socat
      util-linux
      coreutils
    ];
    serviceConfig = {
      Type = "exec";
      EnvironmentFile = "/run/mvc-usb/runtime.env";
      KillMode = "process";
      Delegate = "yes";
      Restart = "on-failure";
      RestartSec = "5s";
      LimitNOFILE = 1048576;
      LimitNPROC = "infinity";
      LimitCORE = "infinity";
      TasksMax = "infinity";
      TimeoutStartSec = 0;
    };
    script = ''
      set -euo pipefail
      k3s_bin="${pkgs.k3s}/bin/k3s"
      if [ -x /persist/bin/k3s ]; then
        k3s_bin="/persist/bin/k3s"
        echo "[mvc-usb] Using verified airgap k3s binary: $k3s_bin"
      fi
      role="''${MVC_K3S_ROLE:-server}"
      exec "$k3s_bin" "$role" --config /etc/rancher/k3s/config.yaml
    '';
  };

  # Shipped GPT disk image built purely by systemd-repart.
  image.repart = {
    enable = true;
    name = "mvc-usb";
    compression.enable = false;
    mkfsOptions = {
      squashfs = [ "-comp" "xz" "-Xbcj" "x86" "-b" "1M" ];
    };
    partitions = {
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
        };
        repartConfig = {
          Type = "esp";
          Format = "vfat";
          Label = "ESP";
          SizeMinBytes = "48M";
          SizeMaxBytes = "48M";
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
      "30-data" = {
        contents = {
          "/mvc.env".source = defaultMvcEnv;
          "/airgap/README.txt".source = airgapReadme;
        };
        repartConfig = {
          # Microsoft Basic Data GUID so Windows, macOS, and Linux all auto-mount MVC-DATA.
          Type = "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7";
          Format = "vfat";
          Label = "MVC-DATA";
          SizeMinBytes = "8M";
        };
      };
    };
  };
}
