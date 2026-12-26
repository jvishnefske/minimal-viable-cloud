# Minimal Viable Cloud (MVC) Bootable USB Image

Boot an immutable NixOS + k3s + Flux x86_64 node directly from a USB flash drive under **UEFI**, customize the Flux OCI artifact by editing **one plain-text file (`mvc.env`)** on a FAT partition from Windows, macOS, or Linux, and optionally attach offline airgap files without bloating the GitHub Release zip.

## Design & Image Sizes

- **Release assets:**
  - `mvc-usb-<tag>.zip` (versioned release zip)
  - `mvc-usb.zip` (stable latest URL: `/releases/latest/download/mvc-usb.zip`)
  - `SHA256SUMS`
- **Build from source (Nix flake, x86_64-linux):**
  ```bash
  nix build .#usb-image
  ls -lh result/
  ```
- **Measured artifact sizes (no bundled container images or airgap payloads):**
  - Compressed `mvc-usb.zip`: **~402 MiB**
  - Uncompressed `mvc-usb.img`: **~477 MiB**
- **UEFI & Secure Boot:**
  - Boots on **x86_64 UEFI** systems via `systemd-boot` and an unsigned Unified Kernel Image (UKI).
  - **Secure Boot must be disabled (OFF)** in UEFI firmware settings.
  - Legacy BIOS / CSM boot is not supported.
- **No baked-in credentials:**
  - Password login is disabled (`PasswordAuthentication no`, `KbdInteractiveAuthentication no`).
  - No SSH keys or cluster tokens are baked into the image. Add your SSH public key in `mvc.env` (key-only login as user `nixos` with passwordless `sudo`).

### GPT Partition Layout

The shipped `mvc-usb.img` contains three small partitions:

| # | Label | Filesystem | GPT Type | Purpose |
|---|---|---|---|---|
| 1 | `ESP` | FAT32 (100 MiB) | EFI System (`esp`) | `systemd-boot` + UKI (`EFI/Linux/nixos.efi`) |
| 2 | `nix-store` | SquashFS (~368 MiB, `xz` + `x86` BCJ) | Linux generic | Read-only immutable `/nix/store` (no docs, no Perl, no Nix DB, trimmed kernel modules) |
| 3 | `MVC-DATA` | FAT (8 MiB) | Microsoft Basic Data | **Editable on Windows/macOS/Linux** without mounting ext4: holds `mvc.env` and `airgap/` |

On **first boot**, `systemd-repart` automatically partitions the remaining free space on the USB stick into:

| # | Label | Filesystem | Purpose |
|---|---|---|---|
| 4 | `persist` | ext4 (50% of free space, min 128 MiB) | Writable k3s state (`/var/lib/rancher`, `/etc/rancher`, `/var/lib/kubelet`), SSH host keys, verified airgap binaries |
| 5 | `MVC-AIRGAP` | FAT32 (50% of free space, min 128 MiB) | User-writable FAT32 data partition for copying offline airgap bundles on Windows/macOS/Linux |

> [!NOTE]
> Use a USB flash drive of at least **2 GiB** (16 GiB+ recommended if storing an offline airgap bundle on the same stick).

## 1. Download, Verify & Flash

First verify the checksum and unzip `mvc-usb.zip` to extract `mvc-usb.img`:

```bash
sha256sum -c SHA256SUMS --ignore-missing
unzip mvc-usb.zip
```

### Linux

Identify your USB device with `lsblk` (for example `/dev/sdX`, **not** `/dev/sdX1`), then write the image:

```bash
sudo dd if=mvc-usb.img of=/dev/sdX bs=4M status=progress conv=fsync
sudo sync
```

### macOS

Identify the USB disk with `diskutil list` (for example `/dev/diskN`), unmount it, and write to the raw disk (`/dev/rdiskN`):

```bash
diskutil unmountDisk /dev/diskN
sudo dd if=mvc-usb.img of=/dev/rdiskN bs=4m
diskutil eject /dev/diskN
```

### Windows

1. Extract `mvc-usb.zip` in File Explorer (right-click → **Extract All...**) to get `mvc-usb.img`.
2. Flash `mvc-usb.img` to your USB drive using **Rufus** (in DD Image mode), **balenaEtcher**, or **Raspberry Pi Imager** (*Use custom*).
3. Re-insert the USB drive if Windows unmounted it; the `MVC-DATA` FAT partition appears automatically as a drive letter.

