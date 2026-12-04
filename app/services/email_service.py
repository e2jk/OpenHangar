"""
Outbound email service.

Configuration is read entirely from environment variables so operators
manage it via their Docker Compose / .env file — no DB row needed.

Required env vars (if OPENHANGAR_SMTP_HOST is unset, all sends are skipped):
  OPENHANGAR_SMTP_HOST      — e.g. smtp.example.com
  OPENHANGAR_SMTP_PORT      — default 587
  OPENHANGAR_SMTP_USER      — SMTP login username
  OPENHANGAR_SMTP_PASSWORD  — SMTP login password
  OPENHANGAR_SMTP_USE_TLS   — "true" (default) uses STARTTLS; "false" for plain SMTP
  OPENHANGAR_SMTP_FROM_ADDRESS— e.g. no-reply@example.com
  OPENHANGAR_SMTP_FROM_NAME — display name, e.g. "OpenHangar"

Optional:
  OPENHANGAR_EMAIL_SUBJECT_PREFIX — "true" (default) prefixes every subject
    with a small-airplane emoji so OpenHangar's notifications are easy to
    pick out in an inbox; "false" disables it; any other value (emoji or
    plain text) is used as a custom prefix instead of the default emoji.

Demo mode (OPENHANGAR_ENV=demo): all sends are silently skipped.
"""

import html as _html
import logging
import os
import smtplib
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any

from init import _env_or_file  # pyright: ignore[reportMissingImports]

log = logging.getLogger(__name__)


class EmailNotConfiguredError(Exception):
    """Raised when OPENHANGAR_SMTP_HOST is not set."""


class EmailSendError(Exception):
    """Raised when the SMTP transaction fails."""


def _smtp_settings() -> dict[str, Any]:
    return {
        "host": os.environ.get("OPENHANGAR_SMTP_HOST", "").strip(),
        "port": int(os.environ.get("OPENHANGAR_SMTP_PORT", "587")),
        "user": os.environ.get("OPENHANGAR_SMTP_USER", "").strip(),
        "password": _env_or_file("SMTP_PASSWORD"),
        "use_tls": os.environ.get("OPENHANGAR_SMTP_USE_TLS", "true").lower()
        not in ("false", "0", "no"),
        "from_address": os.environ.get("OPENHANGAR_SMTP_FROM_ADDRESS", "").strip(),
        "from_name": os.environ.get("OPENHANGAR_SMTP_FROM_NAME", "OpenHangar").strip(),
    }


def get_smtp_status() -> dict[str, Any]:
    """
    Return a dict describing the current SMTP configuration for display in
    the Configuration UI.  Passwords are never included.
    Each value is the env var's value if explicitly set, or None if absent
    (so the UI can distinguish "not set" from a default).
    """

    def _env(key: str) -> str | None:
        v = os.environ.get(key, "").strip()
        return v or None

    host = _env("OPENHANGAR_SMTP_HOST")
    from_address = _env("OPENHANGAR_SMTP_FROM_ADDRESS")
    return {
        "host": host,
        "port": int(os.environ.get("OPENHANGAR_SMTP_PORT", "587")),
        "port_is_default": "OPENHANGAR_SMTP_PORT" not in os.environ,
        "user": _env("OPENHANGAR_SMTP_USER"),
        "password_set": bool(_env_or_file("SMTP_PASSWORD").strip()),
        "use_tls": os.environ.get("OPENHANGAR_SMTP_USE_TLS", "true").lower()
        not in ("false", "0", "no"),
        "use_tls_is_default": "OPENHANGAR_SMTP_USE_TLS" not in os.environ,
        "from_address": from_address,
        "from_name": _env("OPENHANGAR_SMTP_FROM_NAME"),
        "configured": bool(host and from_address),
    }


