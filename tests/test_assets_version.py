"""Each page and response says which version of the static files it was
made with, so a tab opened before an upgrade loads its next page in full
(assets_version.js). That version is opaque: a short hash of the release
version and a random value of this instance, kept in the database."""

import init  # pyright: ignore[reportMissingImports]
from models import AppSetting, db  # pyright: ignore[reportMissingImports]
from sqlalchemy.exc import OperationalError


def _fresh(app):
    app.config["OH_ASSETS_VERSION"] = None


def test_pages_and_responses_carry_the_same_short_token(app, client):
    page = client.get("/login", follow_redirects=True)
    token = page.headers["X-OpenHangar-Assets"]
    assert len(token) == init.ASSETS_TOKEN_LENGTH
    assert f'<meta name="oh-assets" content="{token}">' in page.text
    assert f"css/base.css?v={token}" in page.text
    assert "js/assets_version.js" in page.text
    assert client.get("/health").headers["X-OpenHangar-Assets"] == token


def test_the_token_follows_the_version_with_the_instance_salt(app, monkeypatch):
    with app.app_context():
        _fresh(app)
        monkeypatch.setenv("OPENHANGAR_VERSION", "9.9.9")
        first = init.assets_token(app)
        salt = db.session.get(AppSetting, init._ASSETS_SALT_KEY).value
        assert len(salt) == 32
        _fresh(app)  # a restart: same salt, same version, same token
        assert init.assets_token(app) == first
        _fresh(app)  # an upgrade: a new token
        monkeypatch.setenv("OPENHANGAR_VERSION", "9.9.10")
        assert init.assets_token(app) != first


def test_a_salt_another_worker_made_first_is_used(app, monkeypatch):
    with app.app_context():
        db.session.add(AppSetting(key=init._ASSETS_SALT_KEY, value="theirs"))
        db.session.commit()
        real_get = db.session.get
        calls = []

        def first_miss(model, key):
            calls.append(key)
            return None if len(calls) == 1 else real_get(model, key)

        monkeypatch.setattr(db.session, "get", first_miss)
        # This worker didn't see it, tries to add its own and loses the race.
        assert init._instance_salt() == "theirs"


def test_without_the_database_the_token_is_not_kept(app, monkeypatch):
    with app.app_context():
        _fresh(app)

        def unavailable(*_args, **_kwargs):
            raise OperationalError("SELECT", {}, Exception("down"))

        monkeypatch.setattr(db.session, "get", unavailable)
        assert len(init.assets_token(app)) == init.ASSETS_TOKEN_LENGTH
        assert not app.config["OH_ASSETS_VERSION"]  # tried again next time


def test_the_service_worker_cache_name_is_the_token(app, client, monkeypatch):
    monkeypatch.setenv("OPENHANGAR_VERSION", "9.9.9")
    with app.app_context():
        _fresh(app)
        token = init.assets_token(app)
    body = client.get("/sw.js").get_data(as_text=True)
    assert f"'openhangar-{token}'" in body
    assert "9.9.9" not in body
