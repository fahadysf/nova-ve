# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""Private certificate authority for controller <-> agent mutual TLS (#436).

The controller holds the CA. An agent certificate is valid for server
authentication only and names exactly its host id; the controller certificate
is valid for client authentication only. An agent therefore cannot act as a
client against another agent, and one agent cannot impersonate another.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import os
import ssl
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

AGENT_DOMAIN = "agent.nova-ve.internal"
CONTROLLER_NAME = "nova-ve-controller"


def agent_server_name(host_id: str) -> str:
    return f"{host_id}.{AGENT_DOMAIN}"


def write_private(path: Path, data: bytes) -> None:
    """Atomically write an owner-only file."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + ".tmp")
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
    os.replace(temporary, path)


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def new_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def key_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def cert_pem(cert: x509.Certificate) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


def fingerprint(pem: bytes) -> str:
    cert = x509.load_pem_x509_certificate(pem)
    return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()


def _builder(subject: x509.Name, issuer: x509.Name, public_key, days: int) -> x509.CertificateBuilder:
    now = dt.datetime.now(dt.timezone.utc)
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        # Tolerate clock skew between freshly installed hosts.
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=days))
    )


class ControllerPki:
    """CA and controller client certificate stored under ``directory``."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self.ca_cert_path = self.directory / "ca.crt"
        self.ca_key_path = self.directory / "ca.key"
        self.client_cert_path = self.directory / "controller.crt"
        self.client_key_path = self.directory / "controller.key"

    def ensure(self) -> None:
        if not (self.ca_cert_path.exists() and self.ca_key_path.exists()):
            key = new_key()
            name = _name("nova-ve cluster CA")
            cert = (
                _builder(name, name, key.public_key(), 3650)
                .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
                .add_extension(
                    x509.KeyUsage(
                        digital_signature=True, key_cert_sign=True, crl_sign=True,
                        content_commitment=False, key_encipherment=False,
                        data_encipherment=False, key_agreement=False,
                        encipher_only=False, decipher_only=False,
                    ),
                    critical=True,
                )
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
                .sign(key, hashes.SHA256())
            )
            write_private(self.ca_key_path, key_pem(key))
            write_private(self.ca_cert_path, cert_pem(cert))
        if not (self.client_cert_path.exists() and self.client_key_path.exists()):
            key = new_key()
            cert = self._issue(CONTROLLER_NAME, key.public_key(), ExtendedKeyUsageOID.CLIENT_AUTH)
            write_private(self.client_key_path, key_pem(key))
            write_private(self.client_cert_path, cert)

    def _issue(self, common_name: str, public_key, usage) -> bytes:
        ca = x509.load_pem_x509_certificate(self.ca_cert_path.read_bytes())
        ca_key = serialization.load_pem_private_key(self.ca_key_path.read_bytes(), password=None)
        builder = (
            _builder(_name(common_name), ca.subject, public_key, 825 * 2)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(common_name)]), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                critical=False,
            )
        )
        return cert_pem(builder.sign(ca_key, hashes.SHA256()))

    def ca_pem(self) -> bytes:
        self.ensure()
        return self.ca_cert_path.read_bytes()

    def sign_agent(self, csr_pem: bytes, host_id: str) -> bytes:
        """Sign an agent CSR. Only the public key is taken from the request."""
        self.ensure()
        csr = x509.load_pem_x509_csr(csr_pem)
        if not csr.is_signature_valid:
            raise ValueError("certificate request signature is invalid")
        return self._issue(agent_server_name(host_id), csr.public_key(), ExtendedKeyUsageOID.SERVER_AUTH)

    def client_context(self) -> ssl.SSLContext:
        self.ensure()
        context = ssl.create_default_context(cafile=str(self.ca_cert_path))
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(self.client_cert_path, self.client_key_path)
        return context


def new_csr(key: ec.EllipticCurvePrivateKey) -> bytes:
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(_name("nova-ve-agent"))
        .sign(key, hashes.SHA256())
    )
    return csr.public_bytes(serialization.Encoding.PEM)
