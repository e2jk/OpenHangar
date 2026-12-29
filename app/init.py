import hashlib
import logging
import logging.handlers
import os
import secrets
import sqlite3
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any, BinaryIO, cast
from urllib.parse import urlparse

import click  # pyright: ignore[reportMissingImports]
from flask import (
    Flask,
    Response,
    g,
    has_request_context,
    render_template,
    request,
    send_from_directory,
    session,
)  # pyright: ignore[reportMissingImports]
from flask.typing import ResponseReturnValue  # pyright: ignore[reportMissingImports]
from flask_babel import Babel  # pyright: ignore[reportMissingImports]
from flask_babel import get_locale as _babel_get_locale
from flask_migrate import Migrate
from flask_wtf.csrf import CSRFError, CSRFProtect  # pyright: ignore[reportMissingImports]
from services.hangar_time import hangar_today
from sqlalchemy import event  # pyright: ignore[reportMissingImports]
from sqlalchemy.engine import Engine  # pyright: ignore[reportMissingImports]
from werkzeug.middleware.proxy_fix import (
    ProxyFix,  # pyright: ignore[reportMissingImports]
)
from werkzeug.wrappers import Response as WerkzeugResponse  # pyright: ignore[reportMissingImports]


def _env_or_file(name: str) -> str:
    """Read OPENHANGAR_<name> from the environment, or from the file named
    by OPENHANGAR_<name>_FILE if that's set instead (the Docker/Compose
    "secrets from files" pattern) — keeps the secret's value out of `docker
    inspect` and /proc/<pid>/environ. Plain env vars keep working
    unchanged; this is opt-in. Raises RuntimeError if both are set, or if
    the file is set but unreadable."""
    env_name = f"OPENHANGAR_{name}"
    file_env_name = f"{env_name}_FILE"
    env_val = os.environ.get(env_name)
    file_path = os.environ.get(file_env_name)
    if env_val and file_path:
        raise RuntimeError(
            f"Both {env_name} and {file_env_name} are set. Set only one."
        )
    if file_path:
        try:
            with open(file_path) as fh:
                return fh.read().strip()
        except OSError as exc:
            raise RuntimeError(
                f"{file_env_name} is set to {file_path!r} but the file could not be read: {exc}"
            ) from exc
    return env_val or ""


def _normalize_database_url(db_url: str) -> str:
    """Rewrite a plain postgresql:// (or explicit +psycopg2) URL to the
    psycopg 3 dialect, so existing deployments' OPENHANGAR_DATABASE_URL
    keeps working unchanged after the psycopg2-binary -> psycopg migration."""
    for prefix in ("postgresql://", "postgresql+psycopg2://"):
        if db_url.startswith(prefix):
            return "postgresql+psycopg://" + db_url[len(prefix) :]
    return db_url


# The languages users can choose. A catalog in translations/ that isn't listed
# here is a translation in progress (docs/dev-i18n.md, "Adding a new language").
SUPPORTED_LOCALES = ["en", "fr", "nl", "sv", "de", "es"]


# Authenticated responses that may be cached only with revalidation (private,
# no-cache). Everything else authenticated is no-store; see _security_headers.
def _newest_static_mtime(folder: str) -> int:
    """The newest modification time (in ms) of the app's own static files."""
    newest = 0.0
    for dirpath, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d != "vendor"]
        for name in files:
            newest = max(newest, os.path.getmtime(os.path.join(dirpath, name)))
    return int(newest * 1000)


_REVALIDATED_PRIVATE_ENDPOINTS = frozenset(
    {
        "aircraft.serve_photo",
        "aircraft.serve_photo_thumb",
        # A flight's track image: its ETag follows the image's bytes.
        "flights.flight_track_image",
        "flights.flight_track_gif",
    }
)

LOCALE_META = {
    "en": {"flag": "🇬🇧", "abbr": "EN", "native": "English", "english": "English"},
    "fr": {"flag": "🇫🇷", "abbr": "FR", "native": "Français", "english": "French"},
    "nl": {"flag": "🇳🇱", "abbr": "NL", "native": "Nederlands", "english": "Dutch"},
    "sv": {"flag": "🇸🇪", "abbr": "SV", "native": "Svenska", "english": "Swedish"},
    "de": {"flag": "🇩🇪", "abbr": "DE", "native": "Deutsch", "english": "German"},
    "es": {"flag": "🇪🇸", "abbr": "ES", "native": "Español", "english": "Spanish"},
}


# Marks a string for pybabel extraction without translating it here — the
# actual lookup happens later via gettext() at render time, once the real
# locale is known. A no-op at runtime, but its literal-string argument is
# what lets pybabel discover msgids that are only selected dynamically
# (e.g. picked out of _AVIATION_DAYS by date, below) instead of passed
# straight to gettext()/ngettext() as a literal.
def N_(s: str) -> str:
    return s


# EE-09: aviation history days — (month, day, msgid).  Add new entries here.
_AVIATION_DAYS: list[tuple[int, int, str]] = [
    (
        3,
        2,
        N_("First flight of Concorde — André Turcat at the controls, Toulouse (1969)"),
    ),
    (
        5,
        21,
        N_(
            "Charles Lindbergh lands at Le Bourget — first solo transatlantic flight (1927)"
        ),
    ),
    (
        7,
        25,
        N_(
            "Louis Blériot crosses the English Channel — first crossing by airplane (1909)"
        ),
    ),
    (
        11,
        21,
        N_(
            "Pilâtre de Rozier & d'Arlandes — first manned free balloon flight, Paris (1783)"
        ),
    ),
    (
        12,
        17,
        N_("First flight: 17 Dec 1903 — 12 seconds, 37 metres. (Wright Brothers)"),
    ),
]


def _aviation_day_msgid(month: int, day: int) -> str | None:
    for m, d, msgid in _AVIATION_DAYS:
        if m == month and d == day:
            return msgid
    return None


class _LazyNavValue:
    """A shared-template value worked out only when a template uses it,
    once (base.html only asks for some of them in some cases: e.g.
    has_passports after is_pilot is false). Behaves as its value does in a
    template: tested, printed, compared or used as a number."""

    __slots__ = ("_compute", "_value")
    _UNSET: Any = object()

    def __init__(self, compute: Callable[[], Any]) -> None:
        self._compute = compute
        self._value = self._UNSET

    @property
    def value(self) -> Any:
        if self._value is self._UNSET:
            self._value = self._compute()
        return self._value

    def __bool__(self) -> bool:
        return bool(self.value)

    def __str__(self) -> str:
        return str(self.value)

    def __int__(self) -> int:
        return int(self.value)

    def __index__(self) -> int:
        return int(self.value)

    def __eq__(self, other: object) -> bool:
        return bool(self.value == other)

    def __hash__(self) -> int:
        return hash(self.value)

    def __repr__(self) -> str:
        return repr(self.value)


def _compute_banners(uid: int | None) -> dict[str, Any]:
    """EE-09 aviation-day banner + EE-10 personal anniversary banner.

    Shared by the inject_globals context processor (baked into server-
    rendered HTML) and the /api/banners endpoint (polled client-side by
    pwa.js) so a page served stale from the SW's SWR cache, or an open tab
    that never re-navigates, still learns about today's banner — see
    pwa.js's banner-poll comment for why a baked-in-HTML-only banner isn't
    enough. pilot_anniversary_confetti is a genuine once-a-day flag (backed
    by a session key), not a per-caller one, so whichever of the two call
    sites hits this first on a given day is the one that gets confetti:True
    for that request.
    """

    # babel.cfg's extraction keywords list "_"/"ngettext" specifically (not
    # arbitrary aliases) -- importing these "as _gt"/"as _ngt" instead meant
    # pybabel silently never extracted any of these msgids, so they rendered
    # in English regardless of locale.
    from flask_babel import gettext as _
    from flask_babel import ngettext

    _today = hangar_today() if uid else datetime.now(UTC).date()
    _avi_msgid = _aviation_day_msgid(_today.month, _today.day)
    _aviation_banner = _(_avi_msgid) if _avi_msgid else None

    _pilot_anniversary: dict[str, Any] | None = None
    _pilot_anniversary_confetti = False
    if uid:
        from models import PilotProfile as _PP

        _pp = _PP.query.filter_by(user_id=uid).first()
        if _pp:
            for _ann_date, _ann_type in (
                (_pp.first_solo_date, "solo"),
                (_pp.ppl_issue_date, "ppl"),
            ):
                if _ann_date and (_ann_date.month, _ann_date.day) == (
                    _today.month,
                    _today.day,
                ):
                    _years = _today.year - _ann_date.year
                    if _ann_type == "solo":
                        _msg = (
                            ngettext(
                                "🎉 Today marks one year since your first solo flight!",
                                "🎉 Today marks %(n)s years since your first solo flight!",
                                _years,
                                n=_years,
                            )
                            if _years > 0
                            else _(
                                "🎉 Today is the anniversary of your first solo flight!"
                            )
                        )
                    else:
                        _msg = (
                            ngettext(
                                "🎉 Today marks one year since you earned your PPL!",
                                "🎉 Today marks %(n)s years since you earned your PPL!",
                                _years,
                                n=_years,
                            )
                            if _years > 0
                            else _("🎉 Today is the anniversary of your PPL!")
                        )
                    _pilot_anniversary = {
                        "type": _ann_type,
                        "years": _years,
                        "message": _msg,
                    }
                    _sess_key = f"anniversary_confetti_{_today.isoformat()}"
                    if not session.get(_sess_key):
                        session[_sess_key] = True
                        _pilot_anniversary_confetti = True
                    break

    return {
        "aviation_day_banner": _aviation_banner,
        "pilot_anniversary": _pilot_anniversary,
        "pilot_anniversary_confetti": _pilot_anniversary_confetti,
    }


@cache
def _static_folder_mtime_token(static_folder: str) -> str:
    latest = 0
    for root, _dirs, files in os.walk(static_folder):
        for name in files:
            try:
                mtime = int(os.path.getmtime(os.path.join(root, name)))
            except OSError:  # file removed while walking
                continue
            latest = max(latest, mtime)
    return str(latest)


def _static_cache_version(static_folder: str) -> str:
    """Cache-busting token appended to static URLs (?v=…).

    The release version when running a published image; otherwise the newest
    file mtime under the static folder — stable across gunicorn workers, and
    changes whenever an asset changes during development."""
    version = os.environ.get("OPENHANGAR_VERSION", "")
    if version and version != "development":
        return version
    return _static_folder_mtime_token(static_folder)


_ASSETS_SALT_KEY = "instance_assets_salt"
ASSETS_TOKEN_LENGTH = 8


def _instance_salt() -> str | None:
    """A random value of this instance, made once and kept in the database
    (every worker and every restart reads the same one). None when the
    database can't be read yet: before the migrations, or during an outage."""
    from models import AppSetting, db  # pyright: ignore[reportMissingImports]
    from sqlalchemy.exc import IntegrityError, SQLAlchemyError

    try:
        setting = db.session.get(AppSetting, _ASSETS_SALT_KEY)
        if setting is not None:
            return str(setting.value)
        db.session.add(AppSetting(key=_ASSETS_SALT_KEY, value=secrets.token_hex(16)))
        db.session.commit()
    except IntegrityError:  # another worker made it first: use theirs
        db.session.rollback()
    except SQLAlchemyError:
        db.session.rollback()
        return None
    setting = db.session.get(AppSetting, _ASSETS_SALT_KEY)
    return str(setting.value) if setting is not None else None


def assets_token(app: Flask) -> str:
    """The version of the static files as the outside sees it: a short hash
    of the release version (or, in development, the newest file's time) and
    this instance's salt, so it changes with every upgrade without telling
    which version runs here. Used in static URLs (?v=), on each page and
    response (assets_version.js) and in the service worker's cache name.
    Worked out on first use, once the database is there, then kept."""
    token = app.config.get("OH_ASSETS_VERSION")
    if token:
        return str(token)
    source = _static_cache_version(app.static_folder or "static")
    salt = _instance_salt()
    digest = hashlib.sha256(f"{salt or ''}:{source}".encode()).hexdigest()
    token = digest[:ASSETS_TOKEN_LENGTH]
    if salt is not None:
        app.config["OH_ASSETS_VERSION"] = token  # kept only once salted
    return token


@event.listens_for(Engine, "connect")
def _set_sqlite_fk_pragma(dbapi_connection: Any, _record: Any) -> None:
    if isinstance(dbapi_connection, sqlite3.Connection):
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()


