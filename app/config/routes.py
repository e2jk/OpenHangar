"""
Configuration blueprint — backup management, email settings, and future config sections.
"""

import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import subprocess  # nosec B404
import tempfile
import threading
import urllib.error
import urllib.request
import zipfile
from collections import Counter
from datetime import UTC, date, datetime
from typing import Any, BinaryIO

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)  # pyright: ignore[reportMissingImports]
from flask.typing import ResponseReturnValue  # pyright: ignore[reportMissingImports]
from flask_babel import gettext as _  # pyright: ignore[reportMissingImports]
from flask_babel import ngettext
from init import _env_or_file  # pyright: ignore[reportMissingImports]
from models import AppSetting, BackupRecord, db  # pyright: ignore[reportMissingImports]
from utils import (  # pyright: ignore[reportMissingImports]
    DB_INT_MAX,
    absolute_url,
    activity,
    current_membership,
    db_id,
    libpq_target,
    login_required,
    months_back,
    require_instance_admin,
)

config_bp = Blueprint("config", __name__, url_prefix="/config")
log = logging.getLogger(__name__)


# ── helpers ───────────────────────────────────────────────────────────────────


def _derive_key(passphrase: str) -> bytes:
    """Derive a 32-byte AES key from a passphrase using HKDF-SHA256."""
    from cryptography.hazmat.primitives import (
        hashes,  # pyright: ignore[reportMissingImports]
    )
    from cryptography.hazmat.primitives.kdf.hkdf import (
        HKDF,  # pyright: ignore[reportMissingImports]
    )

    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"openhangar-backup-kdf-salt-v1",
        info=b"openhangar-backup-v1",
    ).derive(passphrase.encode())


def _encrypt_parts(plaintext: bytes, key: bytes) -> tuple[bytes, bytes]:
    """AES-256-GCM: (12-byte nonce, ciphertext with tag). The archive format
    is the two concatenated; keeping them apart lets a caller write them out
    without a third full-size copy."""
    import os as _os

    from cryptography.hazmat.primitives.ciphers.aead import (
        AESGCM,  # pyright: ignore[reportMissingImports]
    )

    nonce = _os.urandom(12)
    return nonce, AESGCM(key).encrypt(nonce, plaintext, None)


def _encrypt_bytes(plaintext: bytes, key: bytes) -> bytes:
    """Encrypt *plaintext* with AES-256-GCM, prepending the 12-byte nonce."""
    nonce, ct = _encrypt_parts(plaintext, key)
    return nonce + ct


def _get_alembic_head() -> str | None:
    """Return current Alembic revision from the DB, or None if unavailable.

    Checks the table exists first rather than letting the query fail: on
    PostgreSQL a failed query aborts the transaction, and the backup's own
    record written next in it would fail too (the demo builds its schema
    without Alembic, so it has no alembic_version table).
    """
    try:
        from sqlalchemy import inspect, text  # pyright: ignore[reportMissingImports]

        connection = db.session.connection()
        if not inspect(connection).has_table("alembic_version"):
            return None
        return connection.execute(
            text("SELECT version_num FROM alembic_version LIMIT 1")
        ).scalar()
    except Exception:  # noqa: BLE001 -- optional diagnostics probe, any driver/SQL error means "unknown"
        return None


def _parse_gatus_env() -> tuple[str, str, str | None] | None:
    """Return (base_url, endpoint_key, auth_header_or_None) from env vars, or None if not configured."""
    endpoint_url = os.environ.get("OPENHANGAR_GATUS_ENDPOINT_URL", "").rstrip("/")
    if not endpoint_url or "/endpoints/" not in endpoint_url:
        return None
    base_url, _, endpoint_key = endpoint_url.rpartition("/endpoints/")
    if not base_url or not endpoint_key:
        return None
    auth_header = _env_or_file("GATUS_AUTH_HEADER") or None
    return base_url, endpoint_key, auth_header


class BackupInProgressError(RuntimeError):
    """Another backup is being written right now (any process)."""


# One backup at a time, whichever way it was started (button, pre-upgrade,
# CLI, schedule): a process-local lock for threads, plus a PostgreSQL advisory
# lock for other workers/processes (see services/advisory_lock.py).
_BACKUP_THREAD_LOCK = threading.Lock()
_BACKUP_ADVISORY_LOCK_ID = 7283910461


def run_backup(*, dump_timeout: float | None = 120) -> BackupRecord:
    """
    Produce an encrypted ZIP backup of the PostgreSQL database and uploaded
    documents.

    The ZIP contains:
      - ``openhangar.sql``        — full pg_dump output
      - ``uploads/<filename>``   — every file from the uploads folder

    The ZIP is then AES-256-GCM encrypted and written to the backup folder.
    A ``BackupRecord`` row is committed and returned.

    Only one backup runs at a time; a concurrent call raises
    ``BackupInProgressError`` (a ``RuntimeError``) without writing anything.
    The archive appears under its final name only once complete (written to a
    hidden temporary file, then renamed), so an interrupted backup never looks
    like a valid one. Memory: the ZIP is built in a temporary file; encrypting
    it (one AES-GCM message, the archive format) needs the whole ZIP and its
    encrypted copy in memory at once — about twice the archive size.

    Raises ``RuntimeError`` on failure; the record is still committed with
    ``status='failed'`` so operators can see the attempt.
    """
    from services.advisory_lock import (  # pyright: ignore[reportMissingImports]
        advisory_lock_scope,
    )

    busy = _("Another backup is already running. Try again in a moment.")
    if not _BACKUP_THREAD_LOCK.acquire(blocking=False):
        raise BackupInProgressError(busy)
    try:
        with advisory_lock_scope(db, _BACKUP_ADVISORY_LOCK_ID) as acquired:
            if not acquired:
                raise BackupInProgressError(busy)
            return _run_backup_locked(dump_timeout=dump_timeout)
    finally:
        _BACKUP_THREAD_LOCK.release()


def _backup_recipient_config() -> tuple[str, bool]:
    from services.backup_age import RECIPIENT_SETTING

    environment = _env_or_file("BACKUP_RECIPIENT")
    if environment:
        return environment, True
    setting = db.session.get(AppSetting, RECIPIENT_SETTING)
    return (setting.value if setting and setting.value else ""), False


def _run_backup_locked(*, dump_timeout: float | None) -> BackupRecord:
    from services.backup_age import encrypt, parse_recipients
    from services.backup_format import validate_backup_zip

    backup_folder = current_app.config.get("BACKUP_FOLDER", "/data/backups")
    upload_folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    recipient_config, _ = _backup_recipient_config()
    encryption_key_raw = (
        "" if recipient_config else _env_or_file("BACKUP_ENCRYPTION_KEY")
    )
    database_url = current_app.config.get("SQLALCHEMY_DATABASE_URI", "")

    os.makedirs(backup_folder, exist_ok=True)

    now = datetime.now(UTC)
    # Second-resolution time plus a random part: two backups can never share
    # a name, even when started in the same second.
    ts = now.strftime("%Y%m%dT%H%M%SZ")
    app_version = os.environ.get("OPENHANGAR_VERSION", "development")
    archive_ext = ".zip.age" if recipient_config else ".zip.enc"
    filename = (
        f"openhangar_backup_{ts}_{secrets.token_hex(3)}_{app_version}{archive_ext}"
    )
    path = os.path.join(backup_folder, filename)
    alembic_head = _get_alembic_head()
    metadata = {
        "app_version": app_version,
        "alembic_head": alembic_head,
        "created_at": now.isoformat(),
    }

    record = BackupRecord(
        filename=filename,
        path=path,
        status="failed",
        app_version=app_version,
        alembic_head=alembic_head,
    )
    db.session.add(record)
    db.session.flush()  # get an id without committing

    # Hidden temporary files in the backup folder itself (same filesystem, so
    # the final rename is atomic), readable by the app's user only (the
    # archive holds the whole database); removed whatever happens.
    zip_tmp = os.path.join(backup_folder, f".{filename}.zip.partial")
    out_tmp = zip_tmp
    try:
        with tempfile.TemporaryFile(dir=backup_folder) as dump:
            _pg_dump(database_url, dump, timeout=dump_timeout)
            dump.seek(0)
            with (
                _private_new_file(zip_tmp) as raw,
                zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as zf,
            ):
                with zf.open("openhangar.sql", "w", force_zip64=True) as sql:
                    shutil.copyfileobj(dump, sql, length=1024 * 1024)
                zf.writestr("metadata.json", json.dumps(metadata, indent=2))
                _add_uploads_to_zip(zf, upload_folder)

        digest = hashlib.sha256()
        if recipient_config:
            recipients = parse_recipients(recipient_config)
            out_tmp = os.path.join(backup_folder, f".{filename}.partial")
            with open(zip_tmp, "rb") as source, _private_new_file(out_tmp) as target:
                validate_backup_zip(source)
                source.seek(0)
                encrypt(source, target, recipients)
            with open(out_tmp, "rb") as encrypted:
                for chunk in iter(lambda: encrypted.read(1024 * 1024), b""):
                    digest.update(chunk)
                os.fsync(encrypted.fileno())
            size = os.path.getsize(out_tmp)
        elif encryption_key_raw:
            log.warning(
                "Backup used deprecated AES-GCM because no age recipient is configured"
            )
            key = _derive_key(encryption_key_raw)
            with open(zip_tmp, "rb") as fh:
                nonce, ciphertext = _encrypt_parts(fh.read(), key)
            out_tmp = os.path.join(backup_folder, f".{filename}.partial")
            with _private_new_file(out_tmp) as fh:
                for part in (nonce, ciphertext):
                    fh.write(part)
                    digest.update(part)
                fh.flush()
                os.fsync(fh.fileno())
            size = len(nonce) + len(ciphertext)
            del ciphertext
        else:
            log.warning(
                "OPENHANGAR_BACKUP_ENCRYPTION_KEY not set — backup is unencrypted"
            )
            with open(zip_tmp, "rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    digest.update(chunk)
                os.fsync(fh.fileno())
            size = os.path.getsize(zip_tmp)

        os.replace(out_tmp, path)  # complete archive, under its final name

        meta_path = path.removesuffix(archive_ext) + ".meta"
        with _private_new_file(meta_path, text=True, replace=True) as fh:
            json.dump(metadata, fh, indent=2)

        record.size_bytes = size
        record.sha256 = digest.hexdigest()
        record.status = "ok"
    except Exception as exc:
        log.error("Backup failed: %s", exc)
        db.session.commit()
        raise RuntimeError(str(exc)) from exc
    finally:
        for leftover in {zip_tmp, out_tmp}:
            with contextlib.suppress(FileNotFoundError):
                os.remove(leftover)

    db.session.commit()
    return record


def _add_uploads_to_zip(zf: zipfile.ZipFile, upload_folder: str) -> None:
    """Add every file in *upload_folder* into the ZIP under ``uploads/``, preserving subdirs.

    Except the working folders of imports in progress and the map tile cache
    (upload_layout's NOT_BACKED_UP_DIRNAMES): a temporary copy of an uploaded
    spreadsheet or GPS log, left there by an import abandoned halfway, or a
    downloaded map tile, isn't data worth restoring.
    """
    from services.safe_paths import regular_files  # pyright: ignore[reportMissingImports]
    from services.upload_layout import (  # pyright: ignore[reportMissingImports]
        NOT_BACKED_UP_DIRNAMES,
    )

    if not os.path.isdir(upload_folder):
        return
    # Symbolic links are left out: a backup never copies a file from
    # outside the uploads folder (services/safe_paths).
    for full_path in regular_files(
        upload_folder, skip_top_dirs=frozenset(NOT_BACKED_UP_DIRNAMES)
    ):
        rel_path = os.path.relpath(full_path, upload_folder)
        zf.write(full_path, arcname=f"uploads/{rel_path}")


def _private_new_file(path: str, *, text: bool = False, replace: bool = False) -> Any:
    """Open a new file readable and writable by its owner only (0600): a
    backup used to get the default 0644, readable by any user of the host on
    the bind-mounted folder."""
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if replace else os.O_EXCL)
    return os.fdopen(os.open(path, flags, 0o600), "w" if text else "wb")


