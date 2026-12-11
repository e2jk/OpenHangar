"""Stream public-key backup encryption with the official age CLI."""

import os
import re
import subprocess  # nosec B404
from typing import BinaryIO

AGE_MAGIC = b"age-encryption.org/v1\n"
RECIPIENT_SETTING = "backup_age_recipients"
_RECIPIENT_PATTERN = re.compile(r"age1[023456789acdefghjklmnpqrstuvwxyz]{58}")
_IDENTITY_PATTERN = re.compile(
    r"AGE-SECRET-KEY-1[023456789ACDEFGHJKLMNPQRSTUVWXYZ]{58}"
)


class BackupAgeError(RuntimeError):
    """An age operation failed without exposing key material."""


def parse_recipients(value: str) -> list[str]:
    recipients = list(dict.fromkeys(value.replace(",", " ").split()))
    if not recipients or any(not _RECIPIENT_PATTERN.fullmatch(r) for r in recipients):
        raise BackupAgeError("Enter one or more age X25519 public keys.")
    return recipients


def generate_key() -> tuple[str, str]:
    """Return the generated public key and private identity without saving either."""
    try:
        result = subprocess.run(  # nosec B603 B607 -- fixed executable and arguments
            # Classic X25519: age 1.4 makes a post-quantum hybrid pair by default
            # (age1pq…), which this app neither validates nor shows usefully.
            ["age-keygen", "-pq=false"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BackupAgeError("Could not create a backup key.") from exc
    public_key = next(
        (
            line.removeprefix("# public key: ")
            for line in result.stdout.splitlines()
            if line.startswith("# public key: ")
        ),
        "",
    )
    identity = _parse_identity(result.stdout)
    return parse_recipients(public_key)[0], identity


def _parse_identity(value: str) -> str:
    lines = [
        stripped
        for line in value.splitlines()
        if (stripped := line.strip()) and not stripped.startswith("#")
    ]
    if len(lines) != 1 or not _IDENTITY_PATTERN.fullmatch(lines[0]):
        raise BackupAgeError("Enter an age X25519 private key.")
    return lines[0]


def _transform(
    args: list[str],
    source: BinaryIO | int,
    target: BinaryIO | int,
    *,
    identity_fd: int | None = None,
) -> None:
    try:
        if not isinstance(source, int):
            # Buffered reads (ZIP validation or the age header probe) can leave
            # the OS descriptor ahead of the position reported by Python.
            os.lseek(source.fileno(), source.tell(), os.SEEK_SET)
        subprocess.run(  # nosec B603 B607 -- age with validated options, no shell
            ["age", *args],
            stdin=source,
            stdout=target,
            stderr=subprocess.PIPE,
            pass_fds=() if identity_fd is None else (identity_fd,),
            start_new_session=True,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BackupAgeError("The age backup operation failed.") from exc


def validate_recipients(value: str) -> list[str]:
    recipients = parse_recipients(value)
    _transform(
        ["--encrypt", *[f"--recipient={r}" for r in recipients]],
        subprocess.DEVNULL,
        subprocess.DEVNULL,
    )
    return recipients


def encrypt(source: BinaryIO, target: BinaryIO, recipients: list[str]) -> None:
    _transform(["--encrypt", *[f"--recipient={r}" for r in recipients]], source, target)


def decrypt(source: BinaryIO, target: BinaryIO, identity: str) -> None:
    key = _parse_identity(identity)
    with os.fdopen(os.memfd_create("openhangar-age-identity"), "w+b") as secret:
        secret.write(key.encode("ascii") + b"\n")
        secret.seek(0)
        fd = secret.fileno()
        _transform(
            ["--decrypt", f"--identity=/proc/self/fd/{fd}"],
            source,
            target,
            identity_fd=fd,
        )