def _record_health(success: bool) -> None:
    """Update email delivery health counters in AppSetting. Silently no-ops outside app context."""
    try:
        from flask import has_app_context  # pyright: ignore[reportMissingImports]

        if not has_app_context():
            return
        from models import AppSetting, db  # pyright: ignore[reportMissingImports]

        if success:
            now = datetime.now(UTC).isoformat()
            for key, val in [
                ("email_last_success_at", now),
                ("email_consecutive_failures", "0"),
            ]:
                s = db.session.get(AppSetting, key)
                if s:
                    s.value = val
                else:
                    db.session.add(AppSetting(key=key, value=val))
        else:
            s = db.session.get(AppSetting, "email_consecutive_failures")
            count = (int(s.value) + 1) if s and s.value else 1
            if s:
                s.value = str(count)
            else:
                db.session.add(
                    AppSetting(key="email_consecutive_failures", value=str(count))
                )
        db.session.commit()
    except Exception as exc:  # noqa: BLE001 -- non-fatal health tracking, must not break the send path
        log.debug("email health tracking failed (non-fatal): %s", exc)


def get_email_health() -> dict[str, Any]:
    """Return email delivery health dict. Must be called within an app context."""
    if not os.environ.get("OPENHANGAR_SMTP_HOST", "").strip():
        return {
            "status": "unconfigured",
            "consecutive_failures": 0,
            "last_success_at": None,
        }
    try:
        from models import AppSetting, db  # pyright: ignore[reportMissingImports]

        failures_row = db.session.get(AppSetting, "email_consecutive_failures")
        success_row = db.session.get(AppSetting, "email_last_success_at")
        consecutive_failures = (
            int(failures_row.value) if failures_row and failures_row.value else 0
        )
        last_success_at = success_row.value if success_row else None

        if consecutive_failures == 0:
            status = "ok"
        elif last_success_at:
            status = "degraded"
        else:
            status = "never_worked"

        return {
            "status": status,
            "consecutive_failures": consecutive_failures,
            "last_success_at": last_success_at,
        }
    except Exception:  # noqa: BLE001 -- cosmetic health widget, degrade to "ok" rather than 500
        return {"status": "ok", "consecutive_failures": 0, "last_success_at": None}


_QUOTE_PLACEHOLDER = "<!-- QUOTE_PLACEHOLDER -->"
_DEFAULT_SUBJECT_PREFIX = "🛩️"


def _subject_prefix() -> str | None:
    """Return the text to prefix the subject with, or None if disabled.

    OPENHANGAR_EMAIL_SUBJECT_PREFIX is true/false-like ("true"/"1"/"yes",
    "false"/"0"/"no") to toggle the default emoji, or any other short value
    (emoji or plain text) to use as a custom prefix instead.
    """
    raw = os.environ.get("OPENHANGAR_EMAIL_SUBJECT_PREFIX", "true").strip()
    if raw.lower() in ("false", "0", "no"):
        return None
    if raw == "" or raw.lower() in ("true", "1", "yes"):
        return _DEFAULT_SUBJECT_PREFIX
    return raw


def open_smtp_connection(host: str, port: int, *, use_tls: bool) -> smtplib.SMTP:
    """An SMTP connection to the configured server, TLS checked.

    Port 465 is implicit TLS (SMTPS); any other port with TLS on upgrades the
    connection with STARTTLS. Either way the server's certificate and host
    name are verified against the system's trusted authorities, so nobody on
    the network path can pose as the mail server and read the SMTP password
    or the mail. A relay with its own certificate authority is trusted by
    pointing Python's standard ``SSL_CERT_FILE`` variable at that CA bundle.
    """
    if use_tls and port == 465:
        return smtplib.SMTP_SSL(
            host, port, timeout=10, context=ssl.create_default_context()
        )
    conn = smtplib.SMTP(host, port, timeout=10)
    if use_tls:
        conn.ehlo()
        conn.starttls(context=ssl.create_default_context())
        conn.ehlo()
    return conn


# The connection an smtp_batch() keeps open for this thread's sends.
_batch = threading.local()


