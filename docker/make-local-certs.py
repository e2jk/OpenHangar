#!/usr/bin/env python3
"""Create and renew the certificates for OpenHangar's local-only HTTPS.

The ``certs`` service of docker/docker-compose.raspberry-pi.https.yml runs it
(see docs/raspberry-pi.md, "Local HTTPS"), in the OpenHangar image, which
already ships the ``cryptography`` library, so nothing else is downloaded.

It creates a local certificate authority (CA) the first time, valid for ten
years, then a server certificate for the names and IP addresses in
LOCAL_HTTPS_NAMES (or given on the command line), signed by that CA and
valid for 397 days. With ``--watch`` it then checks once a day and issues a
new server certificate, from the same CA, when the current one expires
within 30 days or no longer covers exactly the configured names. Devices
trust the CA once; the server certificates it signs come and go unnoticed.
After each new server certificate it touches the Traefik dynamic
configuration (``--touch``), so Traefik reloads it without a restart.

Files, under the certificate folder (``--dir``, default /certs):

    openhangar-ca.crt        the CA certificate to install on every device
    ca/openhangar-ca.key     the CA's private key: never leaves this folder
    server/openhangar.crt    the server certificate Traefik serves
    server/openhangar.key    its private key

Only ``server/`` is mounted into the Traefik container, so the CA's private
key stays out of it.
"""

from __future__ import annotations

import argparse
import datetime
import ipaddress
import os
import re
import signal
import sys
import time
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

# Apple devices refuse a TLS server certificate valid for more than 825 days
# even from a CA the user installed; 397 days is also within the limit
# browsers apply to public certificates, so no browser has reason to object.
SERVER_DAYS = 397
CA_DAYS = 3650
# Renewed this long before it expires, so a Pi that was off for a while
# still gets a new certificate in time.
RENEW_BEFORE_DAYS = 30
CHECK_EVERY_SECONDS = 86400
# Started a little in the past so a device whose clock runs slightly behind
# still accepts a certificate issued a moment ago.
BACKDATE = datetime.timedelta(hours=1)

CA_CERT = "openhangar-ca.crt"
CA_KEY = Path("ca") / "openhangar-ca.key"
SERVER_CERT = Path("server") / "openhangar.crt"
SERVER_KEY = Path("server") / "openhangar.key"

# One DNS label: letters, digits and inner hyphens, at most 63 characters.
_LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)")


class CertError(Exception):
    """A problem the user can fix; printed without a traceback."""


def parse_name(value: str) -> x509.GeneralName:
    """A host name or an IP address, as a subjectAltName entry."""
    try:
        return x509.IPAddress(ipaddress.ip_address(value))
    except ValueError:
        pass  # not an IP address: check it as a host name below
    name = value.strip().lower().rstrip(".")
    labels = name.split(".")
    if len(name) > 253 or not all(_LABEL.fullmatch(label) for label in labels):
        raise CertError(f"not a host name or IP address: {value!r}")
    return x509.DNSName(name)


def _write(path: Path, data: bytes) -> None:
    """Write through a temporary file so a reader never sees half a file.

    Every file is readable by its owner only, certificates included: Traefik
    runs as the same user, and that user is the one who copies the CA
    certificate to devices."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _key_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def load_or_create_ca(
    folder: Path, now: datetime.datetime
) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey, bool]:
    """The existing CA, or a new one. The flag is True when it was created."""
    cert_path, key_path = folder / CA_CERT, folder / CA_KEY
    if key_path.exists() or cert_path.exists():
        if not (key_path.exists() and cert_path.exists()):
            raise CertError(
                f"found only one of {CA_CERT} and {CA_KEY}: restore the "
                "missing file from a backup, or delete both to start a new "
                "CA (every device then has to trust the new one)"
            )
        key = serialization.load_pem_private_key(key_path.read_bytes(), None)
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            raise CertError(f"{CA_KEY} is not a key this script created")
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        if cert.public_key() != key.public_key():
            raise CertError(f"{CA_CERT} does not belong to {CA_KEY}")
        if cert.not_valid_after_utc <= now:
            raise CertError(
                f"the CA expired on {cert.not_valid_after_utc:%Y-%m-%d}: delete "
                f"{CA_CERT} and {CA_KEY} to start a new one, then trust it on "
                "every device again"
            )
        return cert, key, False

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "OpenHangar"),
            x509.NameAttribute(
                NameOID.COMMON_NAME, f"OpenHangar local CA {now:%Y-%m-%d}"
            ),
        ]
    )
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - BACKDATE)
        .not_valid_after(now - BACKDATE + datetime.timedelta(days=CA_DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(ski, critical=False)
        .sign(key, hashes.SHA256())
    )
    # The key first: a CA certificate without its key would block every
    # later run until someone sorts it out by hand.
    _write(key_path, _key_pem(key))
    _write(cert_path, cert.public_bytes(serialization.Encoding.PEM))
    return cert, key, True


def issue_server_cert(
    folder: Path,
    names: list[x509.GeneralName],
    ca_cert: x509.Certificate,
    ca_key: ec.EllipticCurvePrivateKey,
    now: datetime.datetime,
    days: float = SERVER_DAYS,
) -> x509.Certificate:
    """A new server certificate (and key) for ``names``, signed by the CA."""
    key = ec.generate_private_key(ec.SECP256R1())
    first = names[0].value
    not_before = now - BACKDATE
    # Never outlive the CA: a device rejects a certificate whose issuer
    # has already expired anyway.
    not_after = min(
        not_before + datetime.timedelta(days=days), ca_cert.not_valid_after_utc
    )
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, str(first))]))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    _write(folder / SERVER_KEY, _key_pem(key))
    _write(folder / SERVER_CERT, cert.public_bytes(serialization.Encoding.PEM))
    return cert


def _fingerprint(cert: x509.Certificate) -> str:
    return cert.fingerprint(hashes.SHA256()).hex(":").upper()


def renewal_reason(
    folder: Path,
    names: list[x509.GeneralName],
    ca_cert: x509.Certificate,
    now: datetime.datetime,
    renew_before: datetime.timedelta,
) -> str | None:
    """Why the server certificate needs replacing, or None when it's fine."""
    cert_path, key_path = folder / SERVER_CERT, folder / SERVER_KEY
    if not (cert_path.exists() and key_path.exists()):
        return "no server certificate yet"
    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        cert.verify_directly_issued_by(ca_cert)
    except (ValueError, TypeError, InvalidSignature):
        return "the server certificate is not one the current CA signed"
    try:
        current = cert.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value
    except x509.ExtensionNotFound:
        return "the server certificate has no names"
    if set(current) != set(names):
        return "the names changed"
    if cert.not_valid_after_utc - now <= renew_before:
        return f"it expires on {cert.not_valid_after_utc:%Y-%m-%d %H:%M} UTC"
    return None


