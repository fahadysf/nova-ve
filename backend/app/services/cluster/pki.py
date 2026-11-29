# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""Private certificate authority for controller <-> agent mutual TLS (#436).

The controller holds the CA. An agent certificate is valid for server
authentication only and names exactly its host id; the controller certificate
is valid for client authentication only. An agent therefore cannot act as a
client against another agent, and one agent cannot impersonate another.

Keys and certificates are produced by the host's OpenSSL, always with a fixed
argument list and a private configuration file, never through a shell.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import secrets
import shutil
import ssl
import subprocess
import tempfile
from pathlib import Path

from app.services.cluster.protocol import ClusterError

AGENT_DOMAIN = "agent.nova-ve.internal"
CONTROLLER_NAME = "nova-ve-controller"
CSR_SUBJECT = "nova-ve-agent"

_CA_DAYS = 3650
_LEAF_DAYS = 1650
_MAX_PEM = 8192

# Only what is listed here ends up in a certificate; the system configuration
# and anything requested by a CSR are ignored.
_CONFIG = """\
[req]
distinguished_name = dn
prompt = no
[dn]
CN = {common_name}
[ca]
basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,digitalSignature,keyCertSign,cRLSign
subjectKeyIdentifier = hash
[leaf]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature
extendedKeyUsage = {usage}
subjectAltName = DNS:{common_name}
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
"""


def agent_server_name(host_id: str) -> str:
    return f"{host_id}.{AGENT_DOMAIN}"


def write_private(path: Path, data: bytes) -> None:
    """Atomically write an owner-only file."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # A unique name (mode 0600), so concurrent writers never share a file.
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _openssl(*args: str) -> subprocess.CompletedProcess[bytes]:
    binary = shutil.which("openssl")
    if not binary:
        raise RuntimeError("OpenSSL is required for cluster certificates and was not found.")
    result = subprocess.run(
        [binary, *args], capture_output=True, timeout=60, stdin=subprocess.DEVNULL, check=False
    )
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip().splitlines()
        raise ValueError(f"openssl {args[0]} failed: {detail[-1] if detail else result.returncode}")
    return result


def _config(directory: Path, common_name: str, usage: str = "serverAuth") -> str:
    path = directory / "openssl.cnf"
    path.write_text(_CONFIG.format(common_name=common_name, usage=usage), encoding="ascii")
    return str(path)


def new_key() -> bytes:
    """A fresh P-256 private key (PEM)."""
    # Name the curve: some builds otherwise write explicit parameters, which
    # TLS peers refuse.
    return _openssl(
        "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256",
        "-pkeyopt", "ec_param_enc:named_curve",
    ).stdout


def new_csr(key: bytes) -> bytes:
    with tempfile.TemporaryDirectory(prefix="nova-ve-pki-") as name:
        directory = Path(name)
        write_private(directory / "key.pem", key)
        return _openssl(
            "req", "-new", "-sha256", "-key", str(directory / "key.pem"),
            "-config", _config(directory, CSR_SUBJECT),
        ).stdout


def fingerprint(pem: bytes) -> str:
    """SHA-256 of the certificate's DER encoding."""
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem.decode("ascii").strip())).hexdigest()


class ControllerPki:
    """CA and controller client certificate stored under ``directory``."""

    def __init__(self, directory: Path, *, may_create_ca: bool = True) -> None:
        # False once hosts are enrolled: a new authority would strand them all.
        self.may_create_ca = may_create_ca
        self.directory = Path(directory)
        self.ca_cert_path = self.directory / "ca.crt"
        self.ca_key_path = self.directory / "ca.key"
        self.client_cert_path = self.directory / "controller.crt"
        self.client_key_path = self.directory / "controller.key"

    def ensure(self) -> None:
        """Create missing material; one process and thread at a time."""
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(self.directory / ".lock", "a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._ensure_locked()

    def _ensure_locked(self) -> None:
        if not (self.ca_cert_path.exists() and self.ca_key_path.exists()):
            if not self.may_create_ca:
                raise ClusterError(
                    "ca_unavailable",
                    "The cluster certificate authority is missing, and hosts were enrolled with "
                    "it. Restore the cluster directory from backup.",
                    status=503,
                )
            key = new_key()
            with tempfile.TemporaryDirectory(prefix="nova-ve-pki-") as name:
                directory = Path(name)
                write_private(directory / "ca.key", key)
                cert = _openssl(
                    "req", "-new", "-x509", "-sha256", "-key", str(directory / "ca.key"),
                    "-days", str(_CA_DAYS), "-set_serial", self._serial(),
                    "-config", _config(directory, "nova-ve cluster CA"), "-extensions", "ca",
                ).stdout
            write_private(self.ca_key_path, key)
            write_private(self.ca_cert_path, cert)
        if not (self.client_cert_path.exists() and self.client_key_path.exists()):
            key = new_key()
            cert = self._issue(new_csr(key), CONTROLLER_NAME, "clientAuth")
            write_private(self.client_key_path, key)
            write_private(self.client_cert_path, cert)

    @staticmethod
    def _serial() -> str:
        return f"0x{secrets.randbits(127) | 1 << 126:x}"

    def _issue(self, csr: bytes, common_name: str, usage: str) -> bytes:
        with tempfile.TemporaryDirectory(prefix="nova-ve-pki-") as name:
            directory = Path(name)
            request = directory / "request.csr"
            request.write_bytes(csr)
            return _openssl(
                "x509", "-req", "-sha256", "-in", str(request),
                "-CA", str(self.ca_cert_path), "-CAkey", str(self.ca_key_path),
                "-set_serial", self._serial(), "-days", str(_LEAF_DAYS),
                "-extfile", _config(directory, common_name, usage), "-extensions", "leaf",
            ).stdout

    def ca_pem(self) -> bytes:
        self.ensure()
        return self.ca_cert_path.read_bytes()

    def sign_agent(self, csr_pem: bytes, host_id: str) -> bytes:
        """Sign an agent CSR for ``host_id``.

        The request contributes its public key. Its subject must be the fixed
        agent subject, so a requester cannot choose any name, and requested
        extensions are never copied.
        """
        self.ensure()
        if len(csr_pem) > _MAX_PEM or csr_pem.count(b"-----BEGIN") != 1:
            raise ValueError("certificate request is not a single PEM request")
        with tempfile.TemporaryDirectory(prefix="nova-ve-pki-") as name:
            directory = Path(name)
            request = directory / "request.csr"
            request.write_bytes(csr_pem)
            subject = _openssl(
                "req", "-in", str(request), "-noout", "-subject", "-nameopt", "RFC2253",
                "-config", _config(directory, CSR_SUBJECT),
            ).stdout.decode(errors="replace").strip()
        if subject.replace("subject=", "", 1).strip() != f"CN={CSR_SUBJECT}":
            raise ValueError("certificate request has an unexpected subject")
        # Signing fails unless the request's self-signature verifies.
        return self._issue(csr_pem, agent_server_name(host_id), "serverAuth")

    def client_context(self) -> ssl.SSLContext:
        self.ensure()
        context = ssl.create_default_context(cafile=str(self.ca_cert_path))
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(self.client_cert_path, self.client_key_path)
        return context
