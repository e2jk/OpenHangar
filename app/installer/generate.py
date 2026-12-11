"""The files of a new install: compose file, .env with fresh secrets, the
managed database file and, behind Traefik, its TLS settings.

Nothing here prompts or prints: cli.py asks the questions, this module turns
the answers into files, all or nothing.
"""

from __future__ import annotations

import contextlib
import ipaddress
import os
import re
import secrets
import subprocess  # nosec B404
from dataclasses import dataclass, field
from pathlib import Path

from services import backup_age

# Where the image keeps the reference files (docker/Dockerfile copies them).
SOURCES_DIR = Path("/usr/local/share/openhangar/install")
MANAGED_DB_SCRIPT = Path(
    "/usr/local/share/openhangar/managed-database/openhangar-database.sh"
)

MODES = ("traefik", "local")

# What makes a folder an existing install: init never writes over any of it.
EXISTING_INSTALL_MARKERS = (
    "docker-compose.yml",
    "compose.yml",
    ".env",
    "openhangar",
    "openhangar-managed",
    "traefik",
)

DATA_FOLDERS = ("uploads", "backups", "logs")

_HOSTNAME = re.compile(
    r"^(?=.{1,253}$)(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))+$"
)
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class InstallError(Exception):
    """A problem the person running the installer can fix; the message says how."""


@dataclass
class Settings:
    mode: str
    hostname: str = ""
    acme_email: str = ""
    docker_gid: int | None = None
    bind_address: str = "127.0.0.1"
    port: int = 5000
    # Names or addresses the instance is reached at on the local network
    # (local mode with a non-loopback bind address).
    lan_hosts: list[str] = field(default_factory=list)
    # An age public key supplied by the person; None means generate a keypair.
    backup_recipient: str | None = None


@dataclass
class Result:
    setup_url: str
    # The private half of a generated age keypair, shown once; None when the
    # person supplied their own recipient.
    backup_identity: str | None
    backup_recipient: str
    written: list[Path]


def check_hostname(value: str) -> str:
    value = value.strip().lower().rstrip(".")
    if not _HOSTNAME.match(value):
        raise InstallError(
            f"'{value}' is not a valid host name: use the full name the site "
            "will be reached at, such as hangar.example.org."
        )
    return value


def check_email(value: str) -> str:
    value = value.strip()
    if not _EMAIL.match(value):
        raise InstallError(
            f"'{value}' is not an email address. Let's Encrypt uses it for "
            "notices about this site's certificate."
        )
    return value


def check_recipient(value: str) -> str:
    try:
        recipients = backup_age.parse_recipients(value)
    except backup_age.BackupAgeError:
        raise InstallError(
            "The backup key must be an age public key (age1…), such as the one "
            "`age-keygen` prints as 'public key'."
        ) from None
    return ",".join(recipients)


def check_bind_address(value: str) -> str:
    value = value.strip()
    try:
        ipaddress.ip_address(value)
    except ValueError:
        raise InstallError(
            f"'{value}' is not an IP address: use 127.0.0.1 (this machine "
            "only), this machine's address on your network, or 0.0.0.0 (every "
            "network it's on)."
        ) from None
    return value


def check_port(value: str | int) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError):
        port = 0
    if not 1 <= port <= 65535:
        raise InstallError(f"'{value}' is not a port number (1–65535).")
    return port


def check_lan_host(value: str) -> str:
    value = value.strip().lower()
    with contextlib.suppress(ValueError):  # not an address: maybe a host name
        ipaddress.ip_address(value)
        return value
    if re.match(r"^(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))*$", value):
        return value
    raise InstallError(f"'{value}' is neither an IP address nor a host name.")


def is_loopback(bind_address: str) -> bool:
    return ipaddress.ip_address(bind_address).is_loopback


def existing_install(directory: Path) -> list[str]:
    """The markers of an existing install found in ``directory``."""
    return [name for name in EXISTING_INSTALL_MARKERS if (directory / name).exists()]


def generate_age_keypair() -> tuple[str, str]:
    """(public key, private key), from the same code as Configuration → Backup."""
    try:
        return backup_age.generate_key()
    except backup_age.BackupAgeError as exc:
        raise InstallError(str(exc)) from exc