## 2. Edit `mvc.env` (Customize Flux OCI Image)

After flashing, open the `MVC-DATA` drive (auto-mounted on Windows, macOS, and Linux) and edit the single file **`mvc.env`** with any text editor (Notepad, TextEdit, `nano`, VS Code). Both LF and Windows CRLF line endings are supported.

An unedited `mvc.env` boots into a working single-node k3s server pointing at the default MVC Flux OCI artifact (`oci://ghcr.io/jvishnefske/minimal-viable-cloud/mvc-app:v0.1.0`).

### Supported Keys in `mvc.env`

| Key | Default | Description |
|---|---|---|
| `FLUX_OCI_URL` | `oci://ghcr.io/jvishnefske/minimal-viable-cloud/mvc-app:v0.1.0` | **Required.** Flux OCI artifact URL (`oci://<registry>/<repo>[:tag][@sha256:...]`). |
| `FLUX_OCI_TAG` | *(from URL or `latest`)* | Optional explicit OCI tag override (mutually exclusive with `FLUX_OCI_DIGEST`). |
| `FLUX_OCI_DIGEST` | *(unset)* | Optional `sha256:<64-hex>` digest pin (mutually exclusive with `FLUX_OCI_TAG`). |
| `FLUX_OCI_VERIFY` | `ignore` | `ignore` or `cosign`. When `cosign`, both `FLUX_COSIGN_IDENTITY` and `FLUX_COSIGN_ISSUER` are required. |
| `FLUX_COSIGN_IDENTITY` | *(unset)* | OIDC subject identity for Flux cosign verification. |
| `FLUX_COSIGN_ISSUER` | *(unset)* | OIDC `https://` issuer URL for Flux cosign verification. |
| `FLUX_OCI_INSECURE` | `false` *(auto `true` for local registry)* | Set `true` for plain-HTTP registries (e.g. local airgap registry on port 5000). |
| `FLUX_INTERVAL` | `1m` | Flux reconciliation interval (`<N>s`, `<N>m`, or `<N>h`). |
| `FLUX_PATH` | `./` | Relative kustomize path inside the OCI artifact (must start with `./`). |
| `HOSTNAME` | `mvc-node` | Lowercase RFC 1123 hostname. |
| `SERVER_ROLE` | `init` | `init` (1st control-plane server), `join` (additional control-plane server), or `agent` (worker). |
| `SERVER_COUNT` | `1` | Planned server count (`1`, `3`, or `N`). `SERVER_COUNT=2` logs a no-quorum warning (see [docs/topologies.md](topologies.md)). |
| `K3S_SERVER_URL` | *(unset)* | Required for `join`/`agent`: `https://<init-host>:6443`. |
| `K3S_TOKEN_FILE` | *(unset)* | Required for `join`/`agent`: path to a plain-text token file on `MVC-DATA` (never commit tokens). |
| `SSH_AUTHORIZED_KEY` | *(unset)* | Optional OpenSSH public key for user `nixos`. |
| `SSH_AUTHORIZED_KEY_FILE` | *(unset)* | Optional path to a `.pub` file on `MVC-DATA` (relative) or absolute path. |
| `AIRGAP_REGISTRY_PORT` | `5000` | Port for the local read-only OCI v2 registry when offline OCI artifacts are present. |

### Boot-Time Validation Behavior

Before starting SSH or k3s, `mvc-usb-init.service` validates `mvc.env`:
- On any syntax error, unknown key, invalid OCI URL, missing join token file, or invalid SSH key, it prints a clear `MVC USB CONFIG ERROR` banner to the console and stops cleanly (`Restart=no`).
- `k3s.service` requires `mvc-usb-init.service`, so invalid config never causes a boot-loop. Fix `mvc.env` on `MVC-DATA` and reboot.

## 3. Offline / Airgap Bundles (Without Bloating GitHub Releases)

The GitHub Release zip intentionally contains **zero** airgap binaries, k3s tarballs, or container images. To boot completely offline:

### Step A: Build & export the USB airgap subset on a connected machine

```bash
# 1. Build the airgap bundle while online (once)
nix develop -c python3 scripts/prepare_airgap_bundle.py --skip-pve

# 2. (Optional) Export Flux manifest OCI layout tarballs into airgap-bundle/oci/<repo>.tar
#    Each layout contains oci-layout, index.json, and blobs/sha256/*.

# 3. Copy only the USB-needed subset (k3s, manifests, oci-images, oci) + fresh SHA-256 manifest
nix develop -c python3 scripts/prepare_airgap_bundle.py --usb /path/to/mounted/MVC-AIRGAP
```