def _pg_dump(
    database_url: str, output: BinaryIO, *, timeout: float | None = 120
) -> None:
    """Write pg_dump output directly to a private file."""
    env = os.environ.copy()
    if database_url.startswith("postgresql"):
        libpq_url, password_env = libpq_target(database_url)
        env.update(password_env)
        env["DATABASE_URL"] = libpq_url
        cmd = [
            "pg_dump",
            "--no-password",
            "--no-owner",  # omit ALTER … OWNER TO: role names are environment-specific
            "--no-acl",  # omit GRANT/REVOKE: privileges are managed by the app, not the DB
            libpq_url,
        ]
    else:
        raise RuntimeError(f"Unsupported database URL scheme: {database_url!r}")

    result = subprocess.run(  # nosec B603  # fixed list, no shell, DB URL from server config
        cmd,
        stdout=output,
        stderr=subprocess.PIPE,
        env=env,
        timeout=timeout,
        check=False,  # returncode checked explicitly below
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode(errors="replace"))


# ── views ─────────────────────────────────────────────────────────────────────


@config_bp.before_request
def _block_in_demo() -> None:
    if os.environ.get("OPENHANGAR_ENV") == "demo":
        abort(403)
    if session.get("user_id"):
        # All logged-in users may manage their own notification preferences
        if request.endpoint == "config.notification_preferences":
            return
        from models import Role, User  # pyright: ignore[reportMissingImports]
        from utils import current_user_role  # pyright: ignore[reportMissingImports]

        user = db.session.get(User, session["user_id"])
        # Instance admins always pass — they may not have a tenant role
        if user and user.is_instance_admin:
            return
        if current_user_role() not in (Role.ADMIN, Role.OWNER):
            abort(403)


def _start_stale_data_checks(tenant_id: int) -> None:
    """The Configuration page shows how many data checks are open: when a
    flight changed since they were last checked, start a check in the
    background now, so it is usually done by the time the Data checks page
    is opened (instead of that page saying the checks are running)."""
    from services.data_check_runner import start, status
    from services.data_checks import needs_refresh

    if status(tenant_id) != "running" and needs_refresh(tenant_id):
        start(current_app._get_current_object(), tenant_id)  # type: ignore[attr-defined]


@config_bp.route("/")
def index() -> ResponseReturnValue:
    if not session.get("user_id"):
        return redirect(url_for("auth.login"))
    from services.email_service import (  # pyright: ignore[reportMissingImports]
        get_email_health,
        get_smtp_status,
    )

    _BACKUP_DISPLAY_LIMIT = 10
    total_backups = BackupRecord.query.count()
    records = (
        BackupRecord.query.order_by(BackupRecord.created_at.desc())
        .limit(_BACKUP_DISPLAY_LIMIT)
        .all()
    )
    backup_extra = max(0, total_backups - _BACKUP_DISPLAY_LIMIT)

    # Built-in backup scheduling status.  Parse errors are swallowed here —
    # startup validation already reports them; the page shows "not scheduled".
    from datetime import timedelta as _timedelta

    from services.backup_scheduler import (  # pyright: ignore[reportMissingImports]
        RETENTION_GFS,
        parse_auto_upgrade_enabled,
        parse_backup_keep,
        parse_backup_keep_days,
        parse_backup_keep_months,
        parse_backup_keep_weeks,
        parse_backup_retention,
        parse_backup_time,
    )

    try:
        _schedule = parse_backup_time()
    except ValueError:
        _schedule = None
    try:
        auto_upgrade_enabled = parse_auto_upgrade_enabled()
    except ValueError:
        auto_upgrade_enabled = False
    backup_schedule_str = (
        f"{_schedule[0]:02d}:{_schedule[1]:02d}" if _schedule else None
    )
    try:
        backup_keep = parse_backup_keep()
    except ValueError:
        backup_keep = None
    backup_gfs = None
    try:
        if parse_backup_retention() == RETENTION_GFS:
            backup_gfs = {
                "days": parse_backup_keep_days(),
                "weeks": parse_backup_keep_weeks(),
                "months": parse_backup_keep_months(),
            }
    except ValueError:
        backup_gfs = None
    _last_ok = (
        BackupRecord.query.filter_by(status="ok")
        .order_by(BackupRecord.created_at.desc())
        .first()
    )
    last_backup_at = _last_ok.created_at if _last_ok else None
    if last_backup_at is not None and last_backup_at.tzinfo is None:
        # SQLite returns naive datetimes; values are stored in UTC.
        last_backup_at = last_backup_at.replace(tzinfo=UTC)
    backup_stale = backup_schedule_str is not None and (
        last_backup_at is None
        or datetime.now(UTC) - last_backup_at > _timedelta(days=2)
    )

    from models import (  # pyright: ignore[reportMissingImports]
        Role,
        TenantUser,
        User,
        UserInvitation,
    )
    from sqlalchemy import func  # pyright: ignore[reportMissingImports]
    from sqlalchemy import text as _text
    from users.routes import ROLE_LABELS  # pyright: ignore[reportMissingImports]

    tu_self = current_membership()
    tid = tu_self.tenant_id if tu_self else None
    if tid and tu_self.role in (Role.ADMIN, Role.OWNER):
        _start_stale_data_checks(tid)
    user_counts = []
    open_invitations = 0
    if tid:
        results = (
            db.session.query(TenantUser.role, func.count(TenantUser.user_id))
            .join(User, TenantUser.user_id == User.id)
            .filter(TenantUser.tenant_id == tid, User.is_active.is_(True))
            .group_by(TenantUser.role)
            .all()
        )
        counts_by_role = dict(results)
        user_counts = [
            (ROLE_LABELS[r], counts_by_role[r])
            for r in Role
            if counts_by_role.get(r, 0) > 0
        ]
        open_invitations = (
            UserInvitation.query.filter_by(tenant_id=tid)
            .filter(UserInvitation.accepted_at.is_(None))
            .count()
        )
    current_version = os.environ.get("OPENHANGAR_VERSION", "development")
    latest_setting = db.session.get(AppSetting, "latest_version")
    latest_version = latest_setting.value if latest_setting else None
    from utils import check_update_available  # pyright: ignore[reportMissingImports]

    update_available = check_update_available()
    versions_behind: int | None = None
    try:
        import json as _json

        _all_v_setting = db.session.get(AppSetting, "all_versions")
        if _all_v_setting and current_version != "development":
            _all_versions = _json.loads(_all_v_setting.value)
            if isinstance(_all_versions, list) and current_version in _all_versions:
                _idx = _all_versions.index(current_version)
                if _idx > 0:
                    versions_behind = _idx
    except Exception as exc:  # noqa: BLE001 -- best-effort dashboard stat, page must still render
        log.debug("Could not compute versions-behind count: %s", exc)
    db_size: str | None = None
    try:
        _res = db.session.execute(
            _text("SELECT pg_size_pretty(pg_database_size(current_database()))")
        ).scalar()
        db_size = str(_res) if _res is not None else None
    except Exception as exc:  # noqa: BLE001 -- best-effort dashboard stat, page must still render
        log.debug("Could not retrieve DB size: %s", exc)
    upload_size_bytes: int | None = None
    try:
        _upload_folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
        if os.path.isdir(_upload_folder):
            from services.safe_paths import (  # pyright: ignore[reportMissingImports]
                regular_files,
            )

            upload_size_bytes = sum(
                os.path.getsize(path) for path in regular_files(_upload_folder)
            )
    except Exception as exc:  # noqa: BLE001 -- best-effort dashboard stat, page must still render
        log.debug("Could not retrieve upload folder size: %s", exc)
    from services.gps_archive import (  # pyright: ignore[reportMissingImports]
        archive_stats,
    )

    gps_log_count: int | None = None
    gps_log_size_bytes: int = 0
    try:
        gps_log_count, gps_log_size_bytes = archive_stats(
            current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
        )
    except OSError as exc:  # best-effort figure — the page must still render
        log.debug("Could not count kept GPS files: %s", exc)
    backup_total_size_bytes: int | None = None
    backup_file_count: int = 0
    try:
        _backup_folder = current_app.config.get("BACKUP_FOLDER", "/data/backups")
        if os.path.isdir(_backup_folder):
            _backup_sizes = [
                os.path.getsize(os.path.join(dp, f))
                for dp, _dirs, files in os.walk(_backup_folder)
                for f in files
            ]
            backup_total_size_bytes = sum(_backup_sizes)
            backup_file_count = len(_backup_sizes)
    except Exception as exc:  # noqa: BLE001 -- best-effort dashboard stat, page must still render
        log.debug("Could not retrieve backup folder size: %s", exc)
    from models import Tenant, User  # pyright: ignore[reportMissingImports]

    current_user = db.session.get(User, session["user_id"])
    tenant_count = Tenant.query.count()
    _tenant = db.session.get(Tenant, tid) if tid else None
    upgrade_dir = os.environ.get("OPENHANGAR_UPGRADE_DIR", "")
    upgrade_dir_enabled = bool(upgrade_dir)
    upgrade_active = False
    if upgrade_dir:
        # Catches an unattended auto-upgrade's completion marker even if no
        # browser was polling /upgrade-status when it finished — see
        # _record_last_upgrade's docstring.
        _record_last_upgrade(upgrade_dir)
        upgrade_active = os.path.exists(
            os.path.join(upgrade_dir, "trigger")
        ) or os.path.exists(os.path.join(upgrade_dir, "trigger.running"))
    upgrade_launcher_missing = bool(upgrade_dir) and not _launcher_seen(upgrade_dir)
    postgres_upgrade = _postgres_upgrade_state(current_user, upgrade_dir)
    last_upgrade_setting = db.session.get(AppSetting, "last_upgrade_at")
    last_upgrade_at = last_upgrade_setting.value if last_upgrade_setting else None
    app_debug = current_app.debug
    sw_forced_on = os.environ.get("OPENHANGAR_SW_ENABLED", "").lower() in (
        "1",
        "true",
        "yes",
    )
    sw_server_enabled = not app_debug or sw_forced_on
    # "demo" is excluded here — _block_in_demo() aborts the whole blueprint
    # with a 403 before this view runs when OPENHANGAR_ENV=demo.
    _env_labels = {
        "production": _("Production"),
        "development": _("Development"),
        "test": _("Test"),
    }
    _flask_env = os.environ.get("OPENHANGAR_ENV", "production")
    env_label = _env_labels.get(_flask_env, _flask_env)
    from services.backup_runner import status as manual_backup_status

    backup_recipients, backup_recipients_from_env = _backup_recipient_config()
    backup_viewer = db.session.get(User, session["user_id"])
    database_role_is_superuser = bool(
        backup_viewer
        and backup_viewer.is_instance_admin
        and db.engine.dialect.name == "postgresql"
        and db.session.execute(
            _text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        ).scalar_one()
    )
    return render_template(
        "config/settings.html",
        backup_job_status=manual_backup_status()
        if backup_viewer and backup_viewer.is_instance_admin
        else None,
        database_role_is_superuser=database_role_is_superuser,
        backup_recipients=backup_recipients,
        backup_recipients_from_env=backup_recipients_from_env,
        records=records,
        backup_extra=backup_extra,
        backup_encryption_key_set=bool(_env_or_file("BACKUP_ENCRYPTION_KEY")),
        backup_folder=current_app.config.get("BACKUP_FOLDER", "/data/backups"),
        backup_schedule_str=backup_schedule_str,
        backup_keep=backup_keep,
        backup_gfs=backup_gfs,
        last_backup_at=last_backup_at,
        backup_stale=backup_stale,
        smtp_status=get_smtp_status(),
        email_health=get_email_health(),
        user_counts=user_counts,
        open_invitations=open_invitations,
        current_version=current_version,
        latest_version=latest_version,
        update_available=update_available,
        versions_behind=versions_behind,
        auto_upgrade_enabled=auto_upgrade_enabled,
        last_upgrade_at=last_upgrade_at,
        db_size=db_size,
        upload_size_bytes=upload_size_bytes,
        gps_log_count=gps_log_count,
        gps_log_size_bytes=gps_log_size_bytes,
        backup_total_size_bytes=backup_total_size_bytes,
        backup_file_count=backup_file_count,
        current_user=current_user,
        tenant_count=tenant_count,
        tenant=_tenant,
        openaip_api_key=(
            db.session.get(AppSetting, "openaip_api_key")
            or type("_", (), {"value": None})()
        ).value,
        gatus_configured=_parse_gatus_env() is not None,
        upgrade_dir_enabled=upgrade_dir_enabled,
        upgrade_launcher_missing=upgrade_launcher_missing,
        postgres_upgrade=postgres_upgrade,
        upgrade_active=upgrade_active,
        app_debug=app_debug,
        sw_server_enabled=sw_server_enabled,
        instant_pages=current_app.config["INSTANT_PAGES"],
        env_label=env_label,
    )


