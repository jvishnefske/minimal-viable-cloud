"""Per-session TLS material for the airgapped Proxmox VE node.

The harness creates a throwaway certificate authority for every test session and issues two
server certificates from it:

* the airgap artifact server on the Proxmox bridge, which guest VMs download k3s and OCI images from
* the Proxmox VE API (pveproxy), which the harness talks to through a QEMU port forward on 127.0.0.1

Clients verify both against the session CA, so no TLS connection in the harness skips certificate
validation. The keys never leave the session directory and the Proxmox VM.
"""

from __future__ import annotations

import ipaddress
import os
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

CA_DAYS = 2
LEAF_DAYS = 2
_EC_CURVE = "prime256v1"


@dataclass(frozen=True)
class ServerCert:
    """A server certificate and its private key, both PEM files."""

    cert: Path
    key: Path


@dataclass(frozen=True)
class SessionPki:
    """The session CA and the server certificates it issued."""

    ca_cert: Path
    airgap_server: ServerCert
    pve_api: ServerCert

    def ca_pem(self) -> str:
        return self.ca_cert.read_text(encoding="ascii")


def _openssl(args: Sequence[str]) -> None:
    subprocess.run(["openssl", *args], check=True, capture_output=True, text=True)


def _new_key(path: Path) -> None:
    _openssl(["genpkey", "-algorithm", "EC", "-pkeyopt", f"ec_paramgen_curve:{_EC_CURVE}", "-out", str(path)])
    os.chmod(path, 0o600)


def subject_alt_names(ip_sans: Sequence[str], dns_sans: Sequence[str]) -> str:
    """Build an OpenSSL subjectAltName value, validating every entry."""
    entries: list[str] = []
    for ip in ip_sans:
        entries.append(f"IP:{ipaddress.ip_address(ip)}")
    for name in dns_sans:
        labels = name.split(".")
        if not name or len(name) > 253 or not all(lbl and len(lbl) <= 63 and lbl.isascii() for lbl in labels):
            raise ValueError(f"invalid DNS subjectAltName {name!r}")
        if not all(ch.isalnum() or ch == "-" for lbl in labels for ch in lbl):
            raise ValueError(f"invalid DNS subjectAltName {name!r}")
        entries.append(f"DNS:{name}")
    if not entries:
        raise ValueError("a server certificate needs at least one subjectAltName")
    return ",".join(entries)


def _issue_server_cert(
    out_dir: Path,
    stem: str,
    ca: ServerCert,
    common_name: str,
    ip_sans: Sequence[str],
    dns_sans: Sequence[str],
) -> ServerCert:
    key = out_dir / f"{stem}.key"
    csr = out_dir / f"{stem}.csr"
    cert = out_dir / f"{stem}.pem"
    ext = out_dir / f"{stem}.ext"
    _new_key(key)
    _openssl(["req", "-new", "-key", str(key), "-subj", f"/CN={common_name}", "-out", str(csr)])
    ext.write_text(
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature\n"
        "extendedKeyUsage=serverAuth\n"
        f"subjectAltName={subject_alt_names(ip_sans, dns_sans)}\n",
        encoding="ascii",
    )
    _openssl(
        [
            "x509",
            "-req",
            "-in",
            str(csr),
            "-CA",
            str(ca.cert),
            "-CAkey",
            str(ca.key),
            "-CAcreateserial",
            "-days",
            str(LEAF_DAYS),
            "-sha256",
            "-extfile",
            str(ext),
            "-out",
            str(cert),
        ]
    )
    csr.unlink()
    ext.unlink()
    return ServerCert(cert=cert, key=key)


def create_session_pki(
    out_dir: Path,
    *,
    airgap_ip: str,
    pve_hostname: str,
    pve_fqdn: str,
) -> SessionPki:
    """Create a fresh session CA and the airgap-server and Proxmox API server certificates under out_dir."""
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)

    ca = ServerCert(cert=out_dir / "ca.pem", key=out_dir / "ca.key")
    _new_key(ca.key)
    _openssl(
        [
            "req",
            "-x509",
            "-new",
            "-key",
            str(ca.key),
            "-subj",
            "/CN=mvc-airgap-session-ca",
            "-days",
            str(CA_DAYS),
            "-sha256",
            "-addext",
            "basicConstraints=critical,CA:TRUE,pathlen:0",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
            "-out",
            str(ca.cert),
        ]
    )

    airgap = _issue_server_cert(out_dir, "airgap-server", ca, "mvc-airgap", [airgap_ip], [])
    # pveproxy is reached through a host port forward on 127.0.0.1, and by name inside the VM.
    api = _issue_server_cert(out_dir, "pve-api", ca, pve_fqdn, ["127.0.0.1"], ["localhost", pve_hostname, pve_fqdn])
    return SessionPki(ca_cert=ca.cert, airgap_server=airgap, pve_api=api)
