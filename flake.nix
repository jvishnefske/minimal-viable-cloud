{
  description = "Minimal Viable Cloud: Proxmox PVE + Ceph + Fedora CoreOS & Ubuntu Core + Flux + Connect RPC + OTel + Grafana pytest suite";

  inputs = {
    nixpkgs.url = "nixpkgs";
  };

  outputs = { self, nixpkgs }:
    let
      system = "x86_64-linux";
      pkgs = import nixpkgs { inherit system; };
      pythonEnv = pkgs.python3.withPackages (ps: with ps; [
        pytest
        pytest-cov
        requests
        pyyaml
        playwright
        typer
        pydantic
        hatchling
      ]);
      tfProviders = with pkgs.terraform-providers; [
        bpg_proxmox
        hashicorp_external
        hashicorp_local
        hashicorp_null
      ];
      tofuWithProviders = pkgs.opentofu.withPlugins (_: tfProviders);
      nixosMvcSystem = nixpkgs.lib.nixosSystem {
        inherit system;
        modules = [ ./iac/nixos/vm-host.nix ];
      };
      nixosMvcRawZst = nixosMvcSystem.config.system.build.image;
      nixosMvcUsb = nixpkgs.lib.nixosSystem {
        inherit system;
        modules = [ ./iac/nixos/usb-image.nix ];
      };
      usbImageRaw = nixosMvcUsb.config.system.build.image;
      usbImageZip = pkgs.runCommand "mvc-usb-zip" {
        nativeBuildInputs = [ pkgs.zip pkgs.coreutils ];
      } ''
        mkdir -p "$out"
        workdir=$(mktemp -d)
        cp "${usbImageRaw}/${nixosMvcUsb.config.image.fileName}" "$workdir/mvc-usb.img"
        chmod 0644 "$workdir/mvc-usb.img"
        (cd "$workdir" && zip -9 "$out/mvc-usb.zip" mvc-usb.img)
        (cd "$out" && sha256sum mvc-usb.zip > SHA256SUMS)
      '';
    in
    {
      nixosConfigurations = {
        mvc-node = nixosMvcSystem;
        mvc-usb = nixosMvcUsb;
      };

      packages.${system} = {
        nixos-mvc-raw-zst = nixosMvcRawZst;
        usb-image-raw = usbImageRaw;
        usb-image = usbImageZip;
      };

      devShells.${system}.default = pkgs.mkShell {
        packages = with pkgs; [
          pythonEnv
          ruff
          uv
          openssl
          qemu
          go
          protobuf
          protoc-gen-go
          protoc-gen-connect-go
          xorriso
          butane
          tofuWithProviders
          mtools
          fluxcd
          kubectl
          istioctl
          skopeo
          zstd
          squashfsTools
          chromium
          git
          openssh
          curl
          xz
          jq
          OVMF
        ];

        shellHook = ''
          export CHROMIUM_EXECUTABLE="${pkgs.chromium}/bin/chromium"
          export OVMF_CODE="${pkgs.OVMF.fd}/FV/OVMF_CODE.fd"
          export OVMF_VARS="${pkgs.OVMF.fd}/FV/OVMF_VARS.fd"
          export NIX_TF_PROVIDERS="${pkgs.symlinkJoin { name = "tf-providers"; paths = tfProviders; }}"
        '';
      };
    };
}