@config_bp.route("/tenant-slug", methods=["POST"])
@login_required
def update_tenant_slug() -> ResponseReturnValue:
    import re as _re
    import shutil

    from models import (  # pyright: ignore[reportMissingImports]
        AircraftPhoto,
        Document,
        PendingReconcile,
        Tenant,
    )

    tu = current_membership()
    if not tu:
        abort(403)
    tenant = db.session.get(Tenant, tu.tenant_id)
    if not tenant:
        # Unreachable: the membership row's tenant FK guarantees it exists.
        abort(403)  # pragma: no cover

    raw = request.form.get("slug", "").strip().lower()
    if not raw:
        flash(_("Hangar ID cannot be empty."), "danger")
        return redirect(url_for("config.index"))

    slug = _re.sub(r"[^a-z0-9]+", "-", raw).strip("-")[:64]
    if not slug:
        flash(_("Hangar ID must contain at least one letter or digit."), "danger")
        return redirect(url_for("config.index"))

    existing = Tenant.query.filter(Tenant.slug == slug, Tenant.id != tenant.id).first()
    if existing:
        flash(_("That Hangar ID is already in use. Please choose another."), "danger")
        return redirect(url_for("config.index"))

    old_slug = tenant.slug
    tenant.slug = slug

    if old_slug and old_slug != slug:
        from documents.routes import _safe_join  # pyright: ignore[reportMissingImports]

        folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
        old_dir = _safe_join(folder, old_slug)
        new_dir = _safe_join(folder, slug)
        if os.path.isdir(old_dir):
            if os.path.isdir(new_dir):
                # Destination already exists — merge file-by-file
                for dirpath, _dirs, filenames in os.walk(old_dir):
                    rel = os.path.relpath(dirpath, old_dir)
                    dest_dir = os.path.join(new_dir, rel)
                    os.makedirs(dest_dir, exist_ok=True)
                    for fname in filenames:
                        source = os.path.join(dirpath, fname)
                        if os.path.islink(source):
                            continue  # links are not followed or moved
                        shutil.move(source, os.path.join(dest_dir, fname))
                shutil.rmtree(old_dir, ignore_errors=True)
            else:
                os.rename(old_dir, new_dir)

        # Rewrite stored paths in the database (the prefix matched as text:
        # a "_" or "%" in it is not a wildcard).
        prefix_old = old_slug + "/"
        prefix_new = slug + "/"
        for doc in Document.query.filter(
            Document.filename.startswith(prefix_old, autoescape=True)
        ).all():
            doc.filename = prefix_new + doc.filename[len(prefix_old) :]
        for pr in PendingReconcile.query.filter(
            PendingReconcile.filepath.startswith(prefix_old, autoescape=True)
        ).all():
            pr.filepath = prefix_new + pr.filepath[len(prefix_old) :]
        for photo in AircraftPhoto.query.filter(
            AircraftPhoto.filename.startswith(prefix_old, autoescape=True)
        ).all():
            photo.filename = prefix_new + photo.filename[len(prefix_old) :]

    db.session.commit()
    flash(_("Hangar ID saved."), "success")
    return redirect(url_for("config.index"))


@config_bp.route("/time-zone", methods=["POST"])
@require_instance_admin
def update_time_zone() -> ResponseReturnValue:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    from services.hangar_time import TIME_ZONE_SETTING
    from services.version_service import upsert_app_setting

    key = request.form.get("hangar_time_zone", "").strip()
    try:
        ZoneInfo(key)
    except (ValueError, ZoneInfoNotFoundError):
        flash(_("Enter a valid IANA time zone, such as Europe/Brussels."), "danger")
    else:
        upsert_app_setting(db.session, TIME_ZONE_SETTING, key)
        db.session.commit()
        flash(_("Hangar time zone saved."), "success")
    return redirect(url_for("config.index"))


@config_bp.route("/map-tiles", methods=["POST"])
@login_required
@require_instance_admin
def update_map_tiles() -> ResponseReturnValue:
    # The OpenAIP key is shared by every hangar of the instance.
    key = request.form.get("openaip_api_key", "").strip()
    setting = db.session.get(AppSetting, "openaip_api_key")
    if key:
        if setting:
            setting.value = key
        else:
            db.session.add(AppSetting(key="openaip_api_key", value=key))
        db.session.commit()
        flash(_("OpenAIP API key saved."), "success")
    else:
        if setting:
            db.session.delete(setting)
            db.session.commit()
        flash(_("OpenAIP API key removed."), "success")
    return redirect(url_for("config.index"))


@config_bp.route("/backups/recipients", methods=["POST"])
@require_instance_admin
def set_backup_recipients() -> ResponseReturnValue:
    from services.backup_age import (
        RECIPIENT_SETTING,
        BackupAgeError,
        generate_key,
        validate_recipients,
    )

    current, from_env = _backup_recipient_config()
    if from_env:
        abort(409)
    generated = request.form.get("generate") == "1"
    try:
        if generated:
            if current:
                abort(409)
            public, identity = generate_key()
            recipients = [public]
        else:
            identity = ""
            recipients = validate_recipients(request.form.get("recipients", ""))
    except BackupAgeError:
        flash(
            _("Could not set the age backup key. Check the public key and try again."),
            "danger",
        )
        return redirect(url_for("config.index", _anchor="backup-section"))
    setting = db.session.get(AppSetting, RECIPIENT_SETTING)
    if setting is None:
        setting = AppSetting(key=RECIPIENT_SETTING)
        db.session.add(setting)
    setting.value = "\n".join(recipients)
    db.session.commit()
    if identity:
        return (
            render_template("config/backup_key.html", identity=identity),
            {"Cache-Control": "no-store"},
        )
    flash(_("Backup public keys saved."), "success")
    return redirect(url_for("config.index", _anchor="backup-section"))