def _fit_dump_to_server(
    sql_bytes: bytes, known_settings: set[str], server_major: int
) -> bytes:
    """A dump restores into the same PostgreSQL major version or a newer one.
    Into an older server (a backup taken after an upgrade, restored elsewhere)
    it usually works too, but a newer pg_dump opens with settings an older
    server doesn't know: those lines are left out, since they only tune the
    restoring session. Anything else the older server refuses still stops
    the restore (psql's ON_ERROR_STOP), with nothing restored."""
    import re

    match = re.search(
        rb"^-- Dumped from database version (\d+)", sql_bytes, re.MULTILINE
    )
    dumped_major = int(match.group(1)) if match else None
    if dumped_major is not None and dumped_major > server_major:
        print(
            f"WARNING: this backup comes from PostgreSQL {dumped_major}, and this "
            f"server runs PostgreSQL {server_major}: restoring into an older "
            "version is not guaranteed. If it fails, restore it on a server "
            f"with PostgreSQL {dumped_major} or newer."
        )

    def keep(line: re.Match[bytes]) -> bytes:
        name = line.group(1).decode("ascii", "replace")
        if name in known_settings:
            return line.group(0)
        print(f"Leaving out 'SET {name}': not a setting of this server.")
        return b""

    return re.sub(rb"^SET ([a-z_]+) = [^\n;]*;$", keep, sql_bytes, flags=re.MULTILINE)


