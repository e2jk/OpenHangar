"""After a PostgreSQL major upgrade: deleting the old database (#845).

The upgrade service (docker/pg-upgrade) leaves postgres-upgrade.json in the
backups folder: the old database stays next to the new one, so the upgrade
can be undone. The instance admin is told about it (the navigation bell,
the Configuration page) and, once the upgraded database is known to work
and a backup of it has succeeded, confirms its deletion. With one-click
upgrades set up, that request goes to the host through the upgrade folder
(docker/upgrade.sh deletes the folder, the host working its path out by
itself); otherwise the page shows the command to run, and the note is
dismissed by hand.
"""

import contextlib
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime

from models import BackupRecord  # pyright: ignore[reportMissingImports]

NOTE_NAME = "postgres-upgrade.json"
# The request the host-side upgrade script acts on (docker/upgrade.sh): its
# name says everything; its content, written by the container, is ignored.
CLEANUP_REQUEST = "cleanup-postgres"


@dataclass(frozen=True)
class UpgradeNote:
    old_major: int
    new_major: int
    upgraded_at: datetime
    old_size_mb: int


def read_note(backup_folder: str) -> UpgradeNote | None:
    """The upgrade note, or None (no upgrade, already cleaned up, or a file
    that doesn't read as one)."""
    path = os.path.join(backup_folder, NOTE_NAME)
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        return UpgradeNote(
            old_major=int(raw["old_major"]),
            new_major=int(raw["new_major"]),
            upgraded_at=datetime.fromisoformat(str(raw["upgraded_at"])),
            old_size_mb=int(raw["old_size_mb"]),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def note_exists(backup_folder: str) -> bool:
    """Cheap enough for every page an admin opens: one stat."""
    return os.path.isfile(os.path.join(backup_folder, NOTE_NAME))


def backed_up_since(note: UpgradeNote) -> bool:
    """A backup succeeded after the upgrade: the upgraded data is saved."""
    since = note.upgraded_at
    if since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    return (
        BackupRecord.query.filter(
            BackupRecord.status == "ok", BackupRecord.created_at > since
        ).first()
        is not None
    )


def dismiss(backup_folder: str) -> None:
    """Forget the note (the old database was deleted by hand)."""
    with contextlib.suppress(FileNotFoundError):  # already gone: nothing to do
        os.remove(os.path.join(backup_folder, NOTE_NAME))


def request_cleanup(upgrade_dir: str) -> None:
    """Ask the host to delete the old database: an empty, fixed-name file in
    the upgrade folder, written under another name and renamed into place."""
    tmp = os.path.join(upgrade_dir, f".{CLEANUP_REQUEST}.tmp")
    with open(tmp, "w", encoding="utf-8"):
        pass
    os.replace(tmp, os.path.join(upgrade_dir, CLEANUP_REQUEST))


def cleanup_requested(upgrade_dir: str) -> bool:
    return os.path.exists(os.path.join(upgrade_dir, CLEANUP_REQUEST))
