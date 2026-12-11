"""``doctor``: check an existing install's folder against the reference setup.

Read-only by design: it lists what it finds and changes nothing, whether the
install was written by ``init`` or by hand. Fixing a finding stays manual, and
each one says where to look.
"""

from __future__ import annotations

import re
import stat
from dataclasses import dataclass
from pathlib import Path

PROBLEM = "problem"
WARNING = "warning"

# Placeholder values from the samples (.env.example, the Raspberry Pi files).
_PLACEHOLDER = re.compile(
    r"change[-_]?me|change[-_]this|replace[-_]?this", re.IGNORECASE
)
_REFERENCE = re.compile(r"\$\{([A-Z][A-Z0-9_]*)")
_INCLUDE = re.compile(r"^\s*-\s*(openhangar-managed/[\w.-]+\.ya?ml)\s*$", re.MULTILINE)
_SHORT_BIND = re.compile(r"^\s*-\s*['\"]?(\./[^:'\"]+):", re.MULTILINE)

# Read by Compose for the database or the proxy, or by the launcher and
# upgrade script on the host, not by the web container: no need to be passed.
_HOST_SIDE_PREFIXES = ("TRAEFIK_", "SOCKET_PROXY_", "COMPOSE_")
_HOST_SIDE = {"OPENHANGAR_IMAGE"}


@dataclass
class Finding:
    level: str
    message: str


def read_env(path: Path) -> dict[str, str]:
    """KEY=value lines of a .env file, as Compose reads them (comments and
    blank lines skipped, surrounding quotes dropped)."""
    values: dict[str, str] = {}
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key] = value
    return values


def _without_comments(text: str) -> str:
    """Whole-line YAML comments dropped: the samples are full of commented-out
    settings, which Compose ignores and so must this check."""
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


def _compose_texts(directory: Path, main: Path) -> str:
    """The compose file and the files it includes (one level, as ours do),
    without comments."""
    text = _without_comments(main.read_text())
    for name in _INCLUDE.findall(text):
        path = directory / name
        if path.is_file():
            text += "\n" + _without_comments(path.read_text())
    return text