def _drop_and_restore_schema(database_url: str, sql_bytes: bytes) -> None:
    """Drop the public schema and restore it from a pg_dump byte-string."""
    import subprocess  # nosec B404
    import tempfile

    from models import db  # pyright: ignore[reportMissingImports]
    from sqlalchemy import text  # pyright: ignore[reportMissingImports]
    from utils import libpq_target  # pyright: ignore[reportMissingImports]

    # Close the ORM session while its connection is still alive so Flask's
    # teardown has nothing left to rollback after we terminate other backends.
    db.session.remove()

    with db.engine.connect() as conn:
        # A non-superuser can terminate backends of its own role. Leave
        # unrelated sessions alone, and bound the wait for any lock they hold.
        conn.execute(text("SET LOCAL lock_timeout = '10s'"))
        conn.execute(
            text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                " WHERE datname = current_database() AND usename = current_user"
                " AND pid != pg_backend_pid()"
            )
        )
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
        conn.commit()
        known_settings = {
            str(row[0]) for row in conn.execute(text("SELECT name FROM pg_settings"))
        }
        server_major = (
            int(conn.execute(text("SHOW server_version_num")).scalar_one()) // 10000
        )

    # Dispose the connection pool so no SQLAlchemy connections linger and
    # block psql's DDL statements with AccessShareLock.
    db.engine.dispose()

    # Strip ownership and privilege statements from the dump.  pg_dump (without
    # --no-owner / --no-acl) records the source role for every object and emits
    # GRANT/REVOKE commands, but those role names are environment-specific and
    # do not exist on the target server.  New backups are produced with
    # --no-owner --no-acl, but we strip here too as a safety net for archives
    # made before that change.
    import re

    sql_bytes = re.sub(
        rb"^(?:ALTER\s+\S[^\n]*\bOWNER\s+TO\b|GRANT\b|REVOKE\b)[^\n]*;\s*$",
        b"",
        sql_bytes,
        flags=re.MULTILINE | re.IGNORECASE,
    )

    sql_bytes = _fit_dump_to_server(sql_bytes, known_settings, server_major)

    # Write the dump to a temp file so psql can read it directly rather than
    # via stdin — avoids pipe-buffering hangs on large dumps and lets psql
    # print progress to the terminal in real time.
    with tempfile.NamedTemporaryFile(suffix=".sql", delete=False) as tmp:
        tmp.write(sql_bytes)
        tmp_path = tmp.name

    try:
        target, password_env = libpq_target(database_url)
        result = subprocess.run(  # nosec B603
            # All or nothing: the first failing statement stops the restore
            # and rolls it back, instead of a database restored in part.
            [
                "psql",
                "--no-password",
                "--set=ON_ERROR_STOP=1",
                "--single-transaction",
                "-f",
                tmp_path,
                target,
            ],
            env={**os.environ, **password_env},
            timeout=600,
            check=False,  # returncode checked explicitly below
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("psql restore timed out after 10 minutes.")
    finally:
        os.unlink(tmp_path)

    if result.returncode != 0:
        raise RuntimeError(f"psql exited with code {result.returncode}")


def _easa_sync_loop(app: Flask) -> None:
    import os
    import random
    import time
    from datetime import datetime, timedelta

    from airworthiness_sync import (
        sync_all_nodes,  # pyright: ignore[reportMissingImports]
    )

    _log = logging.getLogger(__name__)

    # Determine the daily sync time (UTC).  Admin can pin a specific hour via
    # OPENHANGAR_AIRWORTHINESS_EASA_SYNC_HOUR (0-23).  Default: random hour
    # 01-05 UTC so that different instances do not all hit EASA simultaneously.
    env_hour = os.environ.get("OPENHANGAR_AIRWORTHINESS_EASA_SYNC_HOUR")
    if env_hour is not None:
        try:
            sync_hour = int(env_hour) % 24
        except ValueError:
            sync_hour = random.randint(1, 5)
    else:
        sync_hour = random.randint(1, 5)
    sync_minute = random.randint(0, 59)
    _log.info("EASA sync scheduled daily at %02d:%02d UTC", sync_hour, sync_minute)

    while True:
        now = datetime.now(UTC)
        next_run = now.replace(
            hour=sync_hour, minute=sync_minute, second=0, microsecond=0
        )
        if next_run <= now:
            next_run += timedelta(days=1)
        time.sleep((next_run - datetime.now(UTC)).total_seconds())
        sync_all_nodes(app)


def _start_easa_sync_scheduler(app: Flask) -> None:
    import threading

    t = threading.Thread(
        target=_easa_sync_loop,
        args=(app,),
        daemon=True,
        name="easa-sync",
    )
    t.start()


def _parse_notification_time() -> tuple[int, int]:
    """Return (hour, minute) from OPENHANGAR_NOTIFICATION_TIME (HH:MM, default 07:00).

    Raises ValueError with a human-readable message if the value is set but invalid.
    """
    raw = os.environ.get("OPENHANGAR_NOTIFICATION_TIME", "07:00")
    err = f"OPENHANGAR_NOTIFICATION_TIME={raw!r} is invalid — expected HH:MM (e.g. '07:00')"
    parts = raw.split(":")
    if len(parts) != 2:
        raise ValueError(err)
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        raise ValueError(err)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(err)
    return hour, minute


def _notification_daily_loop(app: Flask, run_hour: int, run_minute: int) -> None:
    import time
    from datetime import datetime, timedelta

    _log = logging.getLogger(__name__)
    _log.info(
        "Notification daily check scheduled at %02d:%02d UTC", run_hour, run_minute
    )

    while True:
        now = datetime.now(UTC)
        next_run = now.replace(
            hour=run_hour, minute=run_minute, second=0, microsecond=0
        )
        if next_run <= now:
            next_run += timedelta(days=1)
        time.sleep((next_run - datetime.now(UTC)).total_seconds())
        try:
            from services.notification_service import (
                run_daily_checks,  # pyright: ignore[reportMissingImports]
            )

            run_daily_checks(app)
        except Exception:  # noqa: BLE001 -- background job, must not crash the loop, retries tomorrow
            _log.exception("Notification daily check failed; will retry tomorrow")


def _start_notification_scheduler(app: Flask) -> None:
    import threading

    run_hour, run_minute = _parse_notification_time()
    t = threading.Thread(
        target=_notification_daily_loop,
        args=(app, run_hour, run_minute),
        daemon=True,
        name="notification-daily",
    )
    t.start()


def _bare_redirect(location: str) -> "WerkzeugResponse":
    """A redirect without Werkzeug's "Redirecting to <target>" HTML body.

    Browsers only follow the Location header. With a long ``next=`` the body
    (the target address, twice) made scanners report a "big redirect" that
    might carry more than the header — it never did, but there is no reason
    to send it.
    """
    from flask import redirect

    response: WerkzeugResponse = redirect(location)
    response.set_data(b"")
    return response


def _is_one_off_cli_command() -> bool:
    """True while a one-off ``flask <command>`` (backup-now, restore-backup,
    shell…) creates the app. Such a run must not start the server's
    schedulers: a restore would otherwise run next to a backup scheduler and
    an update check writing to the database it is replacing. The servers
    (gunicorn, ``python init.py``) create the app outside any click command;
    ``flask run`` is a server too and keeps its background threads."""
    import click

    ctx = click.get_current_context(silent=True)
    return ctx is not None and ctx.command.name != "run"


class _StderrLogHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """The app's own log records (warnings and errors) in the container log."""


class _FileLogHandler(logging.handlers.RotatingFileHandler):
    """The same records in /data/logs/openhangar.log, kept across upgrades."""


# Where the app keeps its log file, when the operator mounts it (the sample
# compose files do); the entrypoint writes the access log there too.
LOG_DIR = Path("/data/logs")
LOG_FILE_BYTES = 5 * 1024 * 1024  # each file; 5 of them are kept
LOG_FILE_COUNT = 5


def _log_to_stderr() -> None:
    """Send warnings and errors logged by the app to stderr, which the
    container keeps until it is recreated, and to LOG_DIR/openhangar.log
    when that directory is mounted, which outlives upgrades. Without this
    they were dropped: the security alert handler on the "openhangar"
    logger stops Python's last-resort output, and gunicorn only configures
    its own loggers. Idempotent."""
    root = logging.getLogger()
    formatter = logging.Formatter("[%(asctime)s] %(levelname)s %(name)s: %(message)s")
    if not any(isinstance(h, _StderrLogHandler) for h in root.handlers):
        handler: logging.Handler = _StderrLogHandler(sys.stderr)
        handler.setLevel(logging.WARNING)
        handler.setFormatter(formatter)
        root.addHandler(handler)
    if any(isinstance(h, _FileLogHandler) for h in root.handlers):
        return
    if not LOG_DIR.is_dir():
        return
    try:
        handler = _FileLogHandler(
            LOG_DIR / "openhangar.log",
            maxBytes=LOG_FILE_BYTES,
            backupCount=LOG_FILE_COUNT,
            encoding="utf-8",
        )
    except OSError as exc:  # not writable: say so where it can be seen
        root.warning("Not writing the log file in %s: %s", LOG_DIR, exc)
        return
    handler.setLevel(logging.WARNING)
    handler.setFormatter(formatter)
    root.addHandler(handler)


def create_app() -> Flask:
    from security_alerts import (
        attach_to_logger,  # pyright: ignore[reportMissingImports]
    )

    attach_to_logger()
    _log_to_stderr()

    app = Flask(__name__)
    from utils import DbIdConverter

    # Before any route is added: every <int:...> segment is capped at the
    # database's INTEGER range (see DbIdConverter).
    app.url_map.converters["int"] = DbIdConverter
    from services.auth_sessions import RenewedLoginSafeSessions

    app.session_interface = RenewedLoginSafeSessions()

    # Propagate OPENHANGAR_ENV → FLASK_ENV so Flask's own internals keep working.
    os.environ["FLASK_ENV"] = os.environ.get("OPENHANGAR_ENV", "production")

    app.config["SQLALCHEMY_DATABASE_URI"] = _normalize_database_url(
        _env_or_file("DATABASE_URL") or "sqlite:///:memory:"
    )
    secret_key = _env_or_file("SECRET_KEY")
    if not secret_key:
        raise RuntimeError("OPENHANGAR_SECRET_KEY environment variable must be set")
    if "change" in secret_key.lower():
        raise RuntimeError(
            "OPENHANGAR_SECRET_KEY appears to be a placeholder value. "
            "Generate a real key with: openssl rand -hex 32"
        )
    app.config["SECRET_KEY"] = secret_key
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["UPLOAD_FOLDER"] = os.environ.get(
        "OPENHANGAR_UPLOAD_FOLDER", "/data/uploads"
    )
    # Address search (services.geocoding): a Nominatim-compatible server,
    # the public OpenStreetMap one by default; set it empty to turn it off.
    app.config["GEOCODER_URL"] = os.environ.get(
        "OPENHANGAR_GEOCODER_URL", "https://nominatim.openstreetmap.org"
    ).strip()
    app.config["BACKUP_FOLDER"] = os.environ.get(
        "OPENHANGAR_BACKUP_FOLDER", "/data/backups"
    )
    app.config["MAX_CONTENT_LENGTH"] = (
        50 * 1024 * 1024
    )  # overridden by _validate_config
    # Secure by default. Browsers silently refuse to send a Secure cookie back
    # over plain HTTP (localhost excepted), which breaks login/setup with a
    # CSRF 400 on a LAN-only install reached at http://<pi-ip>:8087 — so allow
    # an explicit opt-out. Only an explicit false/0/no disables it (fail-safe).
    app.config["SESSION_COOKIE_SECURE"] = os.environ.get(
        "OPENHANGAR_SESSION_COOKIE_SECURE", "true"
    ).strip().lower() not in ("0", "false", "no")
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    # An invalid value is reported by _validate_config (with the others).
    _session_days = _session_lifetime_days() or 30
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=_session_days)

    flask_env = os.environ.get("OPENHANGAR_ENV", "production")

    if flask_env in ("development", "test"):
        app.config["TEMPLATES_AUTO_RELOAD"] = True

    from models import db

    db.init_app(app)
    Migrate(app, db)

    def _get_locale() -> str | None:
        if not has_request_context():
            return "en"
        if session.get("user_id"):
            # Demo sessions: visitor's session language takes precedence over the
            # demo user's stored default so Accept-Language / manual switcher work.
            if (
                session.get("demo_slot_id")
                and session.get("language") in SUPPORTED_LOCALES
            ):
                return str(session["language"])
            from models import User

            user = db.session.get(User, session["user_id"])
            if user and user.language in SUPPORTED_LOCALES:
                return str(user.language)
        if session.get("language") in SUPPORTED_LOCALES:
            return str(session["language"])
        return str(request.accept_languages.best_match(SUPPORTED_LOCALES, default="en"))

    @app.before_request
    def _validate_authenticated_session() -> ResponseReturnValue | None:
        from flask import redirect, url_for
        from services.auth_sessions import validate

        g.had_authenticated_session = bool(session.get("user_id"))
        if request.endpoint == "static" or validate():
            return None
        if request.path.startswith("/api/"):
            return {"status": "auth"}, 401
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            return redirect(url_for("auth.login"))
        return None

    from services.auth_sessions import seconds_left
    from services.offline_identity import (
        EXPIRES_HEADER,
        INSTANT_HEADER,
        OWNER_HEADER,
        RENEWED_HEADER,
        SESSION_HEADER,
        identity,
        instant_pages_enabled,
    )

    app.config["INSTANT_PAGES"] = instant_pages_enabled()

    app.jinja_env.globals["offline_identity"] = identity

    @app.before_request
    def _check_offline_identity() -> ResponseReturnValue | None:
        if (OWNER_HEADER in request.headers or SESSION_HEADER in request.headers) and (
            request.headers.get(OWNER_HEADER),
            request.headers.get(SESSION_HEADER),
        ) != identity():
            return {"status": "auth"}, 409
        return None

    @app.after_request
    def _offline_identity_headers(response: Any) -> Any:
        owner, login = identity()
        response.headers[OWNER_HEADER] = owner
        response.headers[SESSION_HEADER] = login
        left = seconds_left() if owner else None
        if left is not None:
            response.headers[EXPIRES_HEADER] = str(left)
            if app.config["INSTANT_PAGES"]:
                response.headers[INSTANT_HEADER] = "1"
        if not owner and g.get("renewed_login_cookie"):
            response.headers[RENEWED_HEADER] = "1"
        if (
            request.headers.get("HX-Request") == "true"
            and SESSION_HEADER in request.headers
            and request.headers[SESSION_HEADER] != login
            and response.status_code in (301, 302, 303, 307, 308)
        ):
            # Credential changes renew the cookie. A 302 XHR would forward the
            # retired assertion headers to its GET; HTMX must navigate afresh.
            response.headers["HX-Redirect"] = response.headers["Location"]
            response.status_code = 200
        return response

    Babel(app, locale_selector=_get_locale)
    # No independent expiry: some nav pages are cached client-side (sw.js
    # SWR_ROUTES) for offline/instant-navigation support, so a token embedded
    # in a stale-but-served page must stay valid until the session itself
    # expires, not Flask-WTF's 1-hour default.
    app.config["WTF_CSRF_TIME_LIMIT"] = None
    csrf = CSRFProtect(app)
    # The PWA share target: the phone's share sheet posts there with no form
    # token. It only keeps the files for the signed-in user (one pending
    # share, replacing any earlier one); nothing is saved until the chooser,
    # which is CSRF-protected, is submitted. pwa.routes refuses it from
    # another site.
    csrf.exempt("pwa.routes.share_target")

    from extensions import cache as _cache  # pyright: ignore[reportMissingImports]
    from extensions import limiter as _limiter  # pyright: ignore[reportMissingImports]

    app.config["CACHE_TYPE"] = "SimpleCache"
    app.config["CACHE_DEFAULT_TIMEOUT"] = 300
    _cache.init_app(app)
    app.config["RATELIMIT_ENABLED"] = os.environ.get(
        "OPENHANGAR_RATELIMIT_ENABLED", "true"
    ).lower() in ("1", "true", "yes")
    _limiter.init_app(app)

    # The version of the static files, opaque (assets_token): in their URLs
    # (cache busting), on each page (<meta name="oh-assets">) and on each
    # response, so a tab opened before an upgrade loads its next page in full
    # (assets_version.js).

    @app.url_defaults
    def _static_cache_bust(endpoint: str, values: dict[str, Any]) -> None:
        if endpoint == "static":
            values.setdefault("v", assets_token(app))

    @app.context_processor
    def _assets_version() -> dict[str, Any]:
        return {"oh_assets_version": assets_token(app)}

    @app.before_request
    def _generate_csp_nonce() -> None:
        g.csp_nonce = secrets.token_urlsafe(16)

    def _csp_nonce() -> str:
        return getattr(g, "csp_nonce", "")

    app.jinja_env.globals["csp_nonce"] = _csp_nonce

    from services.account_scope import enforce as enforce_account_scope

    app.before_request(enforce_account_scope)

    from services.authorization import enforce_write_permissions

    app.before_request(enforce_write_permissions)

    @app.after_request
    def _security_headers(response: Any) -> Any:
        response.headers["X-OpenHangar-Assets"] = assets_token(app)
        nonce = getattr(g, "csp_nonce", "")
        response.headers["Content-Security-Policy"] = (
            f"default-src 'self'; "
            f"script-src 'nonce-{nonce}'; "
            f"worker-src 'self' blob:; "
            f"style-src-elem 'self'; "
            f"style-src-attr 'none'; "
            f"font-src 'self'; "
            f"img-src 'self' data: blob: tile.openstreetmap.org api.tiles.openaip.net; "
            f"connect-src 'self'; "
            f"object-src 'none'; "
            f"base-uri 'self'; "
            f"form-action 'self'; "
            # 'self' (not 'none'): the app frames its own same-origin content
            # on purpose — the document/photo preview modal (doc_viewer.js)
            # embeds /uploads/<file> in an <iframe>. A blanket 'none' also
            # applies to that response and silently breaks that iframe (no
            # console-visible failure beyond a CSP violation) rather than
            # merely stopping a third-party site from framing OpenHangar,
            # which is the actual threat 'self' still fully blocks.
            f"frame-ancestors 'self';"
        )
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if response.headers.get("Referrer-Policy") != "no-referrer":
            response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=(), payment=()"
        )
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        if request.endpoint == "static" and response.status_code in (200, 304):
            # Static URLs carry the ?v= cache-buster, so long-lived caching is
            # safe; uploads/documents go through their own routes and keep the
            # authenticated no-store below.
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif (
            request.endpoint in _REVALIDATED_PRIVATE_ENDPOINTS
            and response.status_code in (200, 304)
        ):
            # Unchanged aircraft photos may be revalidated (ETag → 304) instead of
            # re-downloaded; each revisit still reaches the route's authorization
            # check first. Every other authenticated file keeps no-store.
            response.headers["Cache-Control"] = "private, no-cache"
        elif session.get("user_id") or getattr(g, "had_authenticated_session", False):
            existing_cc = response.headers.get("Cache-Control", "")
            if "public" not in existing_cc and "immutable" not in existing_cc:
                response.headers["Cache-Control"] = "no-store, private"
        return response

    from flask_babel import format_date, format_datetime, format_decimal
    from services.track_camera import camera_playback

    app.jinja_env.globals.update(
        format_date=format_date,
        format_datetime=format_datetime,
        format_decimal=format_decimal,
        camera_playback=camera_playback,
    )

    if app.config.get("TESTING") or os.environ.get("OPENHANGAR_ENV") == "development":
        from jinja2 import StrictUndefined

        app.jinja_env.undefined = StrictUndefined

    from utils import (
        _load_aircraft_type_variants,
        _load_airport_names,
        calendar_month,
        calendar_year,
    )

    @app.template_filter("import_preview_cell")
    def _import_preview_cell_filter(val: Any, target: str | None = None) -> str:
        from pilots.logbook_import import (  # pyright: ignore[reportMissingImports]
            format_preview_cell,
        )

        return format_preview_cell(val, target)

    @app.template_global("qr_data_url")
    def qr_data_url(text: str) -> str:
        """An SVG QR code of *text* as a data: URL, drawn here: the
        authenticator setup pages no longer need a QR script in the browser
        (the qrcodejs package is unmaintained)."""
        import base64

        import qrcode  # pyright: ignore[reportMissingImports]
        from qrcode.image.svg import SvgPathImage  # pyright: ignore[reportMissingImports]

        svg = qrcode.make(
            text,
            image_factory=SvgPathImage,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=10,
            border=2,
        ).to_string()
        return "data:image/svg+xml;base64," + base64.b64encode(svg).decode()

    @app.template_global("review_values_differ")
    def _review_values_differ_global(old: Any, new: Any, places: int = 2) -> bool:
        from pilots.logbook_import import (  # pyright: ignore[reportMissingImports]
            review_values_differ,
        )

        return review_values_differ(old, new, places)

    @app.template_filter("airport_name")
    def _airport_name_filter(code: str | None) -> str:
        if not code:
            return ""
        return _load_airport_names().get(code.upper(), "")

    @app.route("/manifest.json")
    def pwa_manifest() -> ResponseReturnValue:
        from flask import jsonify as _jsonify
        from pwa.routes import FILE_HANDLERS

        return _jsonify(
            {
                "name": "OpenHangar",
                "short_name": "OpenHangar",
                "description": "Open-source aircraft operations and pilot logbook",
                "start_url": "/",
                "display": "standalone",
                "theme_color": "#14233A",
                "background_color": "#14233A",
                "icons": [
                    {
                        "src": "/static/icons/icon.svg",
                        "sizes": "any",
                        "type": "image/svg+xml",
                    },
                    {
                        "src": "/static/icons/icon-maskable.svg",
                        "sizes": "any",
                        "type": "image/svg+xml",
                        "purpose": "maskable",
                    },
                ],
                "file_handlers": [
                    {
                        "action": "/pwa/open-file",
                        "accept": FILE_HANDLERS,
                        "launch_type": "multiple-clients",
                    }
                ],
                "share_target": {
                    "action": "/pwa/shared",
                    "method": "POST",
                    "enctype": "multipart/form-data",
                    "params": {
                        "title": "title",
                        "text": "text",
                        "url": "url",
                        "files": [
                            {
                                "name": "files",
                                "accept": ["application/pdf", "image/*"],
                            }
                        ],
                    },
                },
                "shortcuts": [
                    {
                        "name": "Log a Flight",
                        "short_name": "Log Flight",
                        "url": "/flights/new",
                        "icons": [
                            {
                                "src": "/static/icons/shortcut-log-flight.svg",
                                "sizes": "any",
                                "type": "image/svg+xml",
                            }
                        ],
                    },
                    {
                        "name": "My Aircraft",
                        "short_name": "Aircraft",
                        "url": "/aircraft",
                        "icons": [
                            {
                                "src": "/static/icons/shortcut-aircraft.svg",
                                "sizes": "any",
                                "type": "image/svg+xml",
                            }
                        ],
                    },
                    {
                        "name": "Documents",
                        "short_name": "Documents",
                        "url": "/documents",
                        "icons": [
                            {
                                "src": "/static/icons/shortcut-documents.svg",
                                "sizes": "any",
                                "type": "image/svg+xml",
                            }
                        ],
                    },
                ],
            }
        )

    @app.route("/sw.js")
    def service_worker() -> ResponseReturnValue:
        sw_path = os.path.join(app.static_folder or "static", "js", "sw.js")
        with open(sw_path, encoding="utf-8") as fh:
            content = fh.read()
        version = os.environ.get("OPENHANGAR_VERSION", "")
        cache_name = (
            f"openhangar-{assets_token(app)}"  # opaque: not the version
            if version and version != "development"
            # In development, follows the newest static file: a new name on
            # every fetch made the browser reinstall the worker and wipe its
            # caches at each update check, while one fixed name would keep
            # serving a script edited since.
            else f"openhangar-dev-{_newest_static_mtime(app.static_folder or '')}"
        )
        content = content.replace("__SW_CACHE_VERSION__", cache_name)
        response = Response(content, mimetype="application/javascript")
        response.headers["Service-Worker-Allowed"] = "/"
        return response

    @app.route("/api/banners")
    def api_banners() -> ResponseReturnValue:
        """Polled client-side by pwa.js — see _compute_banners' docstring
        for why a page can't rely on server-rendered HTML alone for this."""
        from flask import jsonify as _jsonify

        if not session.get("user_id"):
            return _jsonify({"error": "unauthorized"}), 401
        from services.account_scope import restricted
        from utils import current_membership

        uid = None if restricted(current_membership()) else int(session["user_id"])
        return _jsonify(_compute_banners(uid))

    @app.route("/airport-search")
    def airport_search() -> ResponseReturnValue:
        if not session.get("user_id"):
            return {"results": []}
        q = request.args.get("q", "").strip()
        if len(q) < 2:
            return {"results": []}
        q_code = q.upper()
        q_low = q.lower()
        names = _load_airport_names()
        code_hits: list[dict[str, str]] = []
        name_hits: list[dict[str, str]] = []
        for code, name in names.items():
            if code.startswith(q_code):
                code_hits.append({"code": code, "name": name})
            elif q_low in name.lower():
                name_hits.append({"code": code, "name": name})
        return {"results": (code_hits + name_hits)[:10]}

    @app.route("/aircraft-type-search")
    def aircraft_type_search() -> ResponseReturnValue:
        if not session.get("user_id"):
            return {"results": []}
        q = request.args.get("q", "").strip()
        if len(q) < 2:
            return {"results": []}
        q_up = q.upper()
        words = q.lower().split()
        variants = _load_aircraft_type_variants()
        code_hits: list[dict[str, str]] = []
        name_hits: list[dict[str, str]] = []
        for des, full_name, mfr, mdl in variants:
            name_low = full_name.lower()
            entry = {"code": des, "name": full_name, "manufacturer": mfr, "model": mdl}
            if des.startswith(q_up):
                code_hits.append(entry)
            elif all(w in name_low for w in words):
                name_hits.append(entry)
        return {"results": code_hits + name_hits}

    from utils import AircraftRefConverter

    app.url_map.converters["aircraft_ref"] = AircraftRefConverter

    from auth.routes import auth_bp

    app.register_blueprint(auth_bp)

    from explore.routes import explore_bp
    from passports.routes import passports_bp
    from places import airfield_routes as _place_airfield_routes  # noqa: F401
    from places import exports as _places_exports  # noqa: F401
    from places import lifecycle as _places_lifecycle  # noqa: F401
    from places import photo_hint_routes as _places_photo_hint_routes  # noqa: F401
    from places import visit_routes as _places_visit_routes  # noqa: F401
    from places.routes import places_bp

    app.register_blueprint(places_bp)
    app.register_blueprint(explore_bp)

    app.register_blueprint(passports_bp)

    from aircraft.routes import aircraft_bp

    app.register_blueprint(aircraft_bp)

    from flights.routes import flights_bp

    app.register_blueprint(flights_bp)

    from maintenance.routes import maintenance_bp

    app.register_blueprint(maintenance_bp)

    from expenses.routes import expenses_bp

    app.register_blueprint(expenses_bp)

    from documents.routes import documents_bp

    app.register_blueprint(documents_bp)

    from config.routes import config_bp

    app.register_blueprint(config_bp)

    from share.routes import share_bp

    app.register_blueprint(share_bp)

    from snags.routes import snags_bp

    app.register_blueprint(snags_bp)

    from notifications.routes import notifications_bp

    app.register_blueprint(notifications_bp)

    from refuels.routes import refuels_bp

    app.register_blueprint(refuels_bp)

    from reports.routes import reports_bp

    app.register_blueprint(reports_bp)

    from pilots.routes import pilots_bp

    app.register_blueprint(pilots_bp)

    from users.routes import users_bp

    app.register_blueprint(users_bp)

    from reservations.routes import reservations_bp

    app.register_blueprint(reservations_bp)

    from logbook_photos.archive import logbook_archive_bp
    from logbook_photos.routes import logbook_photos_bp
    from squawk.routes import squawk_bp

    app.register_blueprint(squawk_bp)
    app.register_blueprint(logbook_photos_bp)
    app.register_blueprint(logbook_archive_bp)

    from hangar.routes import hangar_bp

    app.register_blueprint(hangar_bp)

    from airworthiness.routes import airworthiness_bp

    app.register_blueprint(airworthiness_bp)

    from pwa.routes import pwa_bp

    app.register_blueprint(pwa_bp)

    from offline.routes import offline_bp

    app.register_blueprint(offline_bp)

    if flask_env == "demo":
        from demo.routes import demo_bp

        app.register_blueprint(demo_bp)

    def _current_theme(
        user_obj: Any, in_request: bool, sess: Any, is_demo: bool
    ) -> str:
        if in_request and user_obj and not is_demo and not sess.get("demo_slot_id"):
            t = getattr(user_obj, "theme", None)
            if t in ("light", "dark"):
                return str(t)
        if in_request:
            t = sess.get("theme")
            if t in ("light", "dark", "system"):
                return str(t)
        return "system"

    from services.hangar_time import hangar_local, hangar_zone

    app.add_template_filter(hangar_local)
    app.add_template_global(hangar_zone, "hangar_time_zone")

    @app.context_processor
    def inject_globals() -> dict[str, Any]:
        from models import DemoSlot, Role, TenantProfile, User
        from utils import (
            check_legacy_logbook_data,
            check_update_available,
            current_membership,
        )

        from demo import wipe_schedule

        is_demo = flask_env == "demo"
        demo_next_wipe_utc = wipe_schedule.next_wipe_utc() if is_demo else None
        repo_url = os.environ.get(
            "OPENHANGAR_REPO_URL", "https://github.com/e2jk/OpenHangar"
        )
        _in_request = has_request_context()
        demo_display_id = None
        if is_demo and _in_request:
            slot_id = session.get("demo_slot_id")
            if slot_id:
                slot = db.session.get(DemoSlot, slot_id)
                if slot:
                    demo_display_id = slot.display_id
        from services.account_scope import personal_logbook, restricted

        membership = current_membership() if _in_request else None
        _restricted_account = restricted(membership)
        _personal_logbook = personal_logbook(membership)
        role = membership.role if membership else None
        uid = session.get("user_id") if _in_request else None
        _user_flags = db.session.get(User, uid) if uid else None
        _flag_pilot = bool(membership and membership.is_pilot)
        _flag_maint = bool(membership and membership.is_maintenance)
        if _restricted_account:
            role = None
            _flag_pilot = _flag_maint = False

        # Phase 26: adaptive UI based on TenantProfile
        _tenant_profile = None
        _has_renter_account = False
        _nav_tenant_id: int | None = None
        if uid and membership:
            _nav_tenant_id = membership.tenant_id
            _tenant_profile = TenantProfile.query.filter_by(
                tenant_id=_nav_tenant_id
            ).first()
            if (
                _tenant_profile
                and _tenant_profile.allows_rental
                and not _restricted_account
            ):
                from models import BillingAccount, BillingAccountKind, LedgerEntry

                renter_ledger = (
                    db.session.query(BillingAccount.id)
                    .join(LedgerEntry, LedgerEntry.account_id == BillingAccount.id)
                    .filter(
                        BillingAccount.tenant_id == _nav_tenant_id,
                        BillingAccount.user_id == uid,
                        BillingAccount.kind == BillingAccountKind.RENTER,
                    )
                )
                _has_renter_account = bool(
                    db.session.scalar(db.select(renter_ledger.exists()))
                )
        _pac = (
            _tenant_profile.planned_aircraft_count
            if _tenant_profile and _tenant_profile.planned_aircraft_count is not None
            else None
        )
        # logbook_only: planned_aircraft_count == 0 → hide all aircraft UI
        _logbook_only = _pac == 0
        # single_aircraft_mode: planned_aircraft_count == 1 → hide fleet-level widgets
        _single_aircraft_mode = _pac == 1

        # EE-09/EE-10: aviation history day + personal anniversary banners
        _banners = _compute_banners(uid if not _restricted_account else None)

        _is_owner = role in (Role.ADMIN, Role.OWNER)
        if _is_owner and _in_request:
            from services.data_checks import (  # pyright: ignore[reportMissingImports]
                open_count as _data_checks_open_count,
            )
            from services.data_checks import open_count_key  # pyright: ignore[reportMissingImports]
            from utils import prefetch_settings

            # The settings the navigation reads (update check, legacy data
            # flag, data checks count), in one query.
            _nav_settings = prefetch_settings(
                [
                    "update_available",
                    "latest_version",
                    "legacy_logbook_data_present",
                    open_count_key(_nav_tenant_id),
                ]
            )
            _nav_data_checks_open = _data_checks_open_count(
                _nav_tenant_id, _nav_settings
            )
            _legacy_logbook_data_present = check_legacy_logbook_data(_nav_settings)
            _nav_update_available = (
                check_update_available(_nav_settings)
                if flask_env == "production"
                else False
            )
        else:
            _nav_data_checks_open = 0
            _legacy_logbook_data_present = False
            _nav_update_available = False
        # After a PostgreSQL upgrade, the old database waits to be deleted
        # (services.postgres_upgrade): one stat, for the instance admin only.
        _nav_postgres_cleanup = False
        if _in_request and getattr(_user_flags, "is_instance_admin", False):
            from services.postgres_upgrade import note_exists

            _nav_postgres_cleanup = note_exists(
                app.config.get("BACKUP_FOLDER", "/data/backups")
            )
        _nav_crew_invite_count: Any = 0
        if uid and not _restricted_account:
            from flights.crew_invites import (
                pending_claims_to_review,
                pending_invite_count,
            )
            from flights.shared_flight import pending_suggestions_to_review

            def _crew_invite_count(user_id: int = uid) -> int:
                return (
                    pending_invite_count(user_id)
                    + len(pending_claims_to_review(user_id))
                    + len(pending_suggestions_to_review(user_id))
                )

            _nav_crew_invite_count = _LazyNavValue(_crew_invite_count)

        from passports.access import has_accessible_passports

        _has_passports: Any = False
        if _in_request and uid:
            _has_passports = _LazyNavValue(lambda: bool(has_accessible_passports()))

        return {
            "has_passports": _has_passports,
            "passport_only": _restricted_account,
            # A Personal account that also keeps its own pilot logbook.
            "personal_logbook": _personal_logbook,
            "logged_in": bool(uid),
            "has_users": _user_flags is not None
            or bool(db.session.scalar(db.select(User.query.exists()))),
            "flask_env": flask_env,
            "is_demo": is_demo,
            "demo_next_wipe_utc": demo_next_wipe_utc,
            "demo_display_id": demo_display_id,
            "repo_url": repo_url,
            "current_locale": str(_babel_get_locale()),
            "supported_locales": SUPPORTED_LOCALES,
            "locale_meta": LOCALE_META,
            "current_role": role,
            "is_owner": _is_owner,
            "is_pilot": role in (Role.ADMIN, Role.OWNER, Role.PILOT, Role.INSTRUCTOR)
            or _flag_pilot,
            "is_maint": role
            in (Role.ADMIN, Role.OWNER, Role.MAINTENANCE, Role.INSTRUCTOR)
            or _flag_maint,
            "is_crew": role not in (None, Role.VIEWER),
            "nav_user_label": (_user_flags.name or _user_flags.email)
            if _user_flags
            else None,
            "tenant_profile": _tenant_profile,
            "allows_rental": bool(_tenant_profile and _tenant_profile.allows_rental),
            "has_renter_account": _has_renter_account,
            "logbook_only": _logbook_only,
            "single_aircraft_mode": _single_aircraft_mode,
            "aircraft_count_goal": _pac,
            "aviation_day_banner": _banners["aviation_day_banner"],
            "pilot_anniversary": _banners["pilot_anniversary"],
            "pilot_anniversary_confetti": _banners["pilot_anniversary_confetti"],
            "today": hangar_today() if uid else datetime.now(UTC).date(),
            "current_theme": _current_theme(_user_flags, _in_request, session, is_demo),
            "nav_update_available": _nav_update_available,
            "nav_data_checks_open": _nav_data_checks_open,
            "nav_postgres_cleanup": _nav_postgres_cleanup,
            "nav_crew_invite_count": _nav_crew_invite_count,
            "legacy_logbook_data_present": _legacy_logbook_data_present,
            "oh_debug": app.debug
            and os.environ.get("OPENHANGAR_SW_ENABLED", "").lower()
            not in ("1", "true", "yes"),
        }

    @app.errorhandler(403)
    def forbidden(e: Exception) -> ResponseReturnValue:
        return render_template("errors/403.html"), 403

    @app.errorhandler(404)
    def not_found(e: Exception) -> ResponseReturnValue:
        return render_template("errors/404.html"), 404

    @app.errorhandler(413)
    def payload_too_large(e: Exception) -> ResponseReturnValue:
        # Typically a multi-file upload (e.g. a season of GPS data logs)
        # over MAX_CONTENT_LENGTH in total, each file being within its own
        # per-file limit — send the user back to the form with a reason
        # instead of a bare error page.
        from flask import flash, redirect
        from flask_babel import gettext as _

        max_mb = round((app.config.get("MAX_CONTENT_LENGTH") or 0) / (1024 * 1024))
        flash(
            _(
                "This upload is too large (maximum %(mb)s MB in total). "
                "Please upload the files in smaller batches.",
                mb=max_mb,
            ),
            "danger",
        )
        return redirect(_submitting_page())

    from models import DoesNotFitColumn, TextTooLong

    @app.errorhandler(DoesNotFitColumn)
    def does_not_fit_column(e: DoesNotFitColumn) -> ResponseReturnValue:
        # A number beyond its column's range, or a text longer than its
        # column (models.fits_column), from a form without its own check for
        # that field: nothing is saved, and the user goes back to the form
        # with a reason instead of a server error. Forms that check their
        # own fields keep what was typed.

        from flask import flash, redirect
        from flask_babel import gettext as _
        from models import db

        db.session.rollback()
        logging.getLogger(__name__).warning("Refused to save %s", e)
        if isinstance(e, TextTooLong):
            message = _(
                "Some text entered is too long, so nothing was saved. "
                "Please shorten it and try again."
            )
        else:
            message = _(
                "A number entered is far too large, so nothing was saved. "
                "Please check the values and try again."
            )
        flash(message, "danger")
        return redirect(_submitting_page())

    def _submitting_page() -> str:
        """Back to the submitting page — on this host only, and as a relative
        path (same guard as the language switcher's ?next=)."""
        from flask import url_for

        ref = urlparse(request.referrer or "")
        back = ""
        if ref.netloc == request.host:
            back = ref.path + (f"?{ref.query}" if ref.query else "")
        back = back.replace("\\", "")  # browsers treat \ as /; strip before parsing
        parsed_back = urlparse(back)
        if (
            not back
            or parsed_back.netloc
            or parsed_back.scheme
            or not back.startswith("/")
            or back.startswith("//")
        ):
            back = url_for("index")
        return back

    @app.errorhandler(CSRFError)
    def csrf_failed(e: CSRFError) -> ResponseReturnValue:
        """A form whose security token no longer matches the session.

        Usually harmless: a page rendered before the session changed (a login
        submitted twice, a sign-in in another tab, a page from an older app
        version's cache). Sign-in forms are simply shown again — or skipped
        when the first submission already signed the user in — and other forms
        get a page explaining what to do, with ways back that also work in the
        installed app (no browser navigation buttons there).
        """

        from flask import flash, redirect, url_for
        from flask_babel import gettext as _
        from utils import _sl

        logging.getLogger("openhangar.auth").warning(
            "[SECURITY] csrf.failed path=%s reason=%s ip=%s",
            _sl(request.path),
            _sl(e.description),
            _sl(request.remote_addr),
        )
        if request.endpoint == "auth.login":
            if session.get("user_id"):
                return redirect(url_for("index"))
            flash(_("The sign-in form had expired. Please sign in again."), "warning")
            return redirect(url_for("auth.login"))
        # Marked so ui.js lets HTMX show it: boosted forms ignore 4xx bodies.
        return (
            render_template("errors/csrf.html", back_url=_submitting_page()),
            400,
            {"X-OH-Form-Expired": "1"},
        )

    @app.errorhandler(500)
    def internal_error(e: Exception) -> ResponseReturnValue:
        import traceback as _tb

        show_debug = flask_env in ("development", "test")
        exc_type = type(e).__name__
        exc_value = str(e)
        tb = _tb.format_exc() if show_debug else None
        return (
            render_template(
                "errors/500.html",
                show_debug=show_debug,
                env=flask_env,
                exc_type=exc_type,
                exc_value=exc_value,
                tb=tb,
            ),
            500,
        )

    @app.route("/")
    def index() -> ResponseReturnValue:
        from models import User
        from services.track_overview import (  # pyright: ignore[reportMissingImports]
            in_flight_order,
            overview_geojson,
        )

        # Demo mode: unauthenticated visitors always see the landing page
        if flask_env == "demo" and not session.get("user_id"):
            return render_template("landing.html")

        if User.query.count() == 0:
            return render_template("landing.html")
        if session.get("user_id"):
            from models import (
                Aircraft,
                AircraftPhoto,
                Flight,
                MaintenanceTrigger,
                Snag,
            )
            from utils import (
                accessible_aircraft,
                compute_aircraft_statuses,
                current_membership,
            )

            tu = current_membership()
            aircraft = (
                accessible_aircraft(tu.tenant_id, preload_status=True).all()
                if tu
                else []
            )
            aircraft_ids = [ac.id for ac in aircraft]
            hobbs_by_aircraft = Aircraft.engine_hours_by_id(aircraft_ids)
            landings_by_aircraft = Aircraft.landings_by_id(aircraft_ids)
            flight_hours_by_aircraft = Aircraft.flight_hours_by_id(aircraft_ids)
            cover_photos = (
                {
                    p.aircraft_id: p
                    for p in AircraftPhoto.query.filter(
                        AircraftPhoto.aircraft_id.in_(aircraft_ids),
                        AircraftPhoto.sort_order == 1,
                    ).all()
                }
                if aircraft_ids
                else {}
            )

            recent_flights = (
                (
                    Flight.query.filter(Flight.aircraft_id.in_(aircraft_ids))
                    .order_by(
                        Flight.date.desc(),
                        Flight.departure_time.desc().nullslast(),
                        Flight.id.desc(),
                    )
                    .limit(5)
                    .all()
                )
                if aircraft_ids
                else []
            )

            # The past rolling month (e.g. 8 Oct – 7 Nov), not the calendar
            # month — which read near zero for the first days of each month.
            from services.recurring_expense_service import (  # pyright: ignore[reportMissingImports]
                add_months,
            )

            today = hangar_today()
            month_ago = add_months(today, -1)
            month_flights = (
                (
                    Flight.query.filter(
                        Flight.aircraft_id.in_(aircraft_ids),
                        Flight.date > month_ago,
                        Flight.date <= today,
                    ).all()
                )
                if aircraft_ids
                else []
            )
            hours_this_month = sum(
                float(f.flight_time)
                if f.flight_time is not None
                else float(f.flight_time_counter_end)
                - float(f.flight_time_counter_start)
                for f in month_flights
                if f.flight_time is not None
                or (
                    f.flight_time_counter_end is not None
                    and f.flight_time_counter_start is not None
                )
            )
            flights_this_month = len(month_flights)

            triggers = (
                (
                    MaintenanceTrigger.query.filter(
                        MaintenanceTrigger.aircraft_id.in_(aircraft_ids)
                    ).all()
                )
                if aircraft_ids
                else []
            )

            aircraft_status = compute_aircraft_statuses(
                aircraft,
                triggers,
                hobbs_by_aircraft,
                landings_by_aircraft,
                flight_hours_by_aircraft,
            )

            urgent_maintenance = []
            maintenance_alerts = 0
            ac_by_id = {ac.id: ac for ac in aircraft}
            for t in triggers:
                s = t.status(
                    current_engine_hours=hobbs_by_aircraft.get(t.aircraft_id),
                    current_landings=landings_by_aircraft.get(t.aircraft_id),
                    current_flight_hours=flight_hours_by_aircraft.get(t.aircraft_id),
                )
                if s in ("overdue", "due_soon"):
                    maintenance_alerts += 1
                    urgent_maintenance.append((t, s, ac_by_id[t.aircraft_id]))
            urgent_maintenance.sort(key=lambda x: 0 if x[1] == "overdue" else 1)
            urgent_maintenance = urgent_maintenance[:5]

            # Collect grounding snags across the fleet (sorted: grounding first, then by date)
            open_grounding = (
                (
                    Snag.query.filter(
                        Snag.aircraft_id.in_(aircraft_ids),
                        Snag.is_grounding.is_(True),
                        Snag.resolved_at.is_(None),
                    )
                    .order_by(Snag.reported_at.desc())
                    .all()
                )
                if aircraft_ids
                else []
            )
            grounding_snags = [(s, ac_by_id[s.aircraft_id]) for s in open_grounding]
            open_other_snags = (
                Snag.query.filter(
                    Snag.aircraft_id.in_(aircraft_ids),
                    Snag.is_grounding.is_(False),
                    Snag.resolved_at.is_(None),
                ).count()
                if aircraft_ids
                else 0
            )

            from models import GpsTrack, PilotProfile
            from pilots.currency import (
                STATS_WINDOW_DAYS as _STATS_WINDOW_DAYS,
            )
            from pilots.currency import (
                currency_summary as _currency_summary,
            )
            from pilots.currency import (
                flown_history as _flown_history,
            )
            from pilots.currency import (
                recent_flights as _recent_flights,
            )
            from sqlalchemy import (
                or_ as _or_dash,  # pyright: ignore[reportMissingImports]
            )

            pilot_profile = PilotProfile.query.filter_by(
                user_id=session["user_id"]
            ).first()
            _mine_dash = _or_dash(
                Flight.pic_user_id == session["user_id"],
                Flight.second_crew_user_id == session["user_id"],
            )
            # Only the recent flights and one grouped query of the types
            # ever flown — not the whole logbook — on every dashboard view.
            pilot_currency = (
                _currency_summary(
                    pilot_profile,
                    _recent_flights(session["user_id"], today),
                    today,
                    history=_flown_history(session["user_id"]),
                )
                if pilot_profile
                else None
            )

            recent_pilot_entries = (
                Flight.query.filter(_mine_dash)
                .order_by(Flight.date.desc(), Flight.id.desc())
                .limit(5)
                .all()
                if not aircraft_ids
                else []
            )

            from flask import url_for as _url_for_dash

            track_entries = (
                Flight.query.filter(_mine_dash)
                .filter(Flight.gps_track_id.isnot(None))
                .order_by(Flight.date.asc())
                .all()
                if pilot_profile
                else []
            )
            # The tracks in one query, not one lazy load per flight (159 on a
            # production logbook — most of the dashboard's time).
            from sqlalchemy.orm import (  # pyright: ignore[reportMissingImports]
                load_only,
            )

            _dash_tracks = {
                t.id: t
                for t in GpsTrack.query.options(
                    load_only(GpsTrack.id, GpsTrack.overview, GpsTrack.overview_bounds)
                ).filter(GpsTrack.id.in_({e.gps_track_id for e in track_entries}))
            }
            dash_track_rows = [
                {
                    "date": str(e.date),
                    "dep": e.departure_icao or "",
                    "arr": e.arrival_icao or "",
                    "time_str": f"{e.total_flight_time} h"
                    if e.total_flight_time is not None
                    else "",
                    "view_url": _url_for_dash(
                        "aircraft.flight_detail",
                        aircraft_id=e.aircraft_id,
                        flight_id=e.id,
                    )
                    if e.aircraft_id
                    else _url_for_dash("pilots.view_entry", entry_id=e.id),
                    "geojson": overview_geojson(_dash_tracks[e.gps_track_id]),
                }
                for e in in_flight_order(track_entries)
            ]
            from models import AppSetting as _AppSetting

            _openaip_s = db.session.get(_AppSetting, "openaip_api_key")
            openaip_key = _openaip_s.value if _openaip_s and _openaip_s.value else None

            # ── Reservation stat card + pending approval queue ────────────────
            import calendar as _cal
            from collections import defaultdict
            from datetime import datetime as _dt
            from datetime import timedelta

            from models import Reservation, ReservationStatus, Role
            from utils import current_user_role

            _role = current_user_role()
            today_utc = _dt.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            pending_reservations = (
                (
                    Reservation.query.filter(
                        Reservation.aircraft_id.in_(aircraft_ids),
                        Reservation.status == ReservationStatus.PENDING,
                        Reservation.start_dt >= today_utc,
                    )
                    .order_by(Reservation.start_dt)
                    .all()
                )
                if aircraft_ids and _role in (Role.ADMIN, Role.OWNER)
                else []
            )
            res_7d = (
                Reservation.query.filter(
                    Reservation.aircraft_id.in_(aircraft_ids),
                    Reservation.start_dt >= today_utc,
                    Reservation.start_dt < today_utc + timedelta(days=7),
                ).count()
                if aircraft_ids
                else 0
            )
            res_30d = (
                Reservation.query.filter(
                    Reservation.aircraft_id.in_(aircraft_ids),
                    Reservation.start_dt >= today_utc,
                    Reservation.start_dt < today_utc + timedelta(days=30),
                ).count()
                if aircraft_ids
                else 0
            )

            # ── Fleet calendar widget ─────────────────────────────────────────
            cal_year = request.args.get("cal_year", today.year, type=calendar_year)
            cal_month = request.args.get("cal_month", today.month, type=calendar_month)
            if cal_month < 1:
                cal_year -= 1
                cal_month = 12
            if cal_month > 12:
                cal_year += 1
                cal_month = 1

            cal_month_start = _dt(cal_year, cal_month, 1, tzinfo=UTC)
            cal_last_day = _cal.monthrange(cal_year, cal_month)[1]
            cal_month_end = _dt(
                cal_year, cal_month, cal_last_day, 23, 59, 59, tzinfo=UTC
            )

            cal_reservations = (
                Reservation.query.filter(
                    Reservation.aircraft_id.in_(aircraft_ids),
                    Reservation.status != ReservationStatus.CANCELLED,
                    Reservation.start_dt <= cal_month_end,
                    Reservation.end_dt >= cal_month_start,
                )
                .order_by(Reservation.start_dt)
                .all()
                if aircraft_ids
                else []
            )

            cal_flights = (
                Flight.query.filter(
                    Flight.aircraft_id.in_(aircraft_ids),
                    Flight.date >= cal_month_start.date(),
                    Flight.date <= cal_month_end.date(),
                )
                .order_by(Flight.date)
                .all()
                if aircraft_ids
                else []
            )

            cal_day_events: dict[Any, Any] = defaultdict(
                lambda: {"reservations": [], "flights": []}
            )
            # Only the shown month's days of each booking: a long one costs
            # one step per shown day, never one per day it lasts.
            for r in cal_reservations:
                cur = max(r.start_dt.date(), cal_month_start.date())
                end = min(r.end_dt.date(), cal_month_end.date())
                while cur <= end:
                    cal_day_events[cur]["reservations"].append(r)
                    cur += timedelta(days=1)
            for f in cal_flights:
                cal_day_events[f.date]["flights"].append(f)

            cal_weeks = _cal.Calendar(firstweekday=0).monthdatescalendar(
                cal_year, cal_month
            )
            cal_prev_month = cal_month - 1 or 12
            cal_prev_year = cal_year - 1 if cal_month == 1 else cal_year
            cal_next_month = cal_month % 12 + 1
            cal_next_year = cal_year + 1 if cal_month == 12 else cal_year
            cal_month_name = _dt(cal_year, cal_month, 1).strftime("%B %Y")

            from flights.crew_invites import (
                pending_claims_to_review,
                pending_invites_for_user,
            )
            from flights.shared_flight import pending_suggestions_to_review
            from models import CrewRole

            return render_template(
                "dashboard.html",
                crew_invites=pending_invites_for_user(session["user_id"]),
                crew_claims=pending_claims_to_review(session["user_id"]),
                flight_corrections=pending_suggestions_to_review(session["user_id"]),
                crew_roles=CrewRole,
                aircraft=aircraft,
                cover_photos=cover_photos,
                pending_reservations=pending_reservations,
                recent_flights=recent_flights,
                recent_pilot_entries=recent_pilot_entries,
                dash_track_rows=dash_track_rows,
                openaip_key=openaip_key,
                hours_this_month=hours_this_month,
                flights_this_month=flights_this_month,
                maintenance_alerts=maintenance_alerts,
                urgent_maintenance=urgent_maintenance,
                grounding_snags=grounding_snags,
                open_other_snags=open_other_snags,
                aircraft_status=aircraft_status,
                triggers=triggers,
                pilot_currency=pilot_currency,
                today=today,
                recency_stats_window=timedelta(days=_STATS_WINDOW_DAYS),
                res_7d=res_7d,
                res_30d=res_30d,
                cal_weeks=cal_weeks,
                cal_day_events=cal_day_events,
                cal_month_name=cal_month_name,
                cal_year=cal_year,
                cal_month=cal_month,
                cal_prev_year=cal_prev_year,
                cal_prev_month=cal_prev_month,
                cal_next_year=cal_next_year,
                cal_next_month=cal_next_month,
                ReservationStatus=ReservationStatus,
            )
        return render_template("welcome.html")

    @app.route("/not-yet-implemented")
    def not_yet_implemented() -> ResponseReturnValue:
        # No text from the link: it was shown in bold on this site, so a
        # crafted link could display any message as if from the instance.
        return render_template("not_yet_implemented.html"), 501

    @app.route("/set-language/<lang>")
    def set_language(lang: str) -> ResponseReturnValue:
        from flask import abort
        from utils import cross_site_request  # pyright: ignore[reportMissingImports]

        if lang not in SUPPORTED_LOCALES:
            abort(400)
        if cross_site_request():
            return _bare_redirect("/")
        if session.get("user_id") and not session.get("demo_slot_id"):
            from models import User

            user = db.session.get(User, session["user_id"])
            if user:
                user.language = lang
                db.session.commit()
            else:
                session["language"] = (
                    lang  # stale user_id (e.g. setup wizard) — fall back to session
                )
        else:
            session["language"] = lang
        next_url = request.args.get("next", "").strip()
        next_url = next_url.replace(
            "\\", ""
        )  # browsers treat \ as /; strip before parsing
        parsed_next = urlparse(next_url)
        if (
            not next_url
            or parsed_next.netloc
            or parsed_next.scheme
            or not next_url.startswith("/")
            or next_url.startswith("//")
        ):
            next_url = "/"
        return _bare_redirect(next_url)

    @app.route("/set-theme/<theme>")
    def set_theme(theme: str) -> ResponseReturnValue:
        from flask import abort
        from utils import cross_site_request  # pyright: ignore[reportMissingImports]

        if theme not in ("light", "dark", "system"):
            abort(400)
        if cross_site_request():
            return _bare_redirect("/")
        if session.get("user_id") and not session.get("demo_slot_id"):
            from models import User

            user = db.session.get(User, session["user_id"])
            if user:
                user.theme = None if theme == "system" else theme
                db.session.commit()
            else:
                session["theme"] = theme
        else:
            session["theme"] = theme
        next_url = request.args.get("next", "").strip()
        next_url = next_url.replace("\\", "")
        parsed_next = urlparse(next_url)
        if (
            not next_url
            or parsed_next.netloc
            or parsed_next.scheme
            or not next_url.startswith("/")
            or next_url.startswith("//")
        ):
            next_url = "/"
        return _bare_redirect(next_url)

    @app.route("/.well-known/security.txt")
    def security_txt() -> ResponseReturnValue:
        # RFC 9116: where to report a vulnerability. Expires is required and
        # must be under a year away, so it is always half a year from now.
        expires = (datetime.now(UTC) + timedelta(days=182)).strftime(
            "%Y-%m-%dT00:00:00Z"
        )
        body = (
            "Contact: https://github.com/e2jk/OpenHangar/security/advisories/new\n"
            f"Expires: {expires}\n"
            "Preferred-Languages: en, fr, nl\n"
            "Policy: https://github.com/e2jk/OpenHangar/security/policy\n"
        )
        return Response(body, mimetype="text/plain")

    @app.route("/robots.txt")
    def robots_txt() -> ResponseReturnValue:
        return send_from_directory(
            app.static_folder or "static", "robots.txt", mimetype="text/plain"
        )

    @app.route("/favicon.ico")
    def favicon() -> ResponseReturnValue:
        return send_from_directory(
            app.static_folder or "static", "favicon.svg", mimetype="image/svg+xml"
        )

    @app.route("/health")
    def health() -> ResponseReturnValue:
        # Liveness probe: proves the worker is up and routing. Deliberately does
        # NOT touch the database — a liveness check must not fail (and trigger a
        # restart) just because a dependency is down. See /health/ready below.
        return {"status": "ok"}, 200

    @app.route("/health/ready")
    def health_ready() -> ResponseReturnValue:
        # Readiness probe: confirms the database is reachable. Reserved for the
        # in-container Docker healthcheck. Check the original socket peer as
        # well as the effective address, and never accept a forwarded probe:
        # forwarded client addresses must not grant loopback-only access.
        from flask import abort as _abort
        from sqlalchemy import text as _text
        from sqlalchemy.exc import SQLAlchemyError

        peer = request.environ.get("werkzeug.proxy_fix.orig", {}).get(
            "REMOTE_ADDR", request.remote_addr
        )
        forwarded = any(
            name in request.headers
            for name in (
                "Forwarded",
                "X-Forwarded-For",
                "X-Forwarded-Host",
                "X-Forwarded-Proto",
                "X-Forwarded-Port",
                "X-Forwarded-Prefix",
            )
        )
        if peer not in ("127.0.0.1", "::1") or forwarded:
            _abort(404)
        try:
            db.session.execute(_text("SELECT 1"))
        except SQLAlchemyError:
            db.session.rollback()
            return {"status": "degraded", "database": "down"}, 503
        return {"status": "ready"}, 200

    @app.cli.command("check-empty-db")
    def check_empty_db_command() -> None:
        """Exit 0 if the database has no user data, 1 if it does (restore safety check)."""

        from models import User  # pyright: ignore[reportMissingImports]
        from sqlalchemy.exc import (
            ProgrammingError,  # pyright: ignore[reportMissingImports]
        )

        try:
            count = User.query.count()
        except ProgrammingError:
            # Schema not initialised (table missing) — treat as empty.
            print("Database is empty.")
            return
        if count == 0:
            print("Database is empty.")
        else:
            print(f"Database has {count} user(s) — not empty.", file=sys.stderr)
            sys.exit(1)

    @app.cli.command("restore-backup")
    @click.argument("archive_path")
    @click.option(
        "--identity-stdin", is_flag=True, help="Read an age private key from stdin."
    )
    def restore_backup_command(archive_path: str, identity_stdin: bool) -> None:
        """Restore a backup archive into the current empty database."""
        import io
        import tempfile
        import zipfile

        from flask import current_app  # pyright: ignore[reportMissingImports]
        from models import User  # pyright: ignore[reportMissingImports]
        from services.backup_age import AGE_MAGIC, BackupAgeError, decrypt
        from services.backup_format import (  # pyright: ignore[reportMissingImports]
            BackupArchiveError,
            parse_backup_archive,
        )

        # ── safety: refuse if DB already has data ─────────────────────────────
        if User.query.count() > 0:
            print(
                "ERROR: Database is not empty. Restore refused to prevent data loss.",
                file=sys.stderr,
            )
            sys.exit(1)

        zip_source: BinaryIO
        # Detect age by its header rather than trusting the filename.
        with open(archive_path, "rb") as fh:
            is_age = fh.read(len(AGE_MAGIC)) == AGE_MAGIC
            fh.seek(0)
            if is_age:
                if identity_stdin:
                    identity = sys.stdin.read(4097)
                else:
                    identity = click.prompt("Age private key", hide_input=True)
                if len(identity) > 4096:
                    raise click.ClickException("The age private key is too long.")
                zip_source = click.get_current_context().with_resource(
                    tempfile.TemporaryFile()  # noqa: SIM115 -- owned by the Click context
                )
                try:
                    decrypt(fh, zip_source, identity)
                except BackupAgeError as exc:
                    raise click.ClickException(
                        "Age decryption failed. Check the private key and archive."
                    ) from exc
                finally:
                    del identity
                zip_source.seek(0)
            else:
                payload = fh.read()

        if not is_age:
            # Use only OPENHANGAR_RESTORE_ENCRYPTION_KEY for decryption — never fall
            # back to OPENHANGAR_BACKUP_ENCRYPTION_KEY, which may be set to a
            # different key (e.g. the dev backup key) and would silently fail with a
            # wrong-key decryption error instead of prompting for the correct key.
            encryption_key_raw = os.environ.get("OPENHANGAR_RESTORE_ENCRYPTION_KEY", "")
            if encryption_key_raw:
                from config.routes import (
                    _derive_key,  # pyright: ignore[reportMissingImports]
                )
                from cryptography.hazmat.primitives.ciphers.aead import (
                    AESGCM,  # pyright: ignore[reportMissingImports]
                )

                key = _derive_key(encryption_key_raw)
                nonce, ct = payload[:12], payload[12:]
                try:
                    zip_bytes = AESGCM(key).decrypt(nonce, ct, None)
                except Exception as exc:  # noqa: BLE001 -- wrong key surfaces as various crypto/zip errors
                    print(
                        f"ERROR: Decryption failed — wrong key? ({exc})",
                        file=sys.stderr,
                    )
                    sys.exit(1)
            else:
                if str(archive_path).endswith(".enc"):
                    print(
                        "ERROR: Archive is encrypted (.enc) but no decryption key is available.\n"
                        "       Set OPENHANGAR_RESTORE_ENCRYPTION_KEY (recommended for cross-\n"
                        "       environment restores) or use the restore script's --key-file\n"
                        "       option or interactive prompt.",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                zip_bytes = payload

            zip_source = io.BytesIO(zip_bytes)

        try:
            metadata, sql_bytes, upload_entries = parse_backup_archive(zip_source)
        except BackupArchiveError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            sys.exit(1)

        # ── version check ─────────────────────────────────────────────────────
        backup_alembic = metadata.get("alembic_head") or "unknown"
        backup_version = metadata.get("app_version", "unknown")
        current_version = os.environ.get("OPENHANGAR_VERSION", "development")
        print(f"Backup:  version={backup_version}  alembic={backup_alembic}")
        print(f"Current: version={current_version}")

        if backup_alembic != "unknown":
            try:
                from alembic.script import (
                    ScriptDirectory,  # pyright: ignore[reportMissingImports]
                )
                from flask_migrate import (
                    Migrate as _Migrate,  # pyright: ignore[reportMissingImports]
                )

                _m = _Migrate(current_app, db)
                scripts = ScriptDirectory.from_config(_m.get_config())
                known = {s.revision for s in scripts.walk_revisions()}
                if backup_alembic not in known:
                    print(
                        f"ERROR: Backup Alembic revision '{backup_alembic}' is not in "
                        "this container's migration chain. Restore a container version "
                        "that knows this migration.",
                        file=sys.stderr,
                    )
                    sys.exit(1)
            except Exception as exc:  # noqa: BLE001 -- best-effort compatibility check, continue restore either way
                print(f"WARNING: Could not verify Alembic compatibility: {exc}")

        # ── drop schema + restore SQL dump ────────────────────────────────────
        database_url = current_app.config.get("SQLALCHEMY_DATABASE_URI", "")
        if not database_url.startswith("postgresql"):
            print(
                f"ERROR: Only PostgreSQL is supported for restore (got: {database_url!r})",
                file=sys.stderr,
            )
            sys.exit(1)

        # ── restore uploaded files ────────────────────────────────────────────
        # Snapshot existing uploads with the current settings before replacing
        # the database, which may itself restore a different recipient list.
        import shutil as _shutil

        upload_folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
        backup_folder = current_app.config.get("BACKUP_FOLDER", "/data/backups")
        os.makedirs(upload_folder, exist_ok=True)
        os.makedirs(backup_folder, exist_ok=True)

        from services.safe_paths import regular_files

        # Links are left out: the snapshot never copies a file from outside.
        _existing = list(regular_files(upload_folder))
        if _existing:
            from config.routes import (
                _backup_recipient_config,
                _derive_key,
                _encrypt_bytes,
            )
            from services.backup_age import encrypt, parse_recipients

            recipient_config, _ = _backup_recipient_config()
            legacy_key = (
                "" if recipient_config else _env_or_file("BACKUP_ENCRYPTION_KEY")
            )
            extension = (
                ".zip.age" if recipient_config else ".zip.enc" if legacy_key else ".zip"
            )
            timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            snapshot = os.path.join(
                backup_folder, f"uploads_pre_restore_{timestamp}{extension}"
            )

            with tempfile.TemporaryFile(dir=backup_folder) as source:
                with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
                    for path in _existing:
                        archive.write(
                            path, arcname=os.path.relpath(path, upload_folder)
                        )
                source.seek(0)
                if recipient_config:
                    with zipfile.ZipFile(source) as archive:
                        if archive.testzip() is not None:
                            raise click.ClickException(
                                "The pre-restore uploads snapshot failed validation."
                            )
                    source.seek(0)
                with tempfile.NamedTemporaryFile(
                    dir=backup_folder, prefix=".snapshot-", delete=False
                ) as target:
                    temporary_path = target.name
                    try:
                        if recipient_config:
                            encrypt(
                                source,
                                cast(BinaryIO, target),
                                parse_recipients(recipient_config),
                            )
                        elif legacy_key:
                            target.write(
                                _encrypt_bytes(source.read(), _derive_key(legacy_key))
                            )
                        else:
                            _shutil.copyfileobj(source, target)
                        target.flush()
                        os.fsync(target.fileno())
                        os.replace(temporary_path, snapshot)
                    except BackupAgeError as exc:
                        raise click.ClickException(
                            "Could not encrypt the pre-restore uploads snapshot."
                        ) from exc
                    finally:
                        if os.path.exists(temporary_path):
                            os.unlink(temporary_path)

            print(
                f"WARNING: {len(_existing)} pre-existing upload file(s) snapshotted to {snapshot}."
            )
            if recipient_config:
                print(
                    "Restoring this snapshot requires the backup private key, which is not on the server."
                )
            elif legacy_key:
                print("Snapshot encrypted with OPENHANGAR_BACKUP_ENCRYPTION_KEY.")

        print(
            "Dropping existing schema and restoring from backup (this may take a minute)..."
        )
        try:
            _drop_and_restore_schema(database_url, sql_bytes)
        except RuntimeError as exc:
            print(f"ERROR: psql restore failed:\n{exc}", file=sys.stderr)
            sys.exit(1)

        for _item in os.scandir(upload_folder):
            # A linked folder is removed as a link, never emptied through it.
            if _item.is_dir(follow_symlinks=False):
                _shutil.rmtree(_item.path, ignore_errors=True)
            else:
                os.unlink(_item.path)

        if upload_entries:
            upload_root = os.path.realpath(upload_folder)
            with zipfile.ZipFile(zip_source) as zf:
                for entry in upload_entries:
                    # entry is e.g. "uploads/tenant/OO-REG/photos/01-abc.jpg"
                    rel = entry[len("uploads/") :]
                    if not rel:
                        continue  # skip the bare "uploads/" directory entry
                    dest = os.path.join(upload_folder, rel)
                    dest_real = os.path.realpath(dest)
                    if dest_real != upload_root and not dest_real.startswith(
                        upload_root + os.sep
                    ):
                        print(
                            f"ERROR: Archive entry {entry!r} resolves outside the "
                            "upload folder — refusing to restore (corrupted or "
                            "tampered archive).",
                            file=sys.stderr,
                        )
                        sys.exit(1)
                    if entry.endswith("/"):
                        # A folder entry (a zip re-packed by another tool):
                        # opening it as a file failed after the database had
                        # already been replaced, leaving a half restore.
                        os.makedirs(dest, exist_ok=True)
                        continue
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    with open(dest, "wb") as fh:
                        fh.write(zf.read(entry))
            print(f"Restored {len(upload_entries)} uploaded file(s).")
        else:
            print("Backup contains no uploaded files; upload folder cleared.")

        print("Restore complete.")

    @app.cli.command("backup-now")
    def backup_now_command() -> None:

        from config.routes import run_backup

        try:
            record = run_backup()
            print(
                f"Backup OK: {record.filename} ({record.size_bytes} bytes, sha256={record.sha256})"
            )
        except RuntimeError as exc:
            print(f"Backup FAILED: {exc}")
            sys.exit(1)

    @app.cli.command("clean-photos")
    @click.option("--apply", is_flag=True, help="Re-encode; without it, only report.")
    @click.option(
        "--keep-originals",
        is_flag=True,
        help="Move the originals to _trash/ instead of deleting them.",
    )
    def clean_photos_command(apply: bool, keep_originals: bool) -> None:
        """Re-encode stored aircraft and flight photos without EXIF/GPS."""
        from services.photo_reencode import reencode

        report = reencode(
            app.config["UPLOAD_FOLDER"], apply=apply, keep_originals=keep_originals
        )
        for label, items in (
            (
                "Re-encoded" if apply else "To re-encode (run with --apply)",
                report.cleaned or report.to_clean,
            ),
            (
                "Cannot be decoded (HEIC, GIF or damaged) — replace by hand",
                report.unreadable,
            ),
            ("Missing from disk", report.missing),
        ):
            print(f"{label}: {len(items)}")
            for item in items:
                print(f"  {item}")
        print(f"Already clean: {len(report.clean)}")

    # Flask CLI command used by demo/refresh.sh to drop and recreate the schema.
    # Only works in demo mode — production uses Alembic migrations.
    @app.cli.command("reset-db")
    def reset_db_command() -> None:
        if flask_env != "demo":
            print("reset-db is only available in demo mode. Aborting.")
            return
        from models import reset_schema

        reset_schema(db)
        print("Database schema reset.")

    # Flask CLI command used by demo/refresh.sh to wipe and reseed demo slots
    @app.cli.command("seed-demo")
    def seed_demo_command() -> None:
        from demo_seed import seed as demo_seed

        demo_seed()
        print("Demo slots reseeded.")

        # Re-apply env-var settings wiped by reset-db
        openaip_key = _env_or_file("OPENAIP_API_KEY").strip()
        if openaip_key:
            from models import AppSetting

            setting = db.session.get(AppSetting, "openaip_api_key")
            if setting is None:
                db.session.add(AppSetting(key="openaip_api_key", value=openaip_key))
            else:
                setting.value = openaip_key
            db.session.commit()
            print("Environment settings applied.")

    # Only run against a real PostgreSQL database (sqlite = dev/test), and only
    # when called from a long-running server process — not from init scripts such
    # as docker-init-db.py that run migrations before the schema exists.
    if (
        "sqlite" not in app.config.get("SQLALCHEMY_DATABASE_URI", "")
        and not os.environ.get("OPENHANGAR_SKIP_BACKGROUND_THREADS")
        and not _is_one_off_cli_command()
    ):
        # Only a production deployment is ever actually upgraded in place, so
        # only there does checking for updates mean anything. Demo wipes and
        # recreates its schema every few hours (see demo/refresh.sh) --
        # checking there just adds a recurring app_settings race against
        # reset-db's DROP/CREATE SCHEMA window -- and development/test runs
        # are never the thing being "upgraded".
        if flask_env == "production":
            from services.version_service import (
                start_version_check_thread,  # pyright: ignore[reportMissingImports]
            )

            start_version_check_thread(app)
        from sync_watcher import (
            start_sync_watcher,  # pyright: ignore[reportMissingImports]
        )

        start_sync_watcher(app)
        if os.environ.get("OPENHANGAR_ENV", "production") == "production":
            _start_easa_sync_scheduler(app)
            _start_notification_scheduler(app)
            from services.backup_scheduler import (
                start_backup_scheduler,  # pyright: ignore[reportMissingImports]
            )

            start_backup_scheduler(app)
            import threading

            from services.notification_service import (
                send_welcome_email_if_needed,  # pyright: ignore[reportMissingImports]
            )

            threading.Thread(
                target=send_welcome_email_if_needed,
                args=(app,),
                daemon=True,
                name="welcome-email",
            ).start()

    if (
        os.environ.get("WERKZEUG_RUN_MAIN") == "true"
        and os.environ.get("OPENHANGAR_ENV", "production") == "development"
        and os.environ.get("OPENHANGAR_SW_ENABLED", "").lower() in ("1", "true", "yes")
    ):
        print("OPENHANGAR_SW_ENABLED: service worker active in debug mode", flush=True)

    _validate_config(app)
    hops = app.config["PROXY_HOPS"]
    if hops:
        app.wsgi_app = ProxyFix(  # type: ignore[method-assign]
            app.wsgi_app, x_for=hops, x_proto=hops, x_host=hops
        )
    return app


def _session_lifetime_days() -> int | None:
    """OPENHANGAR_SESSION_LIFETIME_DAYS (default 30), None when it is not a
    whole number of days from 1 to 3650: a typo used to stop the app with a
    raw traceback, and 0 or less expired every login at once."""
    raw = os.environ.get("OPENHANGAR_SESSION_LIFETIME_DAYS", "30").strip()
    try:
        days = int(raw)
    except ValueError:
        return None
    return days if 1 <= days <= 3650 else None


def _validate_config(app: Flask) -> None:
    """Collect and report all configuration problems at once rather than one at a time."""
    errors: list[str] = []
    if _session_lifetime_days() is None:
        errors.append(
            "OPENHANGAR_SESSION_LIFETIME_DAYS must be a whole number of days "
            "from 1 to 3650 (got "
            f"{os.environ.get('OPENHANGAR_SESSION_LIFETIME_DAYS', '')!r})"
        )

    # OPENHANGAR_SECRET_KEY: minimum length (existence and placeholder already checked above)
    secret = app.config.get("SECRET_KEY", "")
    if secret and len(secret) < 32:
        errors.append(
            f"OPENHANGAR_SECRET_KEY is too short ({len(secret)} chars, minimum 32). "
            "Generate one with: openssl rand -hex 32"
        )

    # OPENHANGAR_BACKUP_ENCRYPTION_KEY: never the example value from
    # docker/.env.example or the Raspberry Pi compose file — a key published in
    # the repository would protect nothing (backups hold TOTP secrets too).
    backup_key = _env_or_file("BACKUP_ENCRYPTION_KEY") or ""
    if "change" in backup_key.lower():
        errors.append(
            "OPENHANGAR_BACKUP_ENCRYPTION_KEY appears to be a placeholder value. "
            "Generate a real key with: openssl rand -hex 32 (keep the old one to "
            "restore backups made with it)"
        )

    # OPENHANGAR_ENV: must be one of the known values when set
    _raw_env = os.environ.get("OPENHANGAR_ENV", "")
    if _raw_env and _raw_env not in ("production", "development", "test", "demo"):
        errors.append(
            f"OPENHANGAR_ENV must be one of: production, development, test, demo "
            f"(got {_raw_env!r})"
        )

    # Retain one trusted proxy by default for existing Traefik installations.
    raw_hops = os.environ.get("OPENHANGAR_PROXY_HOPS", "1").strip()
    proxy_hops = 0
    try:
        proxy_hops = int(raw_hops)
        if proxy_hops < 0:
            raise ValueError
    except ValueError:
        errors.append(
            "OPENHANGAR_PROXY_HOPS must be a non-negative integer (0 for direct access)"
        )

    raw_hosts = os.environ.get("OPENHANGAR_TRUSTED_HOSTS", "").strip()
    trusted_hosts = (
        [host.strip() for host in raw_hosts.split(",")] if raw_hosts else None
    )
    if trusted_hosts and any(
        not host or any(c.isspace() or c in "/\\@*?#" for c in host)
        for host in trusted_hosts
    ):
        errors.append(
            "OPENHANGAR_TRUSTED_HOSTS must be a comma-separated host list, without URLs or wildcards (use a leading dot for subdomains)"
        )

    # OPENHANGAR_MAX_UPLOAD_BYTES: must be a plain positive integer when set
    _raw_max = os.environ.get("OPENHANGAR_MAX_UPLOAD_BYTES", "")
    _validated_max: int | None = None
    if _raw_max:
        try:
            _parsed = int(_raw_max)
            if _parsed <= 0:
                errors.append("OPENHANGAR_MAX_UPLOAD_BYTES must be a positive integer")
            else:
                _validated_max = _parsed
        except ValueError:
            errors.append(
                f"OPENHANGAR_MAX_UPLOAD_BYTES must be a plain integer (bytes), got {_raw_max!r}. "
                "Example: 52428800 for 50 MB."
            )

    # OPENHANGAR_SYNC_SCAN_INTERVAL: must be a positive integer when set
    _raw_interval = os.environ.get("OPENHANGAR_SYNC_SCAN_INTERVAL", "")
    if _raw_interval:
        try:
            _parsed_interval = int(_raw_interval)
            if _parsed_interval <= 0:
                errors.append(
                    "OPENHANGAR_SYNC_SCAN_INTERVAL must be a positive integer (seconds)"
                )
        except ValueError:
            errors.append(
                f"OPENHANGAR_SYNC_SCAN_INTERVAL must be a plain integer (seconds), got {_raw_interval!r}. "
                "Example: 60"
            )

    # OPENHANGAR_DATABASE_URL: production deployments must use PostgreSQL
    db_url = app.config.get("SQLALCHEMY_DATABASE_URI", "")
    flask_env = os.environ.get("OPENHANGAR_ENV", "production")
    if (
        "sqlite" not in db_url
        and flask_env not in ("development", "test")
        and not db_url.startswith(("postgresql://", "postgresql+psycopg://"))
    ):
        scheme = db_url.split("://")[0] if "://" in db_url else db_url[:20]
        errors.append(
            f"OPENHANGAR_DATABASE_URL scheme {scheme!r} is not supported in production. "
            "Use 'postgresql://'."
        )

    # OPENHANGAR_BACKUP_ENCRYPTION_KEY / OPENHANGAR_RESTORE_ENCRYPTION_KEY:
    # whitespace-only values are likely a misconfiguration.
    enc_key = _env_or_file("BACKUP_ENCRYPTION_KEY")
    if enc_key and not enc_key.strip():
        errors.append(
            "OPENHANGAR_BACKUP_ENCRYPTION_KEY is set but contains only whitespace. "
            "Either provide a real key or leave the variable unset."
        )
    restore_enc_key = os.environ.get("OPENHANGAR_RESTORE_ENCRYPTION_KEY", "")
    if restore_enc_key and not restore_enc_key.strip():
        errors.append(
            "OPENHANGAR_RESTORE_ENCRYPTION_KEY is set but contains only whitespace. "
            "Either provide a real key or leave the variable unset."
        )

    # OPENHANGAR_SMTP_PORT: must be an integer in valid port range when set
    _raw_smtp_port = os.environ.get("OPENHANGAR_SMTP_PORT", "")
    if _raw_smtp_port:
        try:
            _smtp_port_val = int(_raw_smtp_port)
            if not (1 <= _smtp_port_val <= 65535):
                errors.append(
                    f"OPENHANGAR_SMTP_PORT must be between 1 and 65535, got {_raw_smtp_port!r}"
                )
        except ValueError:
            errors.append(
                f"OPENHANGAR_SMTP_PORT must be an integer, got {_raw_smtp_port!r}"
            )

    # OPENHANGAR_DEMO_BUSY_WINDOW_MINUTES: must be a positive integer when set
    _raw_busy = os.environ.get("OPENHANGAR_DEMO_BUSY_WINDOW_MINUTES", "")
    if _raw_busy:
        try:
            if int(_raw_busy) <= 0:
                errors.append(
                    "OPENHANGAR_DEMO_BUSY_WINDOW_MINUTES must be a positive integer"
                )
        except ValueError:
            errors.append(
                f"OPENHANGAR_DEMO_BUSY_WINDOW_MINUTES must be a plain integer (minutes), "
                f"got {_raw_busy!r}"
            )

    # OPENHANGAR_NOTIFICATION_TIME: optional, but must be valid HH:MM when set
    _raw_notif_time = os.environ.get("OPENHANGAR_NOTIFICATION_TIME", "")
    if _raw_notif_time:
        try:
            _parse_notification_time()
        except ValueError as exc:
            errors.append(str(exc))

    # OPENHANGAR_BACKUP_* scheduling/retention vars: optional, validated when set
    from services.backup_scheduler import (  # pyright: ignore[reportMissingImports]
        parse_auto_upgrade_enabled,
        parse_backup_keep,
        parse_backup_keep_days,
        parse_backup_keep_months,
        parse_backup_keep_weeks,
        parse_backup_retention,
        parse_backup_time,
    )

    for _backup_parser in (
        parse_backup_time,
        parse_backup_keep,
        parse_backup_retention,
        parse_backup_keep_days,
        parse_backup_keep_weeks,
        parse_backup_keep_months,
        parse_auto_upgrade_enabled,
    ):
        try:
            _backup_parser()
        except ValueError as exc:
            errors.append(str(exc))

    # OPENHANGAR_AUTO_UPGRADE: requires scheduled backups AND the upgrade dir
    # to be configured — an automatic upgrade must never run without a
    # scheduled backup to fall back on.
    try:
        if parse_auto_upgrade_enabled():
            if not os.environ.get("OPENHANGAR_BACKUP_TIME", "").strip():
                errors.append(
                    "OPENHANGAR_AUTO_UPGRADE is enabled but OPENHANGAR_BACKUP_TIME "
                    "is not set — automatic upgrades run right after the scheduled "
                    "backup, so a backup schedule must be configured first."
                )
            if not os.environ.get("OPENHANGAR_UPGRADE_DIR", "").strip():
                errors.append(
                    "OPENHANGAR_AUTO_UPGRADE is enabled but OPENHANGAR_UPGRADE_DIR "
                    "is not set — automatic upgrades need the upgrade directory "
                    "configured (see docs/self-hosting.md#one-click-upgrades-optional)."
                )
    except ValueError:
        pass  # already reported by the loop above

    # OPENHANGAR_ALERT_NTFY_TOPIC_URL: must be an http(s) URL when set
    _ntfy_url = os.environ.get("OPENHANGAR_ALERT_NTFY_TOPIC_URL", "").strip()
    if _ntfy_url and not _ntfy_url.startswith(("http://", "https://")):
        errors.append(
            f"OPENHANGAR_ALERT_NTFY_TOPIC_URL must start with http:// or https://, "
            f"got {_ntfy_url!r}"
        )

    # OPENHANGAR_ALERT_EMAIL_TO: must look like an email address when set,
    # and SMTP must be configured for delivery to be possible
    _alert_email = os.environ.get("OPENHANGAR_ALERT_EMAIL_TO", "").strip()
    if _alert_email:
        if "@" not in _alert_email:
            errors.append(
                f"OPENHANGAR_ALERT_EMAIL_TO must be a valid email address, "
                f"got {_alert_email!r}"
            )
        elif not os.environ.get("OPENHANGAR_SMTP_HOST", "").strip():
            errors.append(
                "OPENHANGAR_ALERT_EMAIL_TO is set but OPENHANGAR_SMTP_HOST is not configured — "
                "alert emails cannot be delivered"
            )

    # OPENHANGAR_ALERT_WEBHOOK_URL: must be an http(s) URL when set
    _webhook_url = os.environ.get("OPENHANGAR_ALERT_WEBHOOK_URL", "").strip()
    if _webhook_url and not _webhook_url.startswith(("http://", "https://")):
        errors.append(
            f"OPENHANGAR_ALERT_WEBHOOK_URL must start with http:// or https://, "
            f"got {_webhook_url!r}"
        )

    # OPENHANGAR_EMAIL_SUBJECT_PREFIX: true/false-like, or a short custom prefix
    _raw_subject_prefix = os.environ.get("OPENHANGAR_EMAIL_SUBJECT_PREFIX", "")
    if _raw_subject_prefix and not _raw_subject_prefix.strip():
        errors.append(
            "OPENHANGAR_EMAIL_SUBJECT_PREFIX is set but contains only whitespace. "
            "Use true/false, or a custom prefix, or leave the variable unset."
        )
    elif (
        _raw_subject_prefix.strip()
        and _raw_subject_prefix.strip().lower()
        not in ("true", "false", "1", "0", "yes", "no")
        and len(_raw_subject_prefix.strip()) > 16
    ):
        errors.append(
            f"OPENHANGAR_EMAIL_SUBJECT_PREFIX must be true/false (or 1/0, yes/no) or a "
            f"short custom prefix (max 16 characters), got {_raw_subject_prefix!r}"
        )

    if errors:
        bullet_list = "\n".join(f"  • {e}" for e in errors)
        raise RuntimeError(
            f"Configuration errors — fix before starting:\n{bullet_list}"
        )

    app.config["PROXY_HOPS"] = proxy_hops
    app.config["TRUSTED_HOSTS"] = trusted_hosts
    if _validated_max is not None:
        app.config["MAX_CONTENT_LENGTH"] = _validated_max


if __name__ == "__main__":  # pragma: no cover
    _debug = os.environ.get("OPENHANGAR_ENV") == "development"
    create_app().run(host="0.0.0.0", port=5000, debug=_debug)  # nosec B104
