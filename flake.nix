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
        requests
        pyyaml
        playwright
      ]);
    in
    {
      devShells.${system}.default = pkgs.mkShell {
        packages = with pkgs; [
          pythonEnv
          qemu
          go
          protobuf
          protoc-gen-go
          protoc-gen-connect-go
          xorriso
          butane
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
        '';
      };
    };
}