def check(directory: Path, docker_gid: int | None = None) -> list[Finding]:
    findings: list[Finding] = []
    main = next(
        (
            directory / n
            for n in ("docker-compose.yml", "compose.yml")
            if (directory / n).is_file()
        ),
        None,
    )
    if main is None:
        return [Finding(PROBLEM, f"No docker-compose.yml in {directory}.")]
    env_path = directory / ".env"
    if not env_path.is_file():
        return [Finding(PROBLEM, f"No .env next to {main.name}.")]

    compose = _compose_texts(directory, main)
    env = read_env(env_path)
    referenced = set(_REFERENCE.findall(compose))
    traefik = "traefik:" in compose and "certificatesresolvers" in compose

    # Included files that are missing.
    for name in _INCLUDE.findall(compose):
        if not (directory / name).is_file():
            findings.append(
                Finding(
                    PROBLEM,
                    f"{main.name} includes {name}, which is missing. See "
                    "'The managed database' in docs/self-hosting.md.",
                )
            )

    # .env readable by others.
    mode = env_path.stat().st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        findings.append(
            Finding(
                WARNING,
                ".env can be read by other users of this machine; it holds "
                "secrets. Fix: chmod 600 .env",
            )
        )

    # Secrets: missing, placeholders, too short.
    for key in ("OPENHANGAR_POSTGRES_PASSWORD", "OPENHANGAR_SECRET_KEY"):
        if key not in referenced:
            continue
        value = env.get(key, "")
        if not value and f"{key}_FILE" in compose:
            continue  # read from a secret file instead
        if not value:
            findings.append(
                Finding(
                    PROBLEM,
                    f"{key} is empty in .env. Generate one: openssl rand -hex 32",
                )
            )
        elif _PLACEHOLDER.search(value):
            findings.append(
                Finding(
                    PROBLEM,
                    f"{key} is still the sample's placeholder. Generate one: openssl rand -hex 32"
                    + (
                        " (before the database's first start: it only takes it then)"
                        if key == "OPENHANGAR_POSTGRES_PASSWORD"
                        else ""
                    ),
                )
            )
        elif key == "OPENHANGAR_SECRET_KEY" and len(value) < 32:
            findings.append(Finding(PROBLEM, f"{key} is shorter than 32 characters."))
    for key, value in env.items():
        if (
            key not in ("OPENHANGAR_POSTGRES_PASSWORD", "OPENHANGAR_SECRET_KEY")
            and value
            and _PLACEHOLDER.search(value)
        ):
            findings.append(
                Finding(WARNING, f"{key} still looks like a sample placeholder.")
            )

    # Set in .env but never passed on: Compose only substitutes .env into the
    # compose file, it doesn't hand variables to containers by itself.
    for key in sorted(env):
        if not env[key] or key in referenced or key in _HOST_SIDE:
            continue
        if key.startswith(_HOST_SIDE_PREFIXES) or not key.startswith("OPENHANGAR_"):
            continue
        findings.append(
            Finding(
                PROBLEM if key == "OPENHANGAR_SETUP_TOKEN" else WARNING,
                f"{key} is set in .env but {main.name} never uses it, so the app doesn't "
                f"see it. Add `- {key}=${{{key}}}` to the web service's environment.",
            )
        )

    # Setup gate on a public site.
    if traefik and not env.get("OPENHANGAR_SETUP_TOKEN"):
        findings.append(
            Finding(
                WARNING,
                "No OPENHANGAR_SETUP_TOKEN: until the instance is set up, the "
                "first visitor can claim it. Set one (openssl rand -hex 16) and pass it "
                "to the web service, or finish the setup at once.",
            )
        )

    # Backups.
    if not env.get("OPENHANGAR_BACKUP_RECIPIENT") and not env.get(
        "OPENHANGAR_BACKUP_ENCRYPTION_KEY"
    ):
        findings.append(
            Finding(
                WARNING,
                "No backup key in .env (OPENHANGAR_BACKUP_RECIPIENT): backups are "
                "unencrypted unless a public key is saved in Configuration → Backup.",
            )
        )

    # Mounted files and folders.
    for source in sorted(set(_SHORT_BIND.findall(compose))):
        path = directory / source
        if source.endswith((".yml", ".yaml", ".conf", ".json", ".txt")):
            if path.is_dir():
                findings.append(
                    Finding(
                        PROBLEM,
                        f"{source} is a folder, not a file: Docker created it "
                        "because the file was missing at the first start. Remove the "
                        "folder and put the file there.",
                    )
                )
            elif (
                not path.exists() and "rclone" not in source and "secrets" not in source
            ):
                findings.append(
                    Finding(
                        PROBLEM,
                        f"{source} is missing: Docker will create a folder in its "
                        "place at the next start.",
                    )
                )
    if "openhangar-setup" not in compose:
        for name in ("uploads", "backups", "logs"):
            path = directory / "openhangar" / "data" / name
            if path.is_dir() and path.stat().st_uid != 1000:
                findings.append(
                    Finding(
                        PROBLEM,
                        f"openhangar/data/{name} isn't owned by uid 1000, the "
                        f"app's user. Fix: sudo chown 1000:1000 openhangar/data/{name}",
                    )
                )

    # Socket proxy group.
    if "socket-proxy" in compose and "SOCKET_PROXY_DOCKER_GID" in referenced:
        configured = env.get("SOCKET_PROXY_DOCKER_GID", "")
        if not configured.isdigit():
            findings.append(
                Finding(
                    PROBLEM,
                    "SOCKET_PROXY_DOCKER_GID isn't set. Find it with: "
                    "stat -c %g /var/run/docker.sock",
                )
            )
        elif docker_gid is not None and int(configured) != docker_gid:
            findings.append(
                Finding(
                    PROBLEM,
                    f"SOCKET_PROXY_DOCKER_GID is {configured}, but the Docker "
                    f"socket's group is {docker_gid}: Traefik won't see any container.",
                )
            )

    # Image.
    image = env.get("OPENHANGAR_IMAGE", "")
    if image and not image.startswith("ghcr.io/e2jk/openhangar"):
        findings.append(
            Finding(
                WARNING,
                f"OPENHANGAR_IMAGE is {image}: one-click upgrades verify only "
                "OpenHangar's own signed image.",
            )
        )

    return findings