@config_bp.route("/run", methods=["POST"])
@require_instance_admin
def run_backup_now() -> ResponseReturnValue:
    from services.backup_runner import start

    app = current_app._get_current_object()  # type: ignore[attr-defined]
    if start(app):
        flash(_("Backup started in the background."), "info")
    else:
        flash(_("A backup is already running or could not be started."), "warning")
    return redirect(url_for("config.index", _anchor="backup-section"))


@config_bp.route("/backups/status")
@require_instance_admin
def backup_status() -> ResponseReturnValue:
    from services.backup_runner import status

    return render_template("config/backup_status.html", backup_job_status=status())


@config_bp.route("/profile", methods=["POST"])
def update_profile() -> ResponseReturnValue:
    if not session.get("user_id"):
        abort(403)
    from models import (  # pyright: ignore[reportMissingImports]
        OperatingModel,
        Tenant,
        TenantProfile,
    )

    tu = current_membership()
    if not tu:
        abort(403)

    profile = TenantProfile.query.filter_by(tenant_id=tu.tenant_id).first()
    if not profile:
        profile = TenantProfile(tenant_id=tu.tenant_id, setup_complete=True)
        db.session.add(profile)

    model_str = request.form.get("operating_model", "sole_operator")
    try:
        profile.operating_model = OperatingModel(model_str)
    except ValueError:
        flash(_("Invalid operating model."), "danger")
        return redirect(url_for("config.index"))
    if model_str == "sole_pilot":
        profile.planned_aircraft_count = 0
        profile.allows_rental = False
    else:
        try:
            count = max(
                1, min(int(request.form.get("planned_aircraft_count") or 1), DB_INT_MAX)
            )
        except (ValueError, TypeError):
            count = 1
        profile.planned_aircraft_count = count
        profile.allows_rental = bool(request.form.get("allows_rental"))

    policy = request.form.get("rental_authorization_policy", "").strip()
    if policy in ("off", "warn", "block"):
        profile.rental_authorization_policy = policy
    logbook_policy = request.form.get("personal_logbook_policy", "").strip()
    if logbook_policy in ("admin", "self"):
        profile.personal_logbook_policy = logbook_policy

    if profile.operating_model == OperatingModel.SHARED_OWNERSHIP:
        overdue_raw = request.form.get("co_owner_overdue_days", "").strip()
        try:
            overdue_days = int(overdue_raw)
            if 1 <= overdue_days <= DB_INT_MAX:
                profile.co_owner_overdue_days = overdue_days
        except ValueError:
            pass  # non-numeric input — keep the existing setting unchanged

    tenant = db.session.get(Tenant, tu.tenant_id)
    if tenant:
        tenant.require_totp = bool(request.form.get("require_totp"))

    db.session.commit()
    flash(_("Usage profile updated."), "success")
    return redirect(url_for("config.index"))


@config_bp.route("/email/test", methods=["POST"])
@require_instance_admin
def test_email() -> ResponseReturnValue:
    from models import User  # pyright: ignore[reportMissingImports]
    from services.email_service import (
        EmailNotConfiguredError,
        EmailSendError,
        send_email,
    )  # pyright: ignore[reportMissingImports]

    user = db.session.get(User, session["user_id"])
    if not user:
        # Unreachable: login validation (S02) refuses a deleted user first.
        abort(403)  # pragma: no cover
    try:
        send_email(
            to=user.email,
            subject="OpenHangar — test email",
            text_body=(
                "This is a test email from your OpenHangar instance.\n\n"
                "If you received this, your SMTP configuration is working correctly."
            ),
        )
        flash(_("Test email sent to %(email)s.", email=user.email), "success")
    except EmailNotConfiguredError as exc:
        flash(_("Email not configured: %(error)s", error=exc), "warning")
    except EmailSendError as exc:
        log.warning(
            "Test email failed: %s", str(exc).splitlines()[0] if str(exc) else ""
        )
        flash(_("Email send failed. The server log has the details."), "danger")
    return redirect(url_for("config.index"))


@config_bp.route("/check-version", methods=["POST"])
@require_instance_admin
def check_version() -> ResponseReturnValue:
    import json as _json
    from datetime import datetime

    from services.version_service import (  # pyright: ignore[reportMissingImports]
        fetch_versions,
        upsert_app_setting,
    )

    versions = fetch_versions()
    upsert_app_setting(
        db.session,
        "version_last_checked_at",
        datetime.now(UTC).isoformat(),
    )
    if versions:
        upsert_app_setting(db.session, "latest_version", versions[0])
        upsert_app_setting(db.session, "all_versions", _json.dumps(versions))
        from services.version_service import (
            _persist_update_flag,  # pyright: ignore[reportMissingImports]
        )

        _persist_update_flag(
            db.session, os.environ.get("OPENHANGAR_VERSION", "development"), versions[0]
        )
    db.session.commit()
    flash(_("Version check refreshed."), "success")
    return redirect(url_for("config.index"))


# ── One-click upgrade ─────────────────────────────────────────────────────────


# The host's openhangar-launcher.sh stamps this file on every cron run.
_LAUNCHER_STALE_SECONDS = 15 * 60


def _launcher_seen(upgrade_dir: str) -> bool:
    """Whether a current host launcher (openhangar-launcher.sh) watches the
    upgrade folder: its marker was renewed within the last 15 minutes. An
    install still on the old cron line (which ran a script copied from this
    folder) never writes it."""
    import time

    try:
        age = time.time() - os.path.getmtime(os.path.join(upgrade_dir, "launcher.seen"))
    except OSError:
        return False
    return age < _LAUNCHER_STALE_SECONDS


def _upgrade_trigger_state(upgrade_dir: str) -> str:
    """Returns "running", "triggered" or "idle" — shared by the manual button
    and the scheduled auto-upgrade check (services/backup_scheduler.py) so
    both agree on whether it's safe to write a new trigger file."""
    os.makedirs(upgrade_dir, exist_ok=True)
    if os.path.exists(os.path.join(upgrade_dir, "trigger.running")):
        return "running"
    if os.path.exists(os.path.join(upgrade_dir, "trigger")):
        return "triggered"
    return "idle"


def _write_upgrade_trigger(upgrade_dir: str, triggered_by: str) -> None:
    trigger_data = {
        "triggered_by": triggered_by,
        "triggered_at": datetime.now(UTC).isoformat(),
    }
    with open(os.path.join(upgrade_dir, "trigger"), "w") as fh:
        json.dump(trigger_data, fh)


def _record_last_upgrade(upgrade_dir: str) -> bool:
    """One-shot: if docker/upgrade.sh left a trigger.done marker (written
    right after a successful pull + container recreate — see its own
    ``"ok $(date -u +%FT%TZ)" > "${DONE}"`` line), persist that timestamp as
    "last upgrade" and remove the marker. Returns True if a marker was found
    (and thus consumed) so callers building the live-poll JSON response
    don't have to re-check file existence themselves.

    Called from both /config's own page load (catches an unattended
    auto-upgrade completing overnight, where no browser was ever polling)
    and /upgrade-status's live poll (catches the normal attended case, which
    usually wins the race since it polls every couple of seconds right as
    the upgrade finishes) — whichever sees the marker first "wins" and the
    other finds it already gone, the same one-shot idiom as EE-10's per-day
    session flag in init.py.
    """
    done_path = os.path.join(upgrade_dir, "trigger.done")
    if not os.path.exists(done_path):
        return False
    content = ""
    with contextlib.suppress(OSError):
        with open(done_path) as fh:
            content = fh.read().strip()
        os.remove(done_path)
    # Content is "ok <ISO8601Z>" — fall back to "now" if that ever doesn't
    # parse (e.g. a stale marker from an older upgrade.sh revision).
    parts = content.split()
    ts = parts[1] if len(parts) > 1 else datetime.now(UTC).isoformat()
    from services.version_service import (  # pyright: ignore[reportMissingImports]
        upsert_app_setting,
    )

    upsert_app_setting(db.session, "last_upgrade_at", ts)
    db.session.commit()
    return True


@config_bp.route("/trigger-upgrade", methods=["POST"])
@require_instance_admin
def trigger_upgrade() -> ResponseReturnValue:
    upgrade_dir = os.environ.get("OPENHANGAR_UPGRADE_DIR", "")
    if not upgrade_dir:
        abort(404)
    state = _upgrade_trigger_state(upgrade_dir)
    if state == "running":
        flash(_("An upgrade is already in progress."), "warning")
        return redirect(url_for("config.index"))
    if state == "triggered":
        flash(_("Upgrade already triggered."), "info")
        return redirect(url_for("config.index"))

    # Guarantee a fallback exists before handing off to the external upgrade
    # process: once the trigger file is written, it may be picked up at any
    # time, so the backup must complete first. Block the upgrade if it fails
    # rather than proceed without a fresh safety net.
    try:
        record = run_backup()
    except RuntimeError:
        # The details (pg_dump's own output) go to the log, never the page.
        log.exception("Pre-upgrade backup failed")
        flash(
            _(
                "Pre-upgrade backup failed, upgrade not triggered. "
                "The server log has the details."
            ),
            "danger",
        )
        return redirect(url_for("config.index"))

    from models import User  # pyright: ignore[reportMissingImports]

    user = db.session.get(User, session["user_id"])
    _write_upgrade_trigger(upgrade_dir, user.email if user else "unknown")
    flash(
        _(
            "Backup created (%(filename)s). Upgrade triggered — the service "
            "will restart shortly.",
            filename=record.filename,
        ),
        "info",
    )
    return redirect(url_for("config.index"))


@config_bp.route("/upgrade-status")
@require_instance_admin
def upgrade_status() -> ResponseReturnValue:
    upgrade_dir = os.environ.get("OPENHANGAR_UPGRADE_DIR", "")
    if not upgrade_dir:
        return abort(404)
    # Included in every response below so the client can detect completion by
    # comparing against the version it saw at page load, independent of the
    # trigger.* file flags — those live on a bind-mount shared by the outgoing
    # and incoming container across the handover, so a poll can land on either
    # one and the one-shot "done" file can be consumed by a request other than
    # the one deciding whether to reload.
    version = os.environ.get("OPENHANGAR_VERSION", "development")
    failed_path = os.path.join(upgrade_dir, "trigger.failed")
    running_path = os.path.join(upgrade_dir, "trigger.running")
    trigger_path = os.path.join(upgrade_dir, "trigger")
    if _record_last_upgrade(upgrade_dir):
        return jsonify({"status": "done", "version": version})
    if os.path.exists(failed_path):
        msg = ""
        with contextlib.suppress(OSError):
            with open(failed_path) as fh:
                msg = fh.read().strip()
            os.remove(failed_path)
        return jsonify({"status": "failed", "message": msg, "version": version})
    if os.path.exists(running_path):
        return jsonify({"status": "in-progress", "version": version})
    if os.path.exists(trigger_path):
        return jsonify({"status": "triggered", "version": version})
    return jsonify({"status": "idle", "version": version})


