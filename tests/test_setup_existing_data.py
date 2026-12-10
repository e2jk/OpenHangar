"""First-run setup stays closed while the data folders already hold this
instance's uploads or backups: an empty database there is most likely a
database upgrade that started afresh (#845), not a new install."""

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _guard_on(monkeypatch):
    """The suite opens the setup with data (tests/conftest.py); not here."""
    monkeypatch.delenv("OPENHANGAR_ALLOW_SETUP_WITH_DATA", raising=False)


@pytest.fixture
def backups(app, tmp_path):
    """Empty uploads and backups folders of this test's own, whatever the
    rest of the suite leaves in the shared temporary directory."""
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    app.config["UPLOAD_FOLDER"] = str(uploads)
    folder = tmp_path / "backups"
    folder.mkdir()
    app.config["BACKUP_FOLDER"] = str(folder)
    return folder


def test_a_new_install_gets_the_setup(app, client, backups):
    assert client.get("/setup").status_code == 200


def test_uploads_without_a_database_close_the_setup(app, client, backups):
    photo = Path(app.config["UPLOAD_FOLDER"]) / "aircraft" / "photo.jpg"
    photo.parent.mkdir(parents=True)
    photo.write_bytes(b"jpeg")
    response = client.get("/setup")
    assert response.status_code == 409
    assert "The database is empty, but this instance has data" in response.text
    assert "OPENHANGAR_ALLOW_SETUP_WITH_DATA" in response.text


def test_a_backup_without_a_database_closes_it_too(client, backups):
    (backups / "openhangar_backup_20261210T055000Z_ab12cd_3.91.0.zip.age").write_bytes(
        b"age"
    )
    (backups / "notes.txt").write_text("not a backup")
    assert client.get("/setup").status_code == 409


def test_allowed_on_purpose(client, backups, monkeypatch):
    (backups / "openhangar_backup_x.zip.age").write_bytes(b"age")
    monkeypatch.setenv("OPENHANGAR_ALLOW_SETUP_WITH_DATA", "true")
    assert client.get("/setup").status_code == 200
