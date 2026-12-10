"""After a PostgreSQL upgrade (#845): the instance admin is told the old
database is kept, and deletes it once a backup of the upgraded one has
succeeded: through the host (one-click upgrade folder) or by hand."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from models import BackupRecord, db  # pyright: ignore[reportMissingImports]
from services import postgres_upgrade as pgu  # pyright: ignore[reportMissingImports]

from tests.test_instance_admin import _login, _make_user

UPGRADED = datetime(2026, 12, 21, 6, 0, tzinfo=UTC)


@pytest.fixture
def folders(app, tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    backups.mkdir()
    upgrade = tmp_path / "upgrade"
    upgrade.mkdir()
    app.config["BACKUP_FOLDER"] = str(backups)
    monkeypatch.setenv("OPENHANGAR_UPGRADE_DIR", str(upgrade))
    return backups, upgrade


def _note(backups: Path) -> None:
    (backups / pgu.NOTE_NAME).write_text(
        json.dumps(
            {
                "old_major": 18,
                "new_major": 19,
                "upgraded_at": "2026-12-21T06:00:00Z",
                "old_size_mb": 74,
                "old_folder": "18",
            }
        )
    )


def _backup(app, when):
    with app.app_context():
        db.session.add(
            BackupRecord(filename="b.zip.age", path="/x", status="ok", created_at=when)
        )
        db.session.commit()


def _admin(app, client):
    uid, _tid = _make_user(app, email="ia@example.com", is_instance_admin=True)
    _login(client, uid)


def test_nothing_shown_without_an_upgrade(app, client, folders):
    _admin(app, client)
    page = client.get("/config/").text
    assert "postgres-cleanup" not in page
    assert "The old database can be deleted" not in page


def test_told_and_asked_to_back_up_first(app, client, folders):
    backups, upgrade = folders
    _note(backups)
    _admin(app, client)
    page = client.get("/config/").text
    assert "PostgreSQL was upgraded from 18 to 19" in page
    assert "The old database can be deleted" in page  # the bell
    assert "First make a backup of the upgraded database" in page
    # A backup from before the upgrade doesn't count.
    _backup(app, UPGRADED - timedelta(hours=1))
    response = client.post("/config/postgres-cleanup", data={"confirm": "1"})
    assert response.status_code == 302
    assert not (upgrade / pgu.CLEANUP_REQUEST).exists()


def test_the_host_is_asked_once_confirmed_after_a_backup(app, client, folders):
    backups, upgrade = folders
    _note(backups)
    _admin(app, client)
    _backup(app, UPGRADED + timedelta(hours=1))
    client.post("/config/postgres-cleanup", data={})  # not confirmed
    assert not (upgrade / pgu.CLEANUP_REQUEST).exists()
    client.post("/config/postgres-cleanup", data={"confirm": "1"})
    assert (upgrade / pgu.CLEANUP_REQUEST).exists()
    # The launcher only wakes up for an upgrade: one is asked for too.
    assert (upgrade / "trigger").exists()
    (upgrade / pgu.CLEANUP_REQUEST).unlink()
    client.post("/config/postgres-cleanup", data={"confirm": "1"})  # one pending
    assert (upgrade / pgu.CLEANUP_REQUEST).exists()
    assert "Deletion requested" in client.get("/config/").text


def test_without_one_click_upgrades_the_command_and_a_dismiss(
    app, client, folders, monkeypatch
):
    backups, _upgrade = folders
    monkeypatch.delenv("OPENHANGAR_UPGRADE_DIR")
    _note(backups)
    _admin(app, client)
    page = client.get("/config/").text
    assert "sudo rm -rf openhangar/data/postgres/18" in page
    _backup(app, UPGRADED + timedelta(hours=1))
    client.post("/config/postgres-cleanup", data={"confirm": "1"})  # nothing to ask
    client.post("/config/postgres-cleanup", data={"action": "dismiss"})
    assert not (backups / pgu.NOTE_NAME).exists()
    assert client.post("/config/postgres-cleanup", data={}).status_code == 302


def test_only_for_the_instance_admin(app, client, folders):
    backups, upgrade = folders
    _note(backups)
    uid, _tid = _make_user(app, email="owner@example.com", is_instance_admin=False)
    _login(client, uid)
    assert "The old database can be deleted" not in client.get("/config/").text
    assert client.post(
        "/config/postgres-cleanup", data={"confirm": "1"}
    ).status_code in (
        302,
        403,
    )
    assert not (upgrade / pgu.CLEANUP_REQUEST).exists()


def test_a_note_that_doesnt_read_is_ignored(tmp_path):
    (tmp_path / pgu.NOTE_NAME).write_text("{not json")
    assert pgu.read_note(str(tmp_path)) is None
    pgu.dismiss(str(tmp_path / "missing"))  # nothing there: no error


def test_a_timestamp_without_a_zone_reads_as_utc(app, tmp_path):
    (tmp_path / pgu.NOTE_NAME).write_text(
        '{"old_major": 18, "new_major": 19, "upgraded_at": "2026-12-21T06:00:00",'
        ' "old_size_mb": 1}'
    )
    note = pgu.read_note(str(tmp_path))
    _backup(app, UPGRADED + timedelta(minutes=5))
    with app.app_context():
        assert pgu.backed_up_since(note)