# ── Phase 29: Tenant management (instance admin only) ─────────────────────────


@config_bp.route("/tenants")
@require_instance_admin
def tenant_list() -> ResponseReturnValue:
    from models import (  # pyright: ignore[reportMissingImports]
        Aircraft,
        Role,
        Tenant,
        TenantUser,
    )

    tenants = Tenant.query.order_by(Tenant.created_at).all()
    stats = []
    for t in tenants:
        user_count = TenantUser.query.filter_by(tenant_id=t.id).count()
        aircraft_count = Aircraft.query.filter_by(tenant_id=t.id).count()
        owners = (
            TenantUser.query.filter_by(tenant_id=t.id)
            .filter(TenantUser.role.in_([Role.OWNER, Role.ADMIN]))
            .all()
        )
        stats.append(
            {
                "tenant": t,
                "user_count": user_count,
                "aircraft_count": aircraft_count,
                "owners": owners,
            }
        )

    return render_template("config/tenant_list.html", stats=stats)


@config_bp.route("/tenants/create", methods=["GET", "POST"])
@require_instance_admin
def tenant_create() -> ResponseReturnValue:
    from datetime import timedelta

    from models import (  # pyright: ignore[reportMissingImports]
        OperatingModel,
        Role,
        Tenant,
        TenantProfile,
        User,
        UserInvitation,
    )

    user = db.session.get(User, session["user_id"])
    assert user is not None  # guaranteed by @require_instance_admin

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        admin_email = request.form.get("admin_email", "").strip().lower()
        model_str = request.form.get("operating_model", "sole_operator")

        if not name:
            flash(_("Tenant name is required."), "danger")
            return render_template("config/tenant_create.html")
        if not admin_email:
            flash(_("Admin email is required."), "danger")
            return render_template("config/tenant_create.html")

        tenant = Tenant(name=name, is_active=True)
        db.session.add(tenant)
        db.session.flush()

        try:
            op_model: OperatingModel | None = OperatingModel(model_str)
        except ValueError:
            op_model = None

        profile = TenantProfile(
            tenant_id=tenant.id,
            operating_model=op_model,
            setup_complete=False,
        )
        db.session.add(profile)

        invitation = UserInvitation(
            tenant_id=tenant.id,
            invited_by_user_id=user.id,
            email=admin_email,
            role=Role.OWNER,
            expires_at=datetime.now(UTC) + timedelta(days=7),
        )
        db.session.add(invitation)
        db.session.commit()

        flash(
            _(
                "Tenant '%(name)s' created. Share this invite link with the owner: %(url)s",
                name=name,
                url=absolute_url("users.accept_invite", token=invitation.token),
            ),
            "success",
        )
        return redirect(url_for("config.tenant_list"))

    return render_template("config/tenant_create.html")


@config_bp.route("/tenants/<int:tenant_id>/toggle", methods=["POST"])
@require_instance_admin
def tenant_toggle_active(tenant_id: int) -> ResponseReturnValue:
    from models import Tenant  # pyright: ignore[reportMissingImports]

    tenant = db.session.get(Tenant, tenant_id)
    if not tenant:
        abort(404)

    tenant.is_active = not tenant.is_active
    db.session.commit()

    if tenant.is_active:
        flash(_("Tenant '%(name)s' reactivated.", name=tenant.name), "success")
    else:
        flash(_("Tenant '%(name)s' deactivated.", name=tenant.name), "warning")

    return redirect(url_for("config.tenant_list"))


@config_bp.route("/tenants/<int:tenant_id>/reset-password", methods=["POST"])
@require_instance_admin
def tenant_reset_owner_password(tenant_id: int) -> ResponseReturnValue:
    from datetime import timedelta

    from models import (  # pyright: ignore[reportMissingImports]
        PasswordResetToken,
        Role,
        Tenant,
        TenantUser,
        User,
    )

    admin = db.session.get(User, session["user_id"])
    assert admin is not None  # guaranteed by @require_instance_admin
    tenant = db.session.get(Tenant, tenant_id)
    if not tenant:
        abort(404)

    owner_user_id = request.form.get("owner_user_id", type=db_id)
    if not owner_user_id:
        flash(_("No user selected."), "danger")
        return redirect(url_for("config.tenant_list"))

    tu = TenantUser.query.filter_by(tenant_id=tenant_id, user_id=owner_user_id).first()
    if not tu or tu.role not in (Role.OWNER, Role.ADMIN):
        abort(403)

    # A new link voids the user's earlier unused ones.
    PasswordResetToken.query.filter_by(user_id=owner_user_id, used_at=None).update(
        {"used_at": datetime.now(UTC)}, synchronize_session=False
    )
    token = PasswordResetToken(
        user_id=owner_user_id,
        generated_by_user_id=admin.id,
        expires_at=datetime.now(UTC) + timedelta(hours=24),
    )
    db.session.add(token)
    db.session.commit()

    reset_url = absolute_url("auth.reset_password", token=token.raw_token)
    return render_template(
        "config/tenant_reset_token.html",
        tenant=tenant,
        reset_url=reset_url,
        expires_at=token.expires_at,
    )


@config_bp.route("/notifications/", methods=["GET", "POST"])
@login_required
def notification_preferences() -> ResponseReturnValue:
    """Manage per-user notification preferences. Accessible to all logged-in users."""
    from models import (  # pyright: ignore[reportMissingImports]
        NotificationPreference,
        NotificationType,
        Role,
        TenantProfile,
        User,
    )
    from utils import current_user_role  # pyright: ignore[reportMissingImports]

    user = db.session.get(User, session["user_id"])
    if not user:
        abort(403)

    from utils import current_membership

    tu = current_membership()
    tenant_id = tu.tenant_id if tu else None
    role = current_user_role()

    is_owner = role in (Role.ADMIN, Role.OWNER)
    is_pilot = role in (Role.ADMIN, Role.OWNER, Role.PILOT, Role.INSTRUCTOR) or bool(
        tu and tu.is_pilot
    )
    is_maint = role in (
        Role.ADMIN,
        Role.OWNER,
        Role.MAINTENANCE,
        Role.INSTRUCTOR,
    ) or bool(tu and tu.is_maintenance)

    from passports.reminders import has_participation

    is_passport = tenant_id is not None and has_participation(tenant_id, user.id)

    def _user_has_cap(caps: list[str]) -> bool:
        if tu is not None and tu.access_scope != "full":
            return "is_passport" in caps and is_passport
        return (
            ("is_passport" in caps and is_passport)
            or ("is_owner" in caps and is_owner)
            or ("is_pilot" in caps and is_pilot)
            or ("is_maint" in caps and is_maint)
        )

    visible_types = [
        t
        for t in NotificationType.ALL
        if _user_has_cap(NotificationType.REQUIRED_CAPS.get(t, []))
    ]

    if request.method == "POST":
        if tenant_id is None:
            flash(_("Cannot save: no tenant associated."), "danger")
            return redirect(url_for("config.notification_preferences"))

        saved = {
            p.notification_type: p
            for p in NotificationPreference.query.filter_by(
                user_id=user.id, tenant_id=tenant_id
            )
        }
        for notif_type in visible_types:
            enabled = bool(request.form.get(f"enabled_{notif_type}"))
            threshold_raw = request.form.get(f"threshold_{notif_type}", "").strip()
            threshold_days: int | None = None
            if notif_type in NotificationType.HAS_THRESHOLD and threshold_raw:
                try:
                    threshold_days = max(1, int(threshold_raw))
                except ValueError:
                    threshold_days = None

            existing = saved.get(notif_type)
            # Only save if the user's preference differs from the effective default
            system_default = NotificationType.SYSTEM_DEFAULTS.get(notif_type, {})
            same_as_default = enabled == system_default.get(
                "enabled", False
            ) and threshold_days == system_default.get("threshold_days")
            if same_as_default and existing:
                db.session.delete(existing)
            elif not same_as_default:
                if existing:
                    existing.enabled = enabled
                    existing.threshold_days = threshold_days
                else:
                    db.session.add(
                        NotificationPreference(
                            user_id=user.id,
                            tenant_id=tenant_id,
                            notification_type=notif_type,
                            enabled=enabled,
                            threshold_days=threshold_days,
                        )
                    )
        db.session.commit()
        flash(_("Notification preferences saved."), "success")
        return redirect(url_for("config.notification_preferences"))

    # Build current effective preferences for display
    # Without a hangar membership no type is visible (role and flags both
    # come from the membership), so every visible type has a tenant here.
    from services.notification_service import (  # pyright: ignore[reportMissingImports]
        get_effective_preferences,
        tenant_notification_defaults,
    )

    prefs: dict[str, dict[str, object]] = {}
    if tenant_id is not None:
        prefs = dict(get_effective_preferences(user.id, tenant_id, visible_types))

    # Tenant defaults visible only to admins/owners
    tenant_defaults: dict[str, dict[str, object]] | None = None
    if is_owner and tenant_id:
        tenant_defaults = {}
        saved_defaults = tenant_notification_defaults(tenant_id)
        for notif_type in NotificationType.ALL:
            td = saved_defaults.get(notif_type)
            if td:
                tenant_defaults[notif_type] = {
                    "enabled": td.enabled,
                    "threshold_days": td.threshold_days,
                }
            else:
                tenant_defaults[notif_type] = dict(
                    NotificationType.SYSTEM_DEFAULTS.get(
                        notif_type, {"enabled": False, "threshold_days": None}
                    )
                )

    profile = (
        TenantProfile.query.filter_by(tenant_id=tenant_id).first()
        if tenant_id
        else None
    )

    return render_template(
        "config/notifications.html",
        visible_types=visible_types,
        prefs=prefs,
        has_threshold=NotificationType.HAS_THRESHOLD,
        system_defaults=NotificationType.SYSTEM_DEFAULTS,
        tenant_defaults=tenant_defaults,
        is_owner=is_owner,
        profile=profile,
    )


