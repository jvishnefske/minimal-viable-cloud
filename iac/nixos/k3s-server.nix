# k3s control-plane server module based on:
#   https://github.com/jvishnefske/nixos-x86-squashfs/blob/main/modules/k3s/server.nix
#
# Supports both single-node and 3-server HA embedded-etcd control planes:
# the `init` server bootstraps with `--cluster-init` and every other server
# joins `https://${servers.${init}}:6443`. Every server's TLS certificate
# includes SANs for every server IP and hostname (plus 127.0.0.1 for local
# SSH tunnels).
{ config, lib, pkgs, ... }:
let
  servers = config.mvc.k3s.servers;
  init = config.mvc.k3s.init;
  etcdBackup = config.mvc.k3s.etcdBackup;
  me = config.networking.hostName;
in
{
  options.mvc.k3s = {
    servers = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = {
        nixos-node = "10.20.0.30";
      };
      description = "The control plane: hostname -> IPv4 address.";
    };

    init = lib.mkOption {
      type = lib.types.str;
      default = "nixos-node";
      description = "Control-plane hostname that runs --cluster-init.";
    };

    etcdBackup = {
      enable = lib.mkEnableOption "automated k3s embedded-etcd snapshots to an S3-compatible bucket";

      scheduleCron = lib.mkOption {
        type = lib.types.str;
        default = "0 */6 * * *";
        description = "Cron schedule for k3s etcd snapshots (UTC).";
      };

      retention = lib.mkOption {
        type = lib.types.ints.positive;
        default = 28;
        description = "Number of snapshots to retain in S3 (28 = 7 days at 6h cadence).";
      };

      s3Endpoint = lib.mkOption {
        type = lib.types.str;
        default = "";
        example = "nyc3.digitaloceanspaces.com";
        description = "S3-compatible endpoint hostname (without scheme).";
      };

      s3Region = lib.mkOption {
        type = lib.types.str;
        default = "us-east-1";
        description = "S3 region name (use 'auto' for Cloudflare R2).";
      };

      s3Bucket = lib.mkOption {
        type = lib.types.str;
        default = "";
        description = "Target S3 bucket name for etcd snapshots.";
      };

      s3Folder = lib.mkOption {
        type = lib.types.str;
        default = "k3s-etcd";
        description = "Key prefix inside the S3 bucket.";
      };

      s3CredentialsFile = lib.mkOption {
        type = lib.types.nullOr lib.types.path;
        default = null;
        example = "/run/secrets/k3s-etcd-s3.env";
        description = "Runtime EnvironmentFile with AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY (never in /nix/store).";
      };

      s3SkipSslVerify = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = "Skip TLS certificate verification for self-signed LAN S3/MinIO endpoints.";
      };
    };
  };

  config = {
    assertions = [
      {
        assertion = !config.services.k3s.enable || (servers ? ${me} && servers.${me} == config.mvc.lanIP);
        message = "k3s-server.nix: ${me} is not a control-plane server at ${config.mvc.lanIP}";
      }
      {
        assertion = !etcdBackup.enable || (etcdBackup.s3Endpoint != "" && etcdBackup.s3Bucket != "");
        message = "k3s-server.nix: mvc.k3s.etcdBackup requires s3Endpoint and s3Bucket when enabled";
      }
      {
        assertion = !etcdBackup.enable || etcdBackup.s3CredentialsFile != null;
        message = "k3s-server.nix: mvc.k3s.etcdBackup requires s3CredentialsFile (outside /nix/store) when enabled";
      }
    ];

    services.k3s = {
      role = "server";
      clusterInit = me == init;
      serverAddr = lib.mkIf (me != init) "https://${servers.${init}}:6443";
      # gateway-api-crd: k3s >= 1.37 bundles Gateway API CRDs; Flux installs them (mvc-istio-crds).
      disable = [ "traefik" "servicelb" "gateway-api-crd" ];
      extraFlags = [
        "--advertise-address=${config.mvc.lanIP}"
        "--write-kubeconfig-mode=0640"
        "--write-kubeconfig-group=wheel"
        "--tls-san=127.0.0.1"
      ]
      ++ lib.concatLists (lib.mapAttrsToList (n: ip: [ "--tls-san=${ip}" "--tls-san=${n}" ]) servers)
      ++ lib.optionals etcdBackup.enable (
        [
          "--etcd-s3"
          "--etcd-snapshot-schedule-cron=${etcdBackup.scheduleCron}"
          "--etcd-snapshot-retention=${toString etcdBackup.retention}"
          "--etcd-s3-endpoint=${etcdBackup.s3Endpoint}"
          "--etcd-s3-region=${etcdBackup.s3Region}"
          "--etcd-s3-bucket=${etcdBackup.s3Bucket}"
          "--etcd-s3-folder=${etcdBackup.s3Folder}"
        ]
        ++ lib.optional etcdBackup.s3SkipSslVerify "--etcd-s3-skip-ssl-verify"
      );
    };

    systemd.services.k3s.serviceConfig.EnvironmentFile =
      lib.mkIf etcdBackup.enable [ etcdBackup.s3CredentialsFile ];

    networking.firewall.allowedTCPPorts = [
      6443 # Kubernetes API server
      2379
      2380 # embedded etcd: clients, peers
    ];

    environment.systemPackages = [ pkgs.fluxcd ];
  };
}
