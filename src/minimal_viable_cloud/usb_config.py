"""Pure-stdlib parser, validator, and manifest renderer for the MVC USB `mvc.env` config.

Runs both in unit tests and inside the minimal NixOS USB image using `python3Minimal`
(no third-party imports).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_FLUX_OCI_URL = "oci://ghcr.io/jvishnefske/minimal-viable-cloud/mvc-app:v0.1.0"
DEFAULT_FLUX_INTERVAL = "1m"
DEFAULT_FLUX_PATH = "./"
DEFAULT_HOSTNAME = "mvc-node"
DEFAULT_AIRGAP_REGISTRY_PORT = 5000

# Directory trees command-line and mvc.env file references may point into. Tests extend this tuple.
ALLOWED_BASES: tuple[str, ...] = (
    "/mnt",
    "/media",
    "/run",
    "/persist",
    "/etc/rancher",
    "/var/lib/rancher",
)

VALID_ROLES = frozenset({"init", "join", "agent"})
VALID_VERIFY_MODES = frozenset({"ignore", "cosign"})
ALLOWED_KEYS = frozenset(
    {
        "FLUX_OCI_URL",
        "FLUX_OCI_TAG",
        "FLUX_OCI_DIGEST",
        "FLUX_OCI_VERIFY",
        "FLUX_COSIGN_IDENTITY",
        "FLUX_COSIGN_ISSUER",
        "FLUX_OCI_INSECURE",
        "FLUX_INTERVAL",
        "FLUX_PATH",
        "HOSTNAME",
        "SERVER_ROLE",
        "SERVER_COUNT",
        "K3S_SERVER_URL",
        "K3S_TOKEN_FILE",
        "SSH_AUTHORIZED_KEY",
        "SSH_AUTHORIZED_KEY_FILE",
        "AIRGAP_REGISTRY_PORT",
    }
)

_HOSTNAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_INTERVAL_RE = re.compile(r"^[1-9]\d*[smh]$", re.ASCII)
_TAG_RE = re.compile(r"^\w[A-Za-z0-9._-]{0,127}$", re.ASCII)
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_HOST_PORT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*(?::\d{1,5})?$", re.ASCII)
_REPO_RE = re.compile(r"^[a-z0-9]+(?:[._/-][a-z0-9]+)*$")
_SSH_KEY_PREFIXES = (
    "ssh-ed25519 ",
    "ssh-rsa ",
    "ecdsa-sha2-nistp256 ",
    "ecdsa-sha2-nistp384 ",
    "ecdsa-sha2-nistp521 ",
    "sk-ssh-ed25519@openssh.com ",
    "sk-ecdsa-sha2-nistp256@openssh.com ",
)

DEFAULT_MVC_ENV = f"""# Minimal Viable Cloud (MVC) USB Boot Configuration
# Edit this single file on the MVC-DATA FAT partition from Windows, macOS, or Linux.
# Blank lines and lines starting with '#' are ignored.

# Flux OCI artifact URL (required; must start with oci://).
# Examples:
#   {DEFAULT_FLUX_OCI_URL}
#   oci://mvc-airgap-registry.flux-system.svc:5000/mvc-app:v0.1.0
FLUX_OCI_URL={DEFAULT_FLUX_OCI_URL}

# Optional explicit OCI tag or digest override (mutually exclusive).
# If omitted, the :tag or @sha256:... suffix on FLUX_OCI_URL is used (default tag: latest).
# FLUX_OCI_TAG=v0.1.0
# FLUX_OCI_DIGEST=sha256:0000000000000000000000000000000000000000000000000000000000000000

# OCI signature verification: 'ignore' (default) or 'cosign'.
# When set to 'cosign', both FLUX_COSIGN_IDENTITY and FLUX_COSIGN_ISSUER are required.
FLUX_OCI_VERIFY=ignore
# FLUX_COSIGN_IDENTITY=https://github.com/jvishnefske/minimal-viable-cloud/.github/workflows/release.yml@refs/tags/v0.1.0
# FLUX_COSIGN_ISSUER=https://token.actions.githubusercontent.com

# Set true for plain-HTTP registries (auto-enabled for localhost / mvc-airgap-registry if omitted).
# FLUX_OCI_INSECURE=false