@config_bp.route("/backfill/aircraft-type-icao", methods=["POST"])
@require_instance_admin
def backfill_aircraft_type_icao() -> ResponseReturnValue:
    """Resolve other_aircraft_type_icao for all standalone Flight rows that
    have an other_aircraft_type but no icao designator."""
    from models import Flight  # pyright: ignore[reportMissingImports]
    from utils import (
        resolve_aircraft_type_icao,  # pyright: ignore[reportMissingImports]
    )

    rows = Flight.query.filter(
        Flight.aircraft_id.is_(None),
        Flight.other_aircraft_type.isnot(None),
        Flight.other_aircraft_type_icao.is_(None),
    ).all()

    updated = 0
    for entry in rows:
        resolved = resolve_aircraft_type_icao(entry.other_aircraft_type)
        if resolved:
            entry.other_aircraft_type_icao = resolved
            updated += 1

    db.session.commit()
    flash(
        ngettext(
            "Back-fill complete: one of %(total)d entry resolved.",
            "Back-fill complete: %(updated)d of %(total)d entries resolved.",
            updated,
            updated=updated,
            total=len(rows),
        ),
        "success",
    )
    return redirect(url_for("config.index"))


@config_bp.route("/backfill/pilot-log-to-flight-entries", methods=["POST"])
@require_instance_admin
def backfill_pilot_log_to_flight_entries() -> ResponseReturnValue:
    """Promote standalone Flight rows (aircraft_id NULL, other_aircraft_*
    registration set) to a managed aircraft, for any whose registration
    now matches one."""
    from models import Flight  # pyright: ignore[reportMissingImports]
    from pilots.logbook_import import (
        link_entries_to_aircraft,  # pyright: ignore[reportMissingImports]
    )

    entries = (
        Flight.query.filter(
            Flight.aircraft_id.is_(None),
            Flight.other_aircraft_registration.isnot(None),
        )
        .order_by(Flight.date.asc(), Flight.id.asc())
        .all()
    )

    created = link_entries_to_aircraft(entries)
    db.session.commit()

    flash(
        ngettext(
            "Back-fill complete: %(count)d entry linked to a managed aircraft.",
            "Back-fill complete: %(count)d entries linked to a managed aircraft.",
            created,
            count=created,
        ),
        "success",
    )
    return redirect(url_for("config.index"))


_ALLOWED_BADGE_PATHS: dict[str, str] = {
    "uptimes/1h/badge.svg": "uptimes/1h/badge.svg",
    "uptimes/24h/badge.svg": "uptimes/24h/badge.svg",
    "uptimes/7d/badge.svg": "uptimes/7d/badge.svg",
    "uptimes/30d/badge.svg": "uptimes/30d/badge.svg",
    "response-times/1h/badge.svg": "response-times/1h/badge.svg",
    "response-times/24h/badge.svg": "response-times/24h/badge.svg",
    "response-times/7d/badge.svg": "response-times/7d/badge.svg",
    "response-times/30d/badge.svg": "response-times/30d/badge.svg",
}


# ── Renter authorizations (Phase 37c) ───────────────────────────────────────────


def _renter_auth_status(auth: Any) -> str:
    """'revoked' | 'expired' | 'expiring' | 'valid' — for the list badge."""
    from datetime import date as _date
    from datetime import timedelta as _timedelta

    if auth.revoked_at is not None:
        return "revoked"
    if not auth.is_valid:
        return "expired"
    today = _date.today()
    soon = today + _timedelta(days=30)
    dates = [d for d in (auth.expires_on, auth.medical_valid_until) if d is not None]
    if dates and min(dates) <= soon:
        return "expiring"
    return "valid"


def _get_renter_auth_or_404(tenant_id: int, auth_id: int) -> Any:
    from models import RenterAuthorization  # pyright: ignore[reportMissingImports]

    auth = db.session.get(RenterAuthorization, auth_id)
    if not auth or auth.tenant_id != tenant_id:
        abort(404)
    return auth


@config_bp.route("/renters/")
@login_required
def renters_list() -> ResponseReturnValue:
    from models import (  # pyright: ignore[reportMissingImports]
        RenterAuthorization,
    )

    tu = current_membership()
    if not tu:
        abort(403)

    authorizations = (
        RenterAuthorization.query.filter_by(tenant_id=tu.tenant_id)
        .order_by(RenterAuthorization.granted_on.desc())
        .all()
    )
    rows = [(auth, _renter_auth_status(auth)) for auth in authorizations]
    return render_template("config/renters_list.html", rows=rows)


def _renter_auth_form_context(tenant_id: int) -> dict[str, Any]:
    from models import (  # pyright: ignore[reportMissingImports]
        Aircraft,
        TenantUser,
        User,
    )

    tenant_users = (
        TenantUser.query.filter_by(tenant_id=tenant_id)
        .join(User)
        .order_by(User.email)
        .all()
    )
    aircraft_list = (
        Aircraft.query.filter_by(tenant_id=tenant_id, archived_at=None)
        .order_by(Aircraft.registration)
        .all()
    )
    return {"tenant_users": tenant_users, "aircraft_list": aircraft_list}


def _save_renter_authorization(tenant_id: int, auth: Any | None) -> ResponseReturnValue:
    from datetime import date as _date

    from models import (  # pyright: ignore[reportMissingImports]
        Aircraft,
        RenterAuthorization,
        TenantUser,
    )

    def _date_or_none(key: str) -> _date | None:
        raw = request.form.get(key, "").strip()
        if not raw:
            return None
        try:
            return _date.fromisoformat(raw)
        except ValueError:
            return None

    renter_user_id_raw = request.form.get("renter_user_id", "").strip()
    aircraft_id_raw = request.form.get("aircraft_id", "").strip()
    granted_on = _date_or_none("granted_on")
    expires_on = _date_or_none("expires_on")
    checkout_flight_on = _date_or_none("checkout_flight_on")
    licence_seen_on = _date_or_none("licence_seen_on")
    medical_valid_until = _date_or_none("medical_valid_until")
    notes = request.form.get("notes", "").strip() or None

    errors = []
    renter_user_id: int | None = None
    if renter_user_id_raw:
        try:
            renter_user_id = int(renter_user_id_raw)
        except ValueError:
            renter_user_id = None
    if (
        renter_user_id is None
        or not TenantUser.query.filter_by(
            tenant_id=tenant_id, user_id=renter_user_id
        ).first()
    ):
        errors.append(_("Select a valid renter."))

    aircraft_id: int | None = None
    if aircraft_id_raw:
        try:
            aircraft_id = int(aircraft_id_raw)
        except ValueError:
            errors.append(_("Invalid aircraft selection."))
        else:
            if not Aircraft.query.filter_by(
                id=aircraft_id, tenant_id=tenant_id
            ).first():
                errors.append(_("Invalid aircraft selection."))

    if granted_on is None:
        errors.append(_("Granted date is required and must be a valid date."))
    if expires_on is not None and granted_on is not None and expires_on < granted_on:
        errors.append(_("Expiry date cannot be before the granted date."))

    agreement_file = request.files.get("agreement")
    if agreement_file is not None and not agreement_file.filename:
        agreement_file = None
    if agreement_file is not None:
        import os as _os

        from documents.routes import (
            _ALLOWED_EXTS,  # pyright: ignore[reportMissingImports]
        )

        ext = _os.path.splitext(agreement_file.filename or "")[1].lower()
        if ext not in _ALLOWED_EXTS:
            errors.append(_("This file type is not allowed for the rental agreement."))

    if errors:
        for msg in errors:
            flash(msg, "danger")
        ctx = _renter_auth_form_context(tenant_id)
        return render_template("config/renter_form.html", auth=auth, **ctx)

    if auth is None:
        auth = RenterAuthorization(
            tenant_id=tenant_id,
            authorized_by_id=session["user_id"],
        )
        db.session.add(auth)

    auth.renter_user_id = renter_user_id
    auth.aircraft_id = aircraft_id
    auth.granted_on = granted_on
    auth.expires_on = expires_on
    auth.checkout_flight_on = checkout_flight_on
    auth.licence_seen_on = licence_seen_on
    auth.medical_valid_until = medical_valid_until
    auth.notes = notes

    if agreement_file is not None:
        from documents.routes import (
            _save_upload,  # pyright: ignore[reportMissingImports]
        )
        from models import Document  # pyright: ignore[reportMissingImports]
        from werkzeug.utils import (
            secure_filename,  # pyright: ignore[reportMissingImports]
        )

        db.session.flush()
        stored, mime, size = _save_upload(agreement_file, f"renter-agreement-{auth.id}")
        db.session.add(
            Document(
                renter_authorization_id=auth.id,
                filename=stored,
                original_filename=secure_filename(
                    agreement_file.filename or "agreement"
                ),
                mime_type=mime,
                size_bytes=size,
                title=_("Rental agreement"),
                is_sensitive=True,
            )
        )

    db.session.commit()
    flash(_("Renter authorization saved."), "success")
    return redirect(url_for("config.renters_list"))


@config_bp.route("/renters/add", methods=["GET", "POST"])
@login_required
def renter_add() -> ResponseReturnValue:

    tu = current_membership()
    if not tu:
        abort(403)

    if request.method == "POST":
        return _save_renter_authorization(tu.tenant_id, None)

    ctx = _renter_auth_form_context(tu.tenant_id)
    return render_template("config/renter_form.html", auth=None, **ctx)


@config_bp.route("/renters/<int:auth_id>/edit", methods=["GET", "POST"])
@login_required
def renter_edit(auth_id: int) -> ResponseReturnValue:

    tu = current_membership()
    if not tu:
        abort(403)
    auth = _get_renter_auth_or_404(tu.tenant_id, auth_id)

    if request.method == "POST":
        return _save_renter_authorization(tu.tenant_id, auth)

    ctx = _renter_auth_form_context(tu.tenant_id)
    return render_template("config/renter_form.html", auth=auth, **ctx)


@config_bp.route("/renters/<int:auth_id>/revoke", methods=["POST"])
@login_required
def renter_revoke(auth_id: int) -> ResponseReturnValue:

    tu = current_membership()
    if not tu:
        abort(403)
    auth = _get_renter_auth_or_404(tu.tenant_id, auth_id)

    auth.revoked_at = datetime.now(UTC)
    db.session.commit()
    flash(_("Renter authorization revoked."), "success")
    return redirect(url_for("config.renters_list"))