def managed_database_file() -> str:
    """openhangar-managed/openhangar.yml for a new instance, from the image's
    renderer, so it's exactly what one-click upgrades will later compare."""
    try:
        return subprocess.run(  # nosec B603  # fixed script from the image, fixed arguments
            [
                "bash",
                str(MANAGED_DB_SCRIPT),
                "new",
                "web=openhangar-web",
                "name=openhangar",
                "env=OPENHANGAR",
                "data=./openhangar/data/postgres",
                "backups=./openhangar/data/backups",
                "networks=backend",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise InstallError(f"Could not write the database file: {exc}") from exc


def new_secrets() -> dict[str, str]:
    """Distinct random values; hex, so they need no quoting in .env nor
    escaping in the database URL."""
    return {
        "OPENHANGAR_POSTGRES_PASSWORD": secrets.token_hex(24),
        "OPENHANGAR_SECRET_KEY": secrets.token_hex(32),
        "OPENHANGAR_SETUP_TOKEN": secrets.token_hex(16),
    }


def env_text(settings: Settings, values: dict[str, str], recipient: str) -> str:
    """The new install's .env: only what this mode uses, every value filled."""
    lines = [
        "# Written by the OpenHangar installer. Settings for docker-compose.yml;",
        "# every variable is described in docs/configuration.md.",
        "#",
        "# Keep this file private: it holds the database password and the",
        "# session key.",
        "",
        "OPENHANGAR_IMAGE=ghcr.io/e2jk/openhangar:latest",
        "",
        "# Database",
        "OPENHANGAR_POSTGRES_HOSTNAME=openhangar-db",
        "OPENHANGAR_POSTGRES_DB=openhangar",
        "OPENHANGAR_POSTGRES_USER=openhangar",
        f"OPENHANGAR_POSTGRES_PASSWORD={values['OPENHANGAR_POSTGRES_PASSWORD']}",
        "",
        "# Web app",
        f"OPENHANGAR_SECRET_KEY={values['OPENHANGAR_SECRET_KEY']}",
        "# The setup page only opens with this token (/setup?token=…), so nobody",
        "# else can claim the new instance first. Unused once it's set up.",
        f"OPENHANGAR_SETUP_TOKEN={values['OPENHANGAR_SETUP_TOKEN']}",
        "",
        "# Backups are encrypted to this age public key; its private key is",
        "# kept off this server (Configuration → Backup explains restores).",
        f"OPENHANGAR_BACKUP_RECIPIENT={recipient}",
    ]
    if settings.mode == "traefik":
        lines += [
            "",
            "# Public site (Traefik, HTTPS from Let's Encrypt)",
            f"OPENHANGAR_HOSTNAME={settings.hostname}",
            f"TRAEFIK_ACME_EMAIL={settings.acme_email}",
            "# The host's docker group, so the socket proxy can read the socket.",
            f"SOCKET_PROXY_DOCKER_GID={settings.docker_gid}",
        ]
    else:
        trusted = ["localhost", "127.0.0.1", *settings.lan_hosts]
        lines += [
            "",
            "# Local install, plain HTTP (no proxy)",
            f"OPENHANGAR_BIND_ADDRESS={settings.bind_address}",
            f"OPENHANGAR_PORT={settings.port}",
            f"OPENHANGAR_TRUSTED_HOSTS={','.join(dict.fromkeys(trusted))}",
        ]
        if not is_loopback(settings.bind_address):
            lines += [
                "# Reached over plain HTTP from other machines: browsers only send",
                "# a Secure cookie over HTTPS (or to localhost), so sign-in needs",
                "# this. Put a TLS proxy in front before exposing it further.",
                "OPENHANGAR_SESSION_COOKIE_SECURE=false",
            ]
    return "\n".join(lines) + "\n"


def setup_url(settings: Settings, token: str) -> str:
    if settings.mode == "traefik":
        return f"https://{settings.hostname}/setup?token={token}"
    if is_loopback(settings.bind_address):
        host = "127.0.0.1"
    elif settings.lan_hosts:
        host = settings.lan_hosts[0]
    else:
        host = settings.bind_address
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{settings.port}/setup?token={token}"


def _write(path: Path, text: str, written: list[Path], private: bool = False) -> None:
    """Write ``path`` atomically (a temporary file renamed over it).

    A private file (.env, with the secrets) is readable by its owner only.
    The others get the usual permissions of a new file (the umask), as a
    copy with `cp` would: Traefik reads dynamic.yml from inside its container.
    """
    tmp = path.with_name(f".{path.name}.tmp")
    if private:
        fh = os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w")
    else:
        fh = tmp.open("x")
    with fh:
        fh.write(text)
    os.replace(tmp, path)
    written.append(path)


def _undo(directory: Path, written: list[Path], made_dirs: list[Path]) -> None:
    for path in reversed(written):
        path.unlink(missing_ok=True)
    for folder in reversed(made_dirs):
        # Not empty: something else is in it, leave it.
        with contextlib.suppress(OSError):
            folder.rmdir()
    for tmp in directory.rglob(".*.tmp"):
        tmp.unlink(missing_ok=True)


def install(directory: Path, settings: Settings) -> Result:
    """Write a new install into ``directory``: everything, or nothing."""
    found = existing_install(directory)
    if found:
        raise InstallError(
            f"{directory} already holds an install ({', '.join(found)}). The "
            "installer only sets up new ones and changes nothing here; "
            "`doctor` checks an existing install."
        )
    compose_source = SOURCES_DIR / (
        "docker-compose.yml"
        if settings.mode == "traefik"
        else "docker-compose.local.yml"
    )
    try:
        compose = compose_source.read_text()
        dynamic = (
            (SOURCES_DIR / "traefik" / "dynamic.yml").read_text()
            if settings.mode == "traefik"
            else None
        )
    except OSError as exc:
        raise InstallError(f"This image lacks the installer's files: {exc}") from exc

    if settings.backup_recipient:
        recipient, identity = settings.backup_recipient, None
    else:
        recipient, identity = generate_age_keypair()
    values = new_secrets()
    database = managed_database_file()

    written: list[Path] = []
    made_dirs: list[Path] = []
    try:
        folders = [("openhangar",), ("openhangar", "data")]
        folders += [("openhangar", "data", name) for name in DATA_FOLDERS]
        folders.append(("openhangar-managed",))
        if dynamic is not None:
            folders.append(("traefik",))
        for parts in folders:
            folder = directory.joinpath(*parts)
            folder.mkdir()
            made_dirs.append(folder)
        _write(directory / "openhangar-managed" / "openhangar.yml", database, written)
        if dynamic is not None:
            # Written before the first `docker compose up`: a bind mount of a
            # missing file makes Docker create a directory in its place.
            _write(directory / "traefik" / "dynamic.yml", dynamic, written)
        _write(directory / "docker-compose.yml", compose, written)
        _write(
            directory / ".env",
            env_text(settings, values, recipient),
            written,
            private=True,
        )
    except OSError as exc:
        _undo(directory, written, made_dirs)
        raise InstallError(
            f"Could not write the install into {directory}: {exc}"
        ) from exc

    return Result(
        setup_url=setup_url(settings, values["OPENHANGAR_SETUP_TOKEN"]),
        backup_identity=identity,
        backup_recipient=recipient,
        written=written,
    )