# Flux reconciliation interval and kustomize path inside the OCI artifact.
FLUX_INTERVAL={DEFAULT_FLUX_INTERVAL}
FLUX_PATH={DEFAULT_FLUX_PATH}

# Node hostname (lowercase RFC 1123 label).
HOSTNAME={DEFAULT_HOSTNAME}

# Cluster role:
#   init  - Single node (SERVER_COUNT=1) or first control-plane node (SERVER_COUNT>=3).
#   join  - Additional control-plane server joining an init server.
#   agent - Worker node joining an existing control plane.
SERVER_ROLE=init
SERVER_COUNT=1

# Required when SERVER_ROLE is 'join' or 'agent':
# K3S_SERVER_URL=https://10.20.0.11:6443
# File reference holding the shared cluster token (never commit tokens; place file on MVC-DATA).
# K3S_TOKEN_FILE=cluster-token.txt

# Optional SSH public key (password login is always disabled; leave empty for console-only).
# SSH_AUTHORIZED_KEY=ssh-ed25519 AAAA... user@host
# SSH_AUTHORIZED_KEY_FILE=authorized_keys.pub
"""


class UsbConfigError(ValueError):
    """Raised when `mvc.env` contains invalid or inconsistent settings."""


def _confine(requested: str | os.PathLike[str]) -> Path:
    """Resolve `requested` with `os.path.realpath`; it must lie strictly inside one of `ALLOWED_BASES`."""
    real = os.path.realpath(requested)
    for base in ALLOWED_BASES:
        real_base = os.path.realpath(base)
        if os.path.commonpath([real_base, real]) == real_base and real != real_base:
            return Path(real)
    raise UsbConfigError(f"Path {str(requested)!r} is outside the permitted locations: {', '.join(ALLOWED_BASES)}")


def _write_file(requested: str | os.PathLike[str], text: str, mode: int = 0o640) -> None:
    """Write `text` to a confined path, creating it with the restrictive `mode` (owner/group only)."""
    real = _confine(requested)
    os.makedirs(os.path.dirname(real), exist_ok=True)
    fd = os.open(real, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), mode)
        fh.write(text)


def _read_file(requested: str | os.PathLike[str]) -> str | None:
    """Read a confined text file, or return `None` when it does not exist as a regular file."""
    real = _confine(requested)
    if not os.path.isfile(real):
        return None
    with open(real, encoding="utf-8") as fh:
        return fh.read()


@dataclass(frozen=True)
class UsbBootConfig:
    """Validated boot configuration parsed from `mvc.env`."""

    flux_oci_url: str
    flux_registry: str
    flux_repository: str
    flux_tag: str | None
    flux_digest: str | None
    flux_verify: str
    flux_cosign_identity: str | None
    flux_cosign_issuer: str | None
    flux_insecure: bool
    flux_interval: str
    flux_path: str
    hostname: str
    server_role: str
    server_count: int
    k3s_server_url: str | None
    k3s_token_file: Path | None
    ssh_authorized_keys: tuple[str, ...]
    airgap_registry_port: int
    warnings: tuple[str, ...]


def _parse_bool(raw: str, key: str) -> bool:
    low = raw.strip().lower()
    if low in {"true", "1", "yes", "on"}:
        return True
    if low in {"false", "0", "no", "off"}:
        return False
    raise UsbConfigError(f"{key} must be a boolean (true/false), got {raw!r}")


def _unquote(value: str) -> str:
    val = value.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
        return val[1:-1]
    return val


def _parse_env_lines(text: str) -> dict[str, str]:
    cleaned = text.lstrip("\ufeff")
    result: dict[str, str] = {}
    for line_no, raw_line in enumerate(cleaned.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise UsbConfigError(f"Line {line_no}: expected KEY=VALUE, got {raw_line!r}")
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not key:
            raise UsbConfigError(f"Line {line_no}: empty key before '='")
        if key not in ALLOWED_KEYS:
            raise UsbConfigError(
                f"Line {line_no}: unknown configuration key {key!r} (allowed: {', '.join(sorted(ALLOWED_KEYS))})"
            )
        result[key] = _unquote(raw_val)
    return result


def _parse_oci_url(
    raw_url: str,
    explicit_tag: str | None,
    explicit_digest: str | None,
) -> tuple[str, str, str, str | None, str | None]:
    if not raw_url:
        raise UsbConfigError("FLUX_OCI_URL is required and must not be empty")
    if any(ch.isspace() or ord(ch) < 32 for ch in raw_url):
        raise UsbConfigError(f"FLUX_OCI_URL must not contain whitespace or control characters: {raw_url!r}")
    if not raw_url.startswith("oci://"):
        raise UsbConfigError(f"FLUX_OCI_URL must start with 'oci://', got {raw_url!r}")

    remainder = raw_url[len("oci://") :]
    if "/" not in remainder:
        raise UsbConfigError(
            f"FLUX_OCI_URL must include registry and repository (oci://<host>/<repo>), got {raw_url!r}"
        )
    registry, repo_and_ref = remainder.split("/", 1)
    if not _HOST_PORT_RE.match(registry):
        raise UsbConfigError(f"FLUX_OCI_URL has invalid registry host {registry!r}")
    if ":" in registry:
        port_num = int(registry.rsplit(":", 1)[1])
        if not (1 <= port_num <= 65535):
            raise UsbConfigError(f"FLUX_OCI_URL registry port out of range: {port_num}")

    inline_digest: str | None = None
    inline_tag: str | None = None
    repo = repo_and_ref
    if "@" in repo:
        repo, inline_digest = repo.split("@", 1)
    if ":" in repo:
        repo, inline_tag = repo.split(":", 1)

    if not repo or not _REPO_RE.match(repo):
        raise UsbConfigError(f"FLUX_OCI_URL has invalid repository path {repo!r}")

    if explicit_tag and explicit_digest:
        raise UsbConfigError("FLUX_OCI_TAG and FLUX_OCI_DIGEST are mutually exclusive; set only one")

    digest = explicit_digest or inline_digest
    tag: str | None = None
    if digest is not None:
        if not _DIGEST_RE.match(digest):
            raise UsbConfigError(f"OCI digest must match sha256:<64 lowercase hex>, got {digest!r}")
        if explicit_tag:
            raise UsbConfigError("FLUX_OCI_TAG cannot be combined with a digest in FLUX_OCI_URL")
    else:
        tag = explicit_tag or inline_tag or "latest"
        if not _TAG_RE.match(tag):
            raise UsbConfigError(f"Invalid OCI tag {tag!r}")

    base_url = f"oci://{registry}/{repo}"
    return base_url, registry, repo, tag, digest


def _resolve_config_file_ref(raw_path: str, key: str, config_dir: Path | None) -> Path:
    val = raw_path.strip()
    if not val:
        raise UsbConfigError(f"{key} must not be empty")
    if "\n" in val or "\r" in val:
        raise UsbConfigError(f"{key} must be a single file path")
    p = Path(val)
    if not p.is_absolute():
        if ".." in p.parts:
            raise UsbConfigError(f"{key} relative path must not contain '..': {val!r}")
        if config_dir is None:
            return p
        p = config_dir / p
    return _confine(p)


def _validate_ssh_key_line(line: str, source: str) -> str:
    stripped = line.strip()
    if not any(stripped.startswith(prefix) for prefix in _SSH_KEY_PREFIXES):
        raise UsbConfigError(
            f"{source} must be an OpenSSH public key (e.g. 'ssh-ed25519 AAAA...'), got {stripped[:32]!r}"
        )
    parts = stripped.split()
    if len(parts) < 2 or len(parts[1]) < 16:
        raise UsbConfigError(f"{source} appears truncated or malformed")
    return stripped


def _is_local_registry(registry: str) -> bool:
    host = registry.split(":", 1)[0].lower()
    return host in {"localhost", "127.0.0.1"} or host.endswith(".svc") or host.endswith(".svc.cluster.local")


def _validate_k3s_server_url(raw_url: str) -> str:
    if not raw_url.startswith("https://") or any(ch.isspace() for ch in raw_url):
        raise UsbConfigError(f"K3S_SERVER_URL must be an https:// URL without whitespace, got {raw_url!r}")
    host_port = raw_url[len("https://") :].rstrip("/")
    if "/" in host_port or not _HOST_PORT_RE.match(host_port):
        raise UsbConfigError(f"K3S_SERVER_URL has invalid host/port: {raw_url!r}")
    return raw_url.rstrip("/")


def parse_mvc_env(text: str, *, config_dir: Path | None = None) -> UsbBootConfig:
    """Parse and validate `mvc.env` contents, returning a `UsbBootConfig`."""
    raw = _parse_env_lines(text)
    warnings: list[str] = []

    base_url, registry, repo, tag, digest = _parse_oci_url(
        raw.get("FLUX_OCI_URL", ""),
        raw.get("FLUX_OCI_TAG") or None,
        raw.get("FLUX_OCI_DIGEST") or None,
    )

    verify = (raw.get("FLUX_OCI_VERIFY") or "ignore").lower()
    if verify not in VALID_VERIFY_MODES:
        raise UsbConfigError(f"FLUX_OCI_VERIFY must be one of {sorted(VALID_VERIFY_MODES)}, got {verify!r}")

    cosign_identity = raw.get("FLUX_COSIGN_IDENTITY") or None
    cosign_issuer = raw.get("FLUX_COSIGN_ISSUER") or None
    if verify == "cosign":
        if not cosign_identity or not cosign_issuer:
            raise UsbConfigError("FLUX_OCI_VERIFY=cosign requires both FLUX_COSIGN_IDENTITY and FLUX_COSIGN_ISSUER")
        if not cosign_issuer.startswith("https://"):
            raise UsbConfigError(f"FLUX_COSIGN_ISSUER must start with 'https://', got {cosign_issuer!r}")

    if "FLUX_OCI_INSECURE" in raw and raw["FLUX_OCI_INSECURE"]:
        flux_insecure = _parse_bool(raw["FLUX_OCI_INSECURE"], "FLUX_OCI_INSECURE")
    else:
        flux_insecure = _is_local_registry(registry)

    flux_interval = raw.get("FLUX_INTERVAL") or DEFAULT_FLUX_INTERVAL
    if not _INTERVAL_RE.match(flux_interval):
        raise UsbConfigError(f"FLUX_INTERVAL must match <N>s|<N>m|<N>h (e.g. '1m'), got {flux_interval!r}")

    flux_path = raw.get("FLUX_PATH") or DEFAULT_FLUX_PATH
    if not flux_path.startswith("./") or ".." in Path(flux_path).parts:
        raise UsbConfigError(f"FLUX_PATH must be a relative path starting with './' without '..', got {flux_path!r}")

    hostname = (raw.get("HOSTNAME") or DEFAULT_HOSTNAME).lower()
    if not _HOSTNAME_RE.match(hostname):
        raise UsbConfigError(f"HOSTNAME must be a valid RFC 1123 lowercase label, got {hostname!r}")

    server_role = (raw.get("SERVER_ROLE") or "init").lower()
    if server_role not in VALID_ROLES:
        raise UsbConfigError(f"SERVER_ROLE must be one of {sorted(VALID_ROLES)}, got {server_role!r}")

    raw_count = raw.get("SERVER_COUNT") or "1"
    try:
        server_count = int(raw_count)
    except ValueError as exc:
        raise UsbConfigError(f"SERVER_COUNT must be an integer >= 1, got {raw_count!r}") from exc
    if server_count < 1:
        raise UsbConfigError(f"SERVER_COUNT must be >= 1, got {server_count}")
    if server_count == 2:
        warnings.append(
            "SERVER_COUNT=2 has NO etcd quorum (requires 2/2; losing either host halts cluster writes). "
            "Use 1 for single-node or 3+ for HA."
        )

    k3s_server_url: str | None = None
    if raw.get("K3S_SERVER_URL"):
        k3s_server_url = _validate_k3s_server_url(raw["K3S_SERVER_URL"])

    k3s_token_file: Path | None = None
    if raw.get("K3S_TOKEN_FILE"):
        k3s_token_file = _resolve_config_file_ref(raw["K3S_TOKEN_FILE"], "K3S_TOKEN_FILE", config_dir)

    if server_role in {"join", "agent"}:
        if not k3s_server_url:
            raise UsbConfigError(f"SERVER_ROLE={server_role} requires K3S_SERVER_URL=https://<init-host>:6443")
        if not k3s_token_file:
            raise UsbConfigError(
                f"SERVER_ROLE={server_role} requires K3S_TOKEN_FILE=<path> pointing to the shared cluster token file"
            )

    ssh_keys: list[str] = []
    if raw.get("SSH_AUTHORIZED_KEY"):
        ssh_keys.append(_validate_ssh_key_line(raw["SSH_AUTHORIZED_KEY"], "SSH_AUTHORIZED_KEY"))
    if raw.get("SSH_AUTHORIZED_KEY_FILE"):
        key_path = _resolve_config_file_ref(raw["SSH_AUTHORIZED_KEY_FILE"], "SSH_AUTHORIZED_KEY_FILE", config_dir)
        if config_dir is not None or key_path.is_absolute():
            key_text = _read_file(key_path)
            if key_text is None:
                raise UsbConfigError(f"SSH_AUTHORIZED_KEY_FILE not found: {key_path}")
            for line in key_text.splitlines():
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    ssh_keys.append(_validate_ssh_key_line(stripped, f"SSH_AUTHORIZED_KEY_FILE ({key_path})"))

    raw_port = raw.get("AIRGAP_REGISTRY_PORT") or str(DEFAULT_AIRGAP_REGISTRY_PORT)
    try:
        registry_port = int(raw_port)
    except ValueError as exc:
        raise UsbConfigError(f"AIRGAP_REGISTRY_PORT must be an integer, got {raw_port!r}") from exc
    if not (1024 <= registry_port <= 65535):
        raise UsbConfigError(f"AIRGAP_REGISTRY_PORT must be between 1024 and 65535, got {registry_port}")

    return UsbBootConfig(
        flux_oci_url=base_url,
        flux_registry=registry,
        flux_repository=repo,
        flux_tag=tag,
        flux_digest=digest,
        flux_verify=verify,
        flux_cosign_identity=cosign_identity,
        flux_cosign_issuer=cosign_issuer,
        flux_insecure=flux_insecure,
        flux_interval=flux_interval,
        flux_path=flux_path,
        hostname=hostname,
        server_role=server_role,
        server_count=server_count,
        k3s_server_url=k3s_server_url,
        k3s_token_file=k3s_token_file,
        ssh_authorized_keys=tuple(ssh_keys),
        airgap_registry_port=registry_port,
        warnings=tuple(warnings),
    )


def load_mvc_env(path: Path) -> UsbBootConfig:
    """Read and validate `mvc.env` from disk."""
    text = _read_file(path)
    if text is None:
        raise UsbConfigError(f"Configuration file not found: {path}")
    return parse_mvc_env(text, config_dir=Path(os.path.dirname(os.path.realpath(path))))


def render_k3s_config(cfg: UsbBootConfig, *, token_path: str = "/persist/secrets/k3s-token") -> str:
    """Render `/etc/rancher/k3s/config.yaml` from validated USB boot config."""
    lines = [
        f"token-file: {json.dumps(token_path)}",
        f"node-name: {json.dumps(cfg.hostname)}",
    ]
    if cfg.server_role == "agent":
        lines.append(f"server: {json.dumps(cfg.k3s_server_url)}")
        return "\n".join(lines) + "\n"

    lines.extend(
        [
            'write-kubeconfig-mode: "0640"',
            'write-kubeconfig-group: "wheel"',
            "disable:",
            '  - "traefik"',
            '  - "servicelb"',
            # k3s >= 1.37 bundles Gateway API CRDs; Flux installs them (mvc-istio-crds).
            '  - "gateway-api-crd"',
            "tls-san:",
            '  - "127.0.0.1"',
            f"  - {json.dumps(cfg.hostname)}",
        ]
    )
    if cfg.server_role == "init" and cfg.server_count >= 3:
        lines.append("cluster-init: true")
    elif cfg.server_role == "join":
        lines.append(f"server: {json.dumps(cfg.k3s_server_url)}")
    return "\n".join(lines) + "\n"


def render_flux_manifests(
    cfg: UsbBootConfig,
    *,
    local_registry_ip: str | None = None,
) -> str:
    """Render Flux `Namespace`, `OCIRepository`, `Kustomization`, and optional local registry Service."""
    docs: list[str] = [
        "\n".join(
            [
                "apiVersion: v1",
                "kind: Namespace",
                "metadata:",
                "  name: flux-system",
            ]
        )
    ]

    if local_registry_ip:
        docs.append(
            "\n".join(
                [
                    "apiVersion: v1",
                    "kind: Service",
                    "metadata:",
                    "  name: mvc-airgap-registry",
                    "  namespace: flux-system",
                    "spec:",
                    "  ports:",
                    "    - name: http",
                    "      protocol: TCP",
                    f"      port: {cfg.airgap_registry_port}",
                    f"      targetPort: {cfg.airgap_registry_port}",
                ]
            )
        )
        docs.append(
            "\n".join(
                [
                    "apiVersion: v1",
                    "kind: Endpoints",
                    "metadata:",
                    "  name: mvc-airgap-registry",
                    "  namespace: flux-system",
                    "subsets:",
                    "  - addresses:",
                    f"      - ip: {json.dumps(local_registry_ip)}",
                    "    ports:",
                    "      - name: http",
                    f"        port: {cfg.airgap_registry_port}",
                    "        protocol: TCP",
                ]
            )
        )

    oci_lines = [
        "apiVersion: source.toolkit.fluxcd.io/v1",
        "kind: OCIRepository",
        "metadata:",
        "  name: mvc-flux",
        "  namespace: flux-system",
        "spec:",
        f"  interval: {json.dumps(cfg.flux_interval)}",
        f"  url: {json.dumps(cfg.flux_oci_url)}",
    ]
    if cfg.flux_insecure:
        oci_lines.append("  insecure: true")
    oci_lines.append("  ref:")
    if cfg.flux_digest:
        oci_lines.append(f"    digest: {json.dumps(cfg.flux_digest)}")
    else:
        oci_lines.append(f"    tag: {json.dumps(cfg.flux_tag)}")
    if cfg.flux_verify == "cosign":
        oci_lines.extend(
            [
                "  verify:",
                "    provider: cosign",
                "    matchOIDCIdentity:",
                f"      - issuer: {json.dumps(cfg.flux_cosign_issuer)}",
                f"        subject: {json.dumps(cfg.flux_cosign_identity)}",
            ]
        )
    docs.append("\n".join(oci_lines))

    kust_lines = [
        "apiVersion: kustomize.toolkit.fluxcd.io/v1",
        "kind: Kustomization",
        "metadata:",
        "  name: mvc-flux",
        "  namespace: flux-system",
        "spec:",
        f"  interval: {json.dumps(cfg.flux_interval)}",
        f"  path: {json.dumps(cfg.flux_path)}",
        "  prune: true",
        "  wait: true",
        "  timeout: 5m",
        "  sourceRef:",
        "    kind: OCIRepository",
        "    name: mvc-flux",
    ]
    docs.append("\n".join(kust_lines))
    return "\n---\n".join(docs) + "\n"


def _write_token(cfg: UsbBootConfig, token_real: Path) -> None:
    """Install the k3s token (owner-only): copied from K3S_TOKEN_FILE, kept if present, else generated."""
    if cfg.k3s_token_file is not None:
        token_value = _read_file(cfg.k3s_token_file)
        if token_value is None:
            raise UsbConfigError(f"K3S_TOKEN_FILE does not exist: {cfg.k3s_token_file}")
        if not token_value.strip():
            raise UsbConfigError(f"K3S_TOKEN_FILE is empty: {cfg.k3s_token_file}")
        _write_file(token_real, token_value.strip() + "\n", 0o600)
    elif not os.path.isfile(token_real) or os.path.getsize(token_real) == 0:
        _write_file(token_real, os.urandom(32).hex() + "\n", 0o600)


def _write_ssh_keys(cfg: UsbBootConfig, keys_real: Path) -> None:
    if cfg.ssh_authorized_keys:
        _write_file(keys_real, "\n".join(cfg.ssh_authorized_keys) + "\n")
    elif keys_real.exists():
        keys_real.unlink()


def apply_usb_config(
    env_path: Path,
    *,
    k3s_config_out: Path,
    k3s_role_out: Path,
    token_out: Path,
    ssh_keys_out: Path,
    flux_manifest_out: Path,
    status_out: Path,
    local_registry_ip: str | None = None,
) -> UsbBootConfig:
    """Validate `mvc.env` and write runtime config files for k3s, SSH, and Flux."""
    cfg = load_mvc_env(env_path)
    token_real = _confine(token_out)
    _write_token(cfg, token_real)
    _write_ssh_keys(cfg, _confine(ssh_keys_out))
    _write_file(k3s_config_out, render_k3s_config(cfg, token_path=str(token_real)))
    _write_file(
        k3s_role_out,
        f"MVC_HOSTNAME={cfg.hostname}\n"
        f"MVC_K3S_ROLE={'agent' if cfg.server_role == 'agent' else 'server'}\n"
        f"MVC_AIRGAP_REGISTRY_PORT={cfg.airgap_registry_port}\n",
    )
    if cfg.server_role in {"init", "join"}:
        _write_file(flux_manifest_out, render_flux_manifests(cfg, local_registry_ip=local_registry_ip))

    status = {
        "config_file": str(env_path),
        "flux_oci_url": cfg.flux_oci_url,
        "flux_tag": cfg.flux_tag,
        "flux_digest": cfg.flux_digest,
        "flux_verify": cfg.flux_verify,
        "flux_insecure": cfg.flux_insecure,
        "hostname": cfg.hostname,
        "server_role": cfg.server_role,
        "server_count": cfg.server_count,
        "ssh_keys_configured": len(cfg.ssh_authorized_keys),
        "warnings": list(cfg.warnings),
    }
    _write_file(status_out, json.dumps(status, indent=2) + "\n")
    return cfg


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for boot-time validation and config rendering."""
    parser = argparse.ArgumentParser(description="Validate and apply MVC USB mvc.env configuration.")
    sub = parser.add_subparsers(dest="command", required=True)

    val_p = sub.add_parser("validate", help="Validate mvc.env and print JSON summary")
    val_p.add_argument("env_file", type=Path)

    app_p = sub.add_parser("apply", help="Validate mvc.env and generate k3s/Flux/SSH runtime files")
    app_p.add_argument("env_file", type=Path)
    app_p.add_argument("--k3s-config", type=Path, default=Path("/etc/rancher/k3s/config.yaml"))
    app_p.add_argument("--k3s-role-env", type=Path, default=Path("/run/mvc-usb/runtime.env"))
    app_p.add_argument("--token-out", type=Path, default=Path("/persist/secrets/k3s-token"))
    app_p.add_argument("--ssh-keys-out", type=Path, default=Path("/persist/ssh/authorized_keys"))
    app_p.add_argument(
        "--flux-manifest-out",
        type=Path,
        default=Path("/var/lib/rancher/k3s/server/manifests/30-mvc-flux-source.yaml"),
    )
    app_p.add_argument("--status-out", type=Path, default=Path("/run/mvc-usb/status.json"))
    app_p.add_argument("--local-registry-ip", default="")

    args = parser.parse_args(argv)
    try:
        if args.command == "validate":
            cfg = load_mvc_env(args.env_file)
            for warning in cfg.warnings:
                print(f"[mvc-usb] WARNING: {warning}", file=sys.stderr)
            print(
                json.dumps(
                    {
                        "flux_oci_url": cfg.flux_oci_url,
                        "flux_tag": cfg.flux_tag,
                        "flux_digest": cfg.flux_digest,
                        "hostname": cfg.hostname,
                        "server_role": cfg.server_role,
                        "server_count": cfg.server_count,
                    },
                    indent=2,
                )
            )
            return 0

        cfg = apply_usb_config(
            args.env_file,
            k3s_config_out=args.k3s_config,
            k3s_role_out=args.k3s_role_env,
            token_out=args.token_out,
            ssh_keys_out=args.ssh_keys_out,
            flux_manifest_out=args.flux_manifest_out,
            status_out=args.status_out,
            local_registry_ip=args.local_registry_ip or None,
        )
        for warning in cfg.warnings:
            print(f"[mvc-usb] WARNING: {warning}", file=sys.stderr)
        ref = cfg.flux_digest or cfg.flux_tag
        print(
            f"[mvc-usb] Validated {args.env_file}: hostname={cfg.hostname} role={cfg.server_role} "
            f"flux_oci={cfg.flux_oci_url} ({ref})"
        )
        return 0
    except UsbConfigError as exc:
        print("", file=sys.stderr)
        print("============================================================", file=sys.stderr)
        print("MVC USB CONFIG ERROR — boot halted before starting k3s/Flux", file=sys.stderr)
        print(f"File: {args.env_file}", file=sys.stderr)
        print(f"Reason: {exc}", file=sys.stderr)
        print("Fix mvc.env on the MVC-DATA FAT partition and reboot.", file=sys.stderr)
        print("============================================================", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