# ── Renter billing account (Phase 37e) ──────────────────────────────────────────


def _renter_account_period(period_months_raw: str | None) -> tuple[Any, Any]:
    from datetime import date

    from services.recurring_expense_service import (  # pyright: ignore[reportMissingImports]
        add_months,
    )

    try:
        period_months = months_back(period_months_raw or "12") or 12  # 0: default
    except ValueError:
        period_months = 12
    end = date.today()
    start = add_months(end, -period_months)
    return start, end


@config_bp.route("/renters/<int:user_id>/account")
@login_required
def renter_account(user_id: int) -> ResponseReturnValue:
    from models import (  # pyright: ignore[reportMissingImports]
        BillingAccountKind,
        TenantUser,
        User,
    )
    from services.billing import BillingService  # pyright: ignore[reportMissingImports]

    tu = current_membership()
    if not tu:
        abort(403)
    renter_tu = TenantUser.query.filter_by(
        user_id=user_id, tenant_id=tu.tenant_id
    ).first()
    if not renter_tu:
        abort(404)
    renter = db.session.get(User, user_id)
    if renter is None:  # pragma: no cover — FK guarantees it exists
        abort(404)

    account = BillingService.get_or_create_account(
        tu.tenant_id, user_id, BillingAccountKind.RENTER
    )
    db.session.commit()  # persist a newly-created account
    start, end = _renter_account_period(request.args.get("period"))
    statement = BillingService.statement(account, start, end)

    return render_template(
        "config/renter_account.html",
        renter=renter,
        account=account,
        statement=statement,
        balance=BillingService.balance(account),
        is_owner_view=True,
        csv_url=url_for("config.renter_statement_csv", user_id=user_id),
    )


@config_bp.route("/renters/<int:user_id>/account/payment", methods=["POST"])
@login_required
def renter_record_payment(user_id: int) -> ResponseReturnValue:
    from models import (  # pyright: ignore[reportMissingImports]
        BillingAccountKind,
        TenantUser,
    )
    from services.billing import BillingService  # pyright: ignore[reportMissingImports]

    tu = current_membership()
    if not tu:
        abort(403)
    renter_tu = TenantUser.query.filter_by(
        user_id=user_id, tenant_id=tu.tenant_id
    ).first()
    if not renter_tu:
        abort(404)

    from datetime import date as _date_cls

    amount_raw = request.form.get("amount", "").strip()
    date_raw = request.form.get("date", "").strip()
    note = request.form.get("note", "").strip() or None

    errors = []
    try:
        amount = float(amount_raw)
        if amount <= 0:
            errors.append(_("Payment amount must be positive."))
    except ValueError:
        amount = 0.0
        errors.append(_("Invalid payment amount."))
    try:
        payment_date = (
            _date_cls.fromisoformat(date_raw) if date_raw else _date_cls.today()
        )
    except ValueError:
        payment_date = _date_cls.today()
        errors.append(_("Invalid payment date."))

    if errors:
        for msg in errors:
            flash(msg, "danger")
        return redirect(url_for("config.renter_account", user_id=user_id))

    from models import LedgerEntryType, User  # pyright: ignore[reportMissingImports]

    account = BillingService.get_or_create_account(
        tu.tenant_id, user_id, BillingAccountKind.RENTER
    )
    recorder = db.session.get(User, session["user_id"])
    BillingService.post(
        account,
        LedgerEntryType.PAYMENT,
        -amount,
        note or str(_("Payment received")),
        payment_date,
        source_type="payment",
        created_by=recorder,
    )
    db.session.commit()
    flash(_("Payment recorded."), "success")
    return redirect(url_for("config.renter_account", user_id=user_id))


@config_bp.route("/renters/<int:user_id>/account/statement.csv")
@login_required
def renter_statement_csv(user_id: int) -> ResponseReturnValue:
    from flask import Response  # pyright: ignore[reportMissingImports]
    from models import (  # pyright: ignore[reportMissingImports]
        BillingAccountKind,
        TenantUser,
        User,
    )
    from services.billing import BillingService  # pyright: ignore[reportMissingImports]

    tu = current_membership()
    if not tu:
        abort(403)
    renter_tu = TenantUser.query.filter_by(
        user_id=user_id, tenant_id=tu.tenant_id
    ).first()
    if not renter_tu:
        abort(404)

    account = BillingService.get_or_create_account(
        tu.tenant_id, user_id, BillingAccountKind.RENTER
    )
    db.session.commit()
    start, end = _renter_account_period(request.args.get("period"))
    statement = BillingService.statement(account, start, end)
    exporter = db.session.get(User, session["user_id"])
    csv_text = BillingService.statement_csv(statement, exported_by=exporter)
    return Response(
        csv_text,
        mimetype="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename=statement_{user_id}_{start.isoformat()}_{end.isoformat()}.csv"
        },
    )


@config_bp.route("/gatus-badge/<path:badge_path>")
@login_required
def gatus_badge(badge_path: str) -> ResponseReturnValue:
    safe_path = _ALLOWED_BADGE_PATHS.get(badge_path)
    if safe_path is None:
        return abort(404)
    gatus = _parse_gatus_env()
    if gatus is None:
        return abort(404)
    base_url, endpoint_key, auth_header = gatus
    badge_url = f"{base_url}/api/v1/endpoints/{endpoint_key}/{safe_path}"
    req = urllib.request.Request(badge_url)
    if auth_header:
        # Not passed on if Gatus redirects elsewhere (urllib copies ordinary
        # headers to the redirect's target, whatever its host).
        req.add_unredirected_header("Authorization", f"Basic {auth_header}")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # nosec B310
            content = resp.read()
        # Always served as an image: shown on this site's origin, an HTML
        # answer would otherwise render as a page here.
        return current_app.response_class(content, mimetype="image/svg+xml")
    except urllib.error.URLError as exc:
        log.warning("Gatus badge fetch failed (%s): %s", badge_url, repr(exc))
        return abort(503)


# ── A hangar's own airfields (#760) ─────────────────────────────────────────

_AIRFIELD_CODE = re.compile(r"[A-Z0-9]{2,8}")


def _hangar_airfield_or_404(tenant_id: int, airfield_id: int) -> Any:
    from models import HangarAirfield  # pyright: ignore[reportMissingImports]

    field = db.session.get(HangarAirfield, airfield_id)
    if field is None or field.tenant_id != tenant_id:
        abort(404)
    return field


def _save_hangar_airfield(tenant_id: int, field: Any | None) -> ResponseReturnValue:
    """Check the form and save it into *field* (a new one when None), or
    show the form again with what was typed and why it was refused."""
    from models import HangarAirfield, fits_column  # pyright: ignore[reportMissingImports]
    from places.access import PlaceError  # pyright: ignore[reportMissingImports]
    from places.coordinates import (  # pyright: ignore[reportMissingImports]
        coordinate_pair,
    )
    from services.airfields import in_catalogue  # pyright: ignore[reportMissingImports]

    values = {
        "code": request.form.get("code", "").strip().upper(),
        "name": request.form.get("name", "").strip(),
        # A decimal comma, as typed in French or Dutch.
        "latitude": request.form.get("latitude", "").strip().replace(",", "."),
        "longitude": request.form.get("longitude", "").strip().replace(",", "."),
    }
    errors: list[str] = []
    code = values["code"]
    if not _AIRFIELD_CODE.fullmatch(code):
        errors.append(_("The code is 2 to 8 letters or digits."))
    elif in_catalogue(code):
        errors.append(
            _(
                "%(code)s is already in the airfield list: only a field that isn't can be added.",
                code=code,
            )
        )
    elif (
        HangarAirfield.query.filter_by(tenant_id=tenant_id, code=code)
        .filter(HangarAirfield.id != (field.id if field is not None else -1))
        .first()
        is not None
    ):
        errors.append(_("This hangar already has an airfield %(code)s.", code=code))
    if not values["name"]:
        errors.append(_("Enter the airfield's name."))
    elif not fits_column(HangarAirfield.__table__.c.name, values["name"]):
        errors.append(_("The name is too long."))
    lat = lon = 0.0
    try:
        lat, lon = coordinate_pair(values["latitude"], values["longitude"])
    except PlaceError:
        errors.append(_("Enter valid latitude and longitude coordinates."))
    if errors:
        for message in errors:
            flash(message, "danger")
        return render_template(
            "config/airfield_form.html", field=field, values=values
        ), 400

    if field is None:
        field = HangarAirfield(
            tenant_id=tenant_id, created_by_user_id=session["user_id"]
        )
        db.session.add(field)
    field.code = code
    field.name = values["name"]
    field.latitude = lat
    field.longitude = lon
    db.session.commit()
    activity("hangar_airfield.saved", airfield_id=field.id, code=code)
    flash(_("Airfield %(code)s saved.", code=code), "success")
    return redirect(url_for("config.airfields_list"))


@config_bp.route("/airfields/")
@login_required
def airfields_list() -> ResponseReturnValue:
    """The hangar's own airfields: fields not in the airfield list, so data
    checks and GPS imports can measure and name them."""
    from models import HangarAirfield  # pyright: ignore[reportMissingImports]

    tu = current_membership()
    if not tu:
        abort(403)
    fields = (
        HangarAirfield.query.filter_by(tenant_id=tu.tenant_id)
        .order_by(HangarAirfield.code)
        .all()
    )
    return render_template("config/airfields_list.html", fields=fields)


@config_bp.route("/airfields/add", methods=["GET", "POST"])
@login_required
def airfield_add() -> ResponseReturnValue:
    tu = current_membership()
    if not tu:
        abort(403)
    if request.method == "POST":
        return _save_hangar_airfield(tu.tenant_id, None)
    return render_template("config/airfield_form.html", field=None, values=None)


@config_bp.route("/airfields/<int:airfield_id>/edit", methods=["GET", "POST"])
@login_required
def airfield_edit(airfield_id: int) -> ResponseReturnValue:
    tu = current_membership()
    if not tu:
        abort(403)
    field = _hangar_airfield_or_404(tu.tenant_id, airfield_id)
    if request.method == "POST":
        return _save_hangar_airfield(tu.tenant_id, field)
    return render_template("config/airfield_form.html", field=field, values=None)