def touch(paths: list[Path]) -> None:
    """Mark the Traefik dynamic configuration as changed, so its file
    provider (watching that folder) reads it again with the new certificate."""
    for path in paths:
        targets = sorted(path.glob("*.y*ml")) if path.is_dir() else [path]
        for target in targets:
            os.utime(target)


def check(
    folder: Path,
    names: list[x509.GeneralName],
    renew_before: datetime.timedelta,
    server_days: int,
    touch_paths: list[Path],
    force: bool = False,
) -> None:
    """Create what's missing, renew what's due, and say what was done."""
    now = datetime.datetime.now(datetime.UTC).replace(microsecond=0)
    ca_cert, ca_key, created = load_or_create_ca(folder, now)
    if created:
        _log(
            f"Created a new local CA: {CA_CERT}, valid until "
            f"{ca_cert.not_valid_after_utc:%Y-%m-%d}"
        )
        _log(f"  SHA-256 fingerprint {_fingerprint(ca_cert)}")
    reason = (
        "renewal requested"
        if force
        else renewal_reason(folder, names, ca_cert, now, renew_before)
    )
    if reason is None:
        _log("The server certificate is up to date.")
        return
    cert = issue_server_cert(folder, names, ca_cert, ca_key, now, server_days)
    touch(touch_paths)
    _log(
        f"New server certificate ({reason}) for "
        f"{', '.join(str(n.value) for n in names)}, valid until "
        f"{cert.not_valid_after_utc:%Y-%m-%d %H:%M} UTC"
    )


def _log(message: str) -> None:
    print(message, flush=True)


def _stop(signum: int, frame: object) -> None:
    raise SystemExit(0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Create and renew the certificates for OpenHangar's "
        "local-only HTTPS (docs/raspberry-pi.md, Local HTTPS)."
    )
    parser.add_argument(
        "names",
        nargs="*",
        metavar="NAME",
        help="every host name and IP address your devices use for the Pi "
        "(default: LOCAL_HTTPS_NAMES, comma- or space-separated)",
    )
    parser.add_argument(
        "--dir",
        type=Path,
        default=Path("/certs"),
        help="certificate folder (default: /certs)",
    )
    parser.add_argument(
        "--touch",
        type=Path,
        action="append",
        default=[],
        help="Traefik dynamic configuration file or folder to "
        "touch after a renewal (repeatable)",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="keep running and check again every --check-every seconds",
    )
    parser.add_argument(
        "--force", action="store_true", help="issue a new server certificate now"
    )
    parser.add_argument("--check-every", type=int, default=CHECK_EVERY_SECONDS)
    parser.add_argument("--renew-before-days", type=float, default=RENEW_BEFORE_DAYS)
    parser.add_argument("--server-days", type=float, default=SERVER_DAYS)
    args = parser.parse_args(argv)

    raw = args.names or re.split(r"[\s,]+", os.environ.get("LOCAL_HTTPS_NAMES", ""))
    try:
        names: list[x509.GeneralName] = []
        for value in filter(None, raw):
            name = parse_name(value)
            if name not in names:
                names.append(name)
        if not names:
            raise CertError("no names: set LOCAL_HTTPS_NAMES or give them as arguments")
        if not 0 < args.server_days <= SERVER_DAYS:
            raise CertError(
                f"--server-days must be more than 0 and at most {SERVER_DAYS}"
            )
    except CertError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    renew_before = datetime.timedelta(days=args.renew_before_days)
    signal.signal(signal.SIGTERM, _stop)
    force = args.force
    while True:
        try:
            check(args.dir, names, renew_before, args.server_days, args.touch, force)
        except (CertError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr, flush=True)
            if not args.watch:
                return 1
        if not args.watch:
            return 0
        force = False
        time.sleep(args.check_every)


if __name__ == "__main__":
    sys.exit(main())