@contextmanager
def smtp_batch() -> Iterator[None]:
    """Send this thread's e-mails in the block over one SMTP connection,
    opened at the first send, instead of one connection per message: a
    notification to a whole hangar logs in once. A failed send drops the
    connection, and the next one opens a new one."""
    if getattr(_batch, "active", False):
        yield
        return
    _batch.active = True
    try:
        yield
    finally:
        _batch.active = False
        conn = getattr(_batch, "conn", None)
        _batch.conn = None
        if conn is not None:
            # The mail is sent: a server gone at goodbye changes nothing.
            with suppress(smtplib.SMTPException, OSError):
                conn.quit()


def _connection(s: dict[str, Any]) -> smtplib.SMTP:
    """The batch's open connection, else a new logged-in one."""
    conn: smtplib.SMTP | None = getattr(_batch, "conn", None)
    if conn is None:
        conn = open_smtp_connection(s["host"], s["port"], use_tls=s["use_tls"])
        if s["user"]:
            conn.login(s["user"], s["password"])
        if getattr(_batch, "active", False):
            _batch.conn = conn
    return conn


def _drop_connection(conn: smtplib.SMTP | None) -> None:
    """Close a connection a send failed on, so nothing reuses it."""
    if conn is not None and getattr(_batch, "conn", None) is conn:
        _batch.conn = None
    if conn is not None:
        with suppress(OSError):  # already broken: closing is all that's left
            conn.close()


def send_email(
    to: str,
    subject: str,
    text_body: str,
    html_body: str | None = None,
    locale: str = "en",
) -> None:
    """
    Send an email.

    Raises EmailNotConfiguredError if SMTP_HOST is unset.
    Raises EmailSendError on SMTP failure.
    Silently does nothing in demo mode.

    A randomly chosen aviation quote (locale-aware) is appended to the plain-text
    body and injected into the HTML body at the <!-- QUOTE_PLACEHOLDER --> anchor.
    """
    if os.environ.get("OPENHANGAR_ENV") == "demo":
        return

    s = _smtp_settings()
    if not s["host"]:
        raise EmailNotConfiguredError("SMTP_HOST is not configured.")
    if not s["from_address"]:
        raise EmailNotConfiguredError("SMTP_FROM_ADDRESS is not configured.")

    from quotes import random_aviation_quote  # pyright: ignore[reportMissingImports]

    quote = random_aviation_quote(locale)
    text_body = text_body + f"\n\n—\n{quote}"
    if html_body and _QUOTE_PLACEHOLDER in html_body:
        quote_html = (
            f'<p style="font-style:italic;color:#9ca3af;'
            f'margin:12px 0 0;font-size:11px;">{_html.escape(quote)}</p>'
        )
        html_body = html_body.replace(_QUOTE_PLACEHOLDER, quote_html)

    from_header = (
        f"{s['from_name']} <{s['from_address']}>"
        if s["from_name"]
        else s["from_address"]
    )

    prefix = _subject_prefix()
    if prefix:
        subject = f"{prefix} {subject}"

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = from_header
    msg["To"] = to

    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    if html_body:
        msg.attach(MIMEText(html_body, "html", "utf-8"))

    conn = None
    try:
        conn = _connection(s)
        conn.sendmail(s["from_address"], [to], msg.as_bytes())
        if not getattr(_batch, "active", False):
            conn.quit()
        _record_health(success=True)
    except smtplib.SMTPException as exc:
        _drop_connection(conn)
        _record_health(success=False)
        _safe_to = to.replace("\n", " ").replace("\r", " ")
        log.warning("SMTP error sending to %s: %s", _safe_to, str(exc).splitlines()[0])
        raise EmailSendError(str(exc)) from exc
    except OSError as exc:
        _drop_connection(conn)
        _record_health(success=False)
        _safe_to = to.replace("\n", " ").replace("\r", " ")
        log.warning(
            "OS error sending email to %s: %s", _safe_to, str(exc).splitlines()[0]
        )
        raise EmailSendError(str(exc)) from exc
