"""Command line of the installer: ``init`` (new install) and ``doctor``
(check an existing one). Run from the image, in the folder to install into:

    docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD:/install" \\
      -e DOCKER_GID="$(stat -c %g /var/run/docker.sock)" \\
      ghcr.io/e2jk/openhangar:latest init

Every question has a flag, so an agent or a script can run it without a
terminal (``--yes`` then means: no prompts, fail on anything missing).
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import socket
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from installer import doctor, generate
from installer.generate import InstallError, Settings

DEFAULT_DIR = Path("/install")

T = TypeVar("T")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="openhangar",
        description="Set up a new OpenHangar install, or check an existing one.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser(
        "init",
        help="write a new install into an empty folder",
        description=(
            "Write docker-compose.yml, .env (fresh secrets), the database file "
            "and the data folders into an empty folder, then print the "
            "commands to start it. Refuses a folder that already holds an install."
        ),
    )
    init.add_argument(
        "--dir",
        type=Path,
        default=DEFAULT_DIR,
        help="folder to install into (default: /install, the mounted folder)",
    )
    init.add_argument(
        "--mode",
        choices=generate.MODES,
        help="traefik: public site with HTTPS; local: plain HTTP on this machine or your network",
    )
    init.add_argument(
        "--hostname", help="traefik: the site's name, such as hangar.example.org"
    )
    init.add_argument(
        "--acme-email", help="traefik: email for Let's Encrypt's certificate notices"
    )
    init.add_argument(
        "--bind",
        dest="bind_address",
        help="local: address to listen on (default 127.0.0.1, this machine only)",
    )
    init.add_argument("--port", help="local: port (default 5000)")
    init.add_argument(
        "--lan-host",
        action="append",
        default=[],
        help="local: a name or address the instance is reached at on your network (repeatable)",
    )
    init.add_argument(
        "--backup-recipient",
        help="your own age public key for backups, instead of generating a key pair",
    )
    init.add_argument(
        "--yes",
        action="store_true",
        help="no questions: take the flags and defaults, fail on anything missing",
    )

    init.add_argument(
        "--no-print-secrets",
        action="store_true",
        help="omit the private setup link from output; requires --backup-recipient",
    )

    check = sub.add_parser(
        "doctor",
        help="check an existing install (changes nothing)",
        description="Check an install's folder against the reference setup. Read-only.",
    )
    check.add_argument(
        "--dir",
        type=Path,
        default=DEFAULT_DIR,
        help="the install's folder (default: /install)",
    )
    return parser


def _docker_gid() -> int | None:
    raw = os.environ.get("DOCKER_GID", "").strip()
    return int(raw) if raw.isdigit() else None


class _Asker:
    """Asks for what the flags didn't say, or refuses to when it can't."""

    def __init__(self, interactive: bool, read: Callable[[str], str] = input) -> None:
        self.interactive = interactive
        self.read = read

    def ask(
        self,
        flag: str,
        question: str,
        check: Callable[[str], T],
        default: str | None = None,
    ) -> T:
        if not self.interactive:
            if default is None:
                raise InstallError(
                    f"{flag} is required without a terminal (or with --yes)."
                )
            return check(default)
        while True:
            suffix = f" [{default}]" if default else ""
            answer = self.read(f"{question}{suffix}: ").strip() or (default or "")
            try:
                return check(answer)
            except InstallError as exc:
                print(f"  {exc}")


def _choose_mode(value: str) -> str:
    value = value.strip().lower()
    aliases = {"1": "traefik", "2": "local", "public": "traefik", "lan": "local"}
    value = aliases.get(value, value)
    if value not in generate.MODES:
        raise InstallError("Answer traefik (1) or local (2).")
    return value


def _settings(args: argparse.Namespace, asker: _Asker) -> Settings:
    if args.mode:
        mode = args.mode
    else:
        if asker.interactive:
            print("How will this instance be reached?")
            print(
                "  1. traefik: a public site with its own name and HTTPS (Let's Encrypt)"
            )
            print("  2. local:   plain HTTP, on this machine or your local network")
        mode = asker.ask("--mode", "Choice", _choose_mode)
    settings = Settings(mode=mode)

    if mode == "traefik":
        settings.hostname = (
            generate.check_hostname(args.hostname)
            if args.hostname
            else asker.ask(
                "--hostname",
                "Site name (such as hangar.example.org)",
                generate.check_hostname,
            )
        )
        settings.acme_email = (
            generate.check_email(args.acme_email)
            if args.acme_email
            else asker.ask(
                "--acme-email",
                "Email for Let's Encrypt's notices",
                generate.check_email,
            )
        )
        settings.docker_gid = _docker_gid()
        if settings.docker_gid is None:
            raise InstallError(
                "The Docker socket's group is needed for Traefik. Run the installer with "
                '-e DOCKER_GID="$(stat -c %g /var/run/docker.sock)".'
            )
    else:
        settings.bind_address = (
            generate.check_bind_address(args.bind_address)
            if args.bind_address
            else asker.ask(
                "--bind",
                "Listen on (127.0.0.1 = this machine only, or this machine's network address)",
                generate.check_bind_address,
                "127.0.0.1",
            )
        )
        settings.port = (
            generate.check_port(args.port)
            if args.port
            else asker.ask("--port", "Port", generate.check_port, "5000")
        )
        lan_hosts = [generate.check_lan_host(h) for h in args.lan_host]
        if not generate.is_loopback(settings.bind_address):
            if not ipaddress.ip_address(settings.bind_address).is_unspecified:
                lan_hosts.insert(0, settings.bind_address)
            if not lan_hosts:
                lan_hosts.append(
                    asker.ask(
                        "--lan-host",
                        "Name or address other machines will use to reach it",
                        generate.check_lan_host,
                    )
                )
        settings.lan_hosts = list(dict.fromkeys(lan_hosts))

    if args.backup_recipient:
        settings.backup_recipient = generate.check_recipient(args.backup_recipient)
    return settings


def _dns_preflight(hostname: str) -> list[str]:
    """Notes about the site name's DNS. Never blocking: DNS may simply not be
    there yet, and the installer can't see this server's public address."""
    try:
        infos = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
    except OSError:
        return [
            (
                f"{hostname} doesn't resolve yet. Point it at this server (an A or AAAA "
                "record) before the first start, or Let's Encrypt can't issue the certificate."
            )
        ]
    addresses = sorted({str(info[4][0]) for info in infos})
    notes = [
        f"{hostname} resolves to {', '.join(addresses)}: check that's this server."
    ]
    if all(not ipaddress.ip_address(a).is_global for a in addresses):
        notes.append(
            "Those addresses aren't public: Let's Encrypt must reach this server on ports "
            "80 and 443 from the internet."
        )
    return notes


def _confirm_identity(identity: str, asker: _Asker) -> None:
    print()
    print("=" * 72)
    print("Backup key. Backups are encrypted to its public half; this private")
    print("half is the only way to restore them. It is shown now and never again,")
    print("and it is NOT saved on this server: keep it in your password manager,")
    print("or anywhere off this machine.")
    print()
    print(f"    {identity}")
    print("=" * 72)
    if asker.interactive:
        while (
            asker.read("Type 'saved' once it's stored off this server: ")
            .strip()
            .lower()
            != "saved"
        ):
            pass


def _init(args: argparse.Namespace, read: Callable[[str], str]) -> int:
    interactive = not args.yes and sys.stdin.isatty()
    asker = _Asker(interactive, read)
    directory: Path = args.dir
    if not directory.is_dir():
        raise InstallError(
            f'{directory} is not a folder. Mount the install folder: -v "$PWD:/install"'
        )
    found = generate.existing_install(directory)
    if found:
        raise InstallError(
            f"This folder already holds an install ({', '.join(found)}). The installer "
            "only sets up new ones and changed nothing. To check this one: run the same "
            "command with `doctor` instead of `init`."
        )
    if args.no_print_secrets and not args.backup_recipient:
        raise InstallError(
            "--no-print-secrets requires --backup-recipient with the user's age public key. "
            "To generate a backup key instead, run in the user's private terminal."
        )
    if not interactive:
        if not args.mode:
            raise InstallError(
                "Pass --mode local or --mode traefik with --yes for unattended setup. "
                "Traefik also needs --hostname, --acme-email and DOCKER_GID. "
                "See init --help."
            )
        if args.mode == "traefik" and not (
            args.hostname and args.acme_email and _docker_gid() is not None
        ):
            raise InstallError(
                "Unattended Traefik setup requires --hostname, --acme-email and "
                'a numeric DOCKER_GID (Docker: -e DOCKER_GID="$(stat -Lc %g '
                '/var/run/docker.sock)"). Pass all three with --yes.'
            )

    settings = _settings(args, asker)
    if settings.mode == "traefik":
        for note in _dns_preflight(settings.hostname):
            print(f"Note: {note}")

    result = generate.install(directory, settings)
    print()
    print(
        "Written: "
        + ", ".join(str(p.relative_to(directory)) for p in result.written)
        + ", openhangar/data/"
    )
    if result.backup_identity:
        try:
            _confirm_identity(result.backup_identity, asker)
        except (KeyboardInterrupt, EOFError):
            print(
                "\nStopped. The install is written; the backup key above is stored nowhere else.",
                file=sys.stderr,
            )
            return 130

    print()
    print("Next, in this folder:")
    print("    docker compose up -d")
    print("Then wait until openhangar-web is healthy (docker compose ps), and open:")
    if args.no_print_secrets:
        print(
            "    Open the site's /setup?token=<token> using OPENHANGAR_SETUP_TOKEN "
            "from .env. Read it privately on the host."
        )
    else:
        print(f"    {result.setup_url}")
    if settings.mode == "traefik":
        print(
            "The first HTTPS request can take a minute: Let's Encrypt issues the certificate then."
        )
    print(
        "The link holds the setup token: only someone with it can create the first account."
    )
    return 0


def _doctor(args: argparse.Namespace) -> int:
    directory: Path = args.dir
    findings = doctor.check(directory, _docker_gid())
    if not findings:
        print(f"No problem found in {directory}.")
        return 0
    for finding in findings:
        print(f"{finding.level.upper()}: {finding.message}")
    problems = sum(f.level == doctor.PROBLEM for f in findings)
    print()
    print(
        f"{problems} problem(s), {len(findings) - problems} warning(s). Nothing was changed."
    )
    return 1 if problems else 0


def main(argv: list[str] | None = None, read: Callable[[str], str] = input) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "init":
            return _init(args, read)
        return _doctor(args)
    except InstallError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        print("\nStopped: nothing was written.", file=sys.stderr)
        return 130
