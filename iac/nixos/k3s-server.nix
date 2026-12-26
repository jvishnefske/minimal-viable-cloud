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
  };

  config = {
    assertions = [{
      assertion = !config.services.k3s.enable || (servers ? ${me} && servers.${me} == config.mvc.lanIP);
      message = "k3s-server.nix: ${me} is not a control-plane server at ${config.mvc.lanIP}";
    }];

    services.k3s = {
      role = "server";
      clusterInit = me == init;
      serverAddr = lib.mkIf (me != init) "https://${servers.${init}}:6443";
      disable = [ "traefik" "servicelb" ];
      extraFlags = [
        "--advertise-address=${config.mvc.lanIP}"
        "--write-kubeconfig-mode=0640"
        "--write-kubeconfig-group=wheel"
        "--tls-san=127.0.0.1"
      ] ++ lib.concatLists (lib.mapAttrsToList (n: ip: [ "--tls-san=${ip}" "--tls-san=${n}" ]) servers);
    };

    networking.firewall.allowedTCPPorts = [
      6443 # Kubernetes API server
      2379
      2380 # embedded etcd: clients, peers
    ];

    environment.systemPackages = [ pkgs.fluxcd ];
  };
}