@config_bp.route("/airfields/<int:airfield_id>/delete", methods=["POST"])
@login_required
def airfield_delete(airfield_id: int) -> ResponseReturnValue:
    tu = current_membership()
    if not tu:
        abort(403)
    field = _hangar_airfield_or_404(tu.tenant_id, airfield_id)
    code = field.code
    db.session.delete(field)
    db.session.commit()
    activity("hangar_airfield.deleted", airfield_id=airfield_id, code=code)
    flash(_("Airfield %(code)s deleted.", code=code), "success")
    return redirect(url_for("config.airfields_list"))


# ── Data checks: flights vs their GPS tracks ─────────────────────────────────


def _data_checks_tenant_id() -> int | None:

    tu = current_membership()
    return tu.tenant_id if tu else None


def _data_check_categories() -> dict[str, str]:
    from services.data_checks import category_labels

    return {kind: str(label) for kind, label in category_labels().items()}


def _data_check_kind(categories: dict[str, str]) -> str | None:
    kind = request.args.get("kind")
    if kind is None or kind in categories:
        return kind
    if request.method == "POST":
        abort(400)
    return None


def _postgres_upgrade_state(user: Any, upgrade_dir: str) -> dict[str, Any] | None:
    """After a PostgreSQL upgrade, what the instance admin's Configuration
    page shows about the old database (services.postgres_upgrade)."""
    from services import postgres_upgrade as pgu

    if user is None or not user.is_instance_admin:
        return None
    note = pgu.read_note(current_app.config.get("BACKUP_FOLDER", "/data/backups"))
    if note is None:
        return None
    return {
        "note": note,
        "backed_up": pgu.backed_up_since(note),
        "requested": bool(upgrade_dir) and pgu.cleanup_requested(upgrade_dir),
        "host_cleanup": bool(upgrade_dir),
    }


@config_bp.route("/postgres-cleanup", methods=["POST"])
@login_required
@require_instance_admin
def postgres_cleanup() -> ResponseReturnValue:
    """Delete the database kept from before a PostgreSQL upgrade: asked of
    the host through the upgrade folder, or, without one-click upgrades,
    the note dismissed once the admin deleted it by hand."""
    from services import postgres_upgrade as pgu

    backups = current_app.config.get("BACKUP_FOLDER", "/data/backups")
    note = pgu.read_note(backups)
    if note is None:
        return redirect(url_for("config.index"))
    if request.form.get("action") == "dismiss":
        pgu.dismiss(backups)
        flash(_("The note about the old database is dismissed."), "success")
        return redirect(url_for("config.index"))
    if not request.form.get("confirm"):
        flash(_("Tick the confirmation first."), "warning")
        return redirect(url_for("config.index"))
    if not pgu.backed_up_since(note):
        flash(
            _("Make a backup of the upgraded database first."),
            "warning",
        )
        return redirect(url_for("config.index"))
    upgrade_dir = os.environ.get("OPENHANGAR_UPGRADE_DIR", "")
    if not upgrade_dir:
        return redirect(url_for("config.index"))
    pgu.request_cleanup(upgrade_dir)
    # The host's launcher only runs docker/upgrade.sh when an upgrade is
    # asked for: the deletion goes with one (and the app is then checked for
    # a newer release, as on the nightly automatic upgrade).
    if not os.path.exists(os.path.join(upgrade_dir, "trigger")):
        from models import User  # pyright: ignore[reportMissingImports]

        user = db.session.get(User, session["user_id"])
        _write_upgrade_trigger(upgrade_dir, user.email if user else "unknown")
    flash(
        _("The old database will be deleted by the server within a minute or two."),
        "success",
    )
    return redirect(url_for("config.index"))


@config_bp.route("/data-checks")
@login_required
def data_checks() -> ResponseReturnValue:
    """Differences between logged flights and their GPS tracks
    (services.data_checks), to correct the logbook or dismiss."""
    from services.data_check_runner import start, status
    from services.data_checks import cached_open_findings

    categories = _data_check_categories()
    kind = _data_check_kind(categories)
    tid = _data_checks_tenant_id()
    groups: list[tuple[Any, list[Any]]] = []
    scan_status = None
    if tid is not None:
        groups, stale = cached_open_findings(tid)
        scan_status = status(tid)
        if (stale or scan_status is None) and scan_status not in ("running", "failed"):
            start(current_app._get_current_object(), tid)  # type: ignore[attr-defined]
            scan_status = "running"
    counts = Counter(finding.kind for _aircraft, group in groups for finding in group)
    records = []
    if tid is not None and kind is None:
        from services.record_integrity import tenant_records

        records = tenant_records(tid)
    if kind is not None:
        groups = [
            (aircraft, matching)
            for aircraft, group in groups
            if (matching := [finding for finding in group if finding.kind == kind])
        ]
    return render_template(
        "config/data_checks.html",
        groups=groups,
        categories=categories,
        counts=counts,
        kind=kind,
        open_total=counts.total(),
        scan_status=scan_status,
        can_run=tid is not None,
        records=records,
    )


@config_bp.route("/data-checks/record/<aircraft_ref:aircraft_id>")
@login_required
def record_integrity_print(aircraft_id: int) -> ResponseReturnValue:
    """One aircraft's record integrity summary as a page to print, for a
    buyer or a new co-owner (#664)."""
    from models import Aircraft, Tenant  # pyright: ignore[reportMissingImports]
    from services.record_integrity import aircraft_record

    tid = _data_checks_tenant_id()
    aircraft = Aircraft.query.filter_by(id=aircraft_id, tenant_id=tid).first()
    if aircraft is None:
        abort(404)
    return render_template(
        "config/record_integrity_print.html",
        aircraft=aircraft,
        record=aircraft_record(aircraft),
        hangar=db.session.get(Tenant, tid),
        today=date.today(),
    )


@config_bp.route("/data-checks/status")
@login_required
def data_checks_status() -> ResponseReturnValue:
    """Whether the data checks running in the background are done
    (data_checks_status.js asks while the page says they're running)."""
    from services.data_check_runner import status

    tid = _data_checks_tenant_id()
    if tid is None:
        return abort(404)
    response = jsonify(status=status(tid) or "none")
    response.headers["Cache-Control"] = "no-store"
    return response


@config_bp.route("/data-checks/run", methods=["POST"])
@login_required
def data_checks_run() -> ResponseReturnValue:
    """Start a full scan and return the last completed results."""
    from services.data_check_runner import start

    tid = _data_checks_tenant_id()
    if tid is not None:
        started = start(current_app._get_current_object(), tid, force=True)  # type: ignore[attr-defined]
        if started:
            flash(_("Data checks started in the background."), "info")
        else:
            flash(_("Data checks are already running."), "info")
    return redirect(url_for("config.data_checks"))


def _data_check_flight(flight_id: int) -> tuple[Any, int]:
    """The flight, on one of the current tenant's aircraft, and that tenant."""
    from models import Aircraft, Flight  # pyright: ignore[reportMissingImports]

    flight = db.session.get(Flight, flight_id)
    ac = db.session.get(Aircraft, flight.aircraft_id) if flight else None
    if ac is None or ac.tenant_id != _data_checks_tenant_id():
        abort(404)
    return flight, int(ac.tenant_id)


@config_bp.route("/data-checks/<int:flight_id>/fix", methods=["POST"])
@login_required
def data_check_fix(flight_id: int) -> ResponseReturnValue:
    """Correct the logbook with the GPS value of one finding."""
    from services.data_check_runner import start
    from services.data_checks import (  # pyright: ignore[reportMissingImports]
        apply_suggestion,
        find,
    )

    kind = _data_check_kind(_data_check_categories())
    flight, tid = _data_check_flight(flight_id)
    key = request.form.get("key", "")
    finding = find(flight, key)
    if finding is None or not apply_suggestion(flight, finding):
        flash(_("This difference no longer applies."), "info")
    else:
        activity(
            "data_check.fixed",
            flight_id=flight.id,
            kind=finding.kind,
            old=finding.logged,
            new=finding.suggestion,
        )
        flash(
            _(
                "Flight corrected: %(old)s → %(new)s. Nothing else was changed; "
                "the flight's notes record the paper logbook value.",
                old=finding.logged or "—",
                new=finding.suggestion,
            ),
            "success",
        )
    db.session.commit()
    start(current_app._get_current_object(), tid)  # type: ignore[attr-defined]
    return redirect(url_for("config.data_checks", kind=kind))


@config_bp.route("/data-checks/<int:flight_id>/dismiss", methods=["POST"])
@login_required
def data_check_dismiss(flight_id: int) -> ResponseReturnValue:
    """Leave one finding as it is; it's no longer listed or counted."""
    from services.data_checks import (  # pyright: ignore[reportMissingImports]
        dismiss_findings,
        find,
        refresh_cached_open_count,
    )

    kind = _data_check_kind(_data_check_categories())
    flight, tid = _data_check_flight(flight_id)
    key = request.form.get("key", "")
    finding = find(flight, key)
    if finding is not None and dismiss_findings([finding], session["user_id"]):
        activity("data_check.dismissed", flight_id=flight.id, key=key)
    flash(_("Difference dismissed."), "info")
    refresh_cached_open_count(tid)
    db.session.commit()
    return redirect(url_for("config.data_checks", kind=kind))


@config_bp.post("/data-checks/dismiss-all")
@login_required
def data_checks_dismiss_all() -> ResponseReturnValue:
    """Dismiss all open findings in the current hangar without editing flights."""
    from services.data_checks import (  # pyright: ignore[reportMissingImports]
        cached_open_findings,
        dismiss_findings,
        refresh_cached_open_count,
    )

    kind = _data_check_kind(_data_check_categories())
    tid = _data_checks_tenant_id()
    if tid is None:
        abort(404)
    groups, _stale = cached_open_findings(tid)
    findings = [
        finding
        for _aircraft, group in groups
        for finding in group
        if kind is None or finding.kind == kind
    ]
    count = dismiss_findings(findings, session["user_id"])
    if count:
        activity("data_check.dismissed_all", count=count)
        flash(
            ngettext(
                "One difference dismissed.",
                "%(n)d differences dismissed.",
                count,
                n=count,
            ),
            "success",
        )
    else:
        flash(_("There are no open differences to dismiss."), "info")
    refresh_cached_open_count(tid)
    db.session.commit()
    return redirect(url_for("config.data_checks", kind=kind))