### Step B: Where to place the `airgap/` folder

At boot, the node searches for `bundle-manifest.json` in order across:
1. `MVC-DATA/airgap/` (on the boot stick)
2. `MVC-AIRGAP/airgap/` or `MVC-AIRGAP/` (the FAT32 partition auto-created by `systemd-repart` on first boot)
3. Any attached second USB drive or partition (`vfat`, `exfat`, or `ext4`) containing `airgap/bundle-manifest.json` or `bundle-manifest.json`.

To pre-populate a single stick **before** first boot, either use a second USB drive formatted FAT32/exFAT for `airgap/`, or boot once to let `systemd-repart` create `MVC-AIRGAP`, shut down, and copy `airgap/` onto `MVC-AIRGAP`. If you prefer creating a data partition manually before first boot (leaving at least 1 GiB free for `persist`):
- **Linux:** `sudo sgdisk -n 4:0:+8G -t 4:0700 -c 4:MVC-AIRGAP /dev/sdX && sudo partprobe /dev/sdX && sudo mkfs.vfat -F 32 -n MVC-AIRGAP /dev/sdX4`
- **macOS:** Use Disk Utility or `diskutil` on a second FAT32/ExFAT USB drive labeled `MVC-AIRGAP`.
- **Windows:** Open **Disk Management** (or `diskpart`), create a new FAT32/exFAT simple volume in unallocated space on the stick (leaving free space for `persist`) or on a second USB drive, and label it `MVC-AIRGAP`.

### Step C: Point `mvc.env` at the local offline OCI server

When `airgap/oci/` contains verified OCI layouts (e.g. `airgap/oci/mvc-app.tar`), the node automatically starts a lightweight, read-only OCI Distribution v2 HTTP server (`mvc-oci-registry.service`) on port `5000` (accessible on loopback and from cluster pods via `mvc-airgap-registry.flux-system.svc:5000`, blocked from external NICs by the firewall).

In `mvc.env`, set:

```dotenv
FLUX_OCI_URL=oci://mvc-airgap-registry.flux-system.svc:5000/mvc-app:v0.1.0
```

At boot, `mvc-usb-init.service`:
1. Verifies **every** file listed in `bundle-manifest.json` against its SHA-256 digest (fail-closed: any missing or tampered file prints `MVC AIRGAP VERIFICATION FAILED` to the console, refuses to stage any file, and halts before starting k3s).
2. Installs verified `k3s/k3s` to `/persist/bin/k3s` if present.
3. Stages verified `k3s/k3s-airgap-images-*.tar*` and `oci-images/*.tar*` into `/var/lib/rancher/k3s/agent/images/` for automatic containerd import.
4. Stages verified `manifests/flux-install.yaml` and `manifests/istio-install.yaml` into `/var/lib/rancher/k3s/server/manifests/`.
5. Unpacks verified `oci/` artifacts and starts `mvc-oci-registry.service`.

## 4. Find the Node & Verify After Boot

1. **Find the IP address:**
   - Check the attached display/serial console or your router/DHCP lease table for your configured `HOSTNAME` (default `mvc-node`).
2. **SSH into the node (requires `SSH_AUTHORIZED_KEY` in `mvc.env`):**
   ```bash
   ssh nixos@<node-ip>
   ```
3. **Verify boot config, partitions, k3s, Flux source, and airgap images:**
   ```bash
   # Boot validation summary
   cat /run/mvc-usb/status.json
   cat /run/mvc-usb/airgap-status.json

   # Verify systemd-repart created persist & MVC-AIRGAP
   lsblk -o NAME,SIZE,FSTYPE,PARTLABEL,MOUNTPOINT

   # Inspect the generated Flux OCIRepository + Kustomization manifest
   cat /var/lib/rancher/k3s/server/manifests/30-mvc-flux-source.yaml

   # Verify k3s node & Flux resources
   sudo k3s kubectl get nodes
   sudo k3s kubectl -n flux-system get ocirepository,kustomization

   # (Airgap) Verify imported container images and local OCI v2 registry
   sudo k3s ctr images ls
   curl -s http://127.0.0.1:5000/v2/_catalog
   ```
