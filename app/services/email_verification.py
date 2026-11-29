"""Email verification primitives shared by the invitation flows."""

import hashlib
import hmac
import secrets
import time
from email.errors import HeaderParseError
from email.headerregistry import Address

from flask import current_app
from models import LoginThrottle, User, db, fits_column
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from services import capability_tokens, login_throttle


def normalize_address(value: str) -> str:
    email = value.strip().lower()
    try:
        if not fits_column(User.email, email) or not email.isascii():
            raise ValueError("Invalid address")
        address = Address(addr_spec=email)
        email = address.addr_spec.lower()
        if (
            any(c.isspace() for c in value.strip())
            or not email.isascii()
            or any(c.isspace() for c in email)
            or not address.username
            or "." not in address.domain
            or not fits_column(User.email, email)
        ):
            raise ValueError("Invalid address")
    except HeaderParseError as exc:
        raise ValueError("Invalid address") from exc
    return email


def new_code() -> tuple[str, str]:
    return f"{secrets.randbelow(1_000_000):06d}", secrets.token_urlsafe(32)


def code_digest(code: str, nonce: str, scope: str) -> str:
    return hmac.new(
        str(current_app.config["SECRET_KEY"]).encode(),
        f"{scope}:v1:{nonce}:{code}".encode(),
        hashlib.sha256,
    ).hexdigest()


def claim_send(email: str) -> bool:
    """One delivery per address per minute across browsers and both flows."""
    login_throttle.purge_expired()
    now = int(time.time())
    table = LoginThrottle.__table__
    insert = pg_insert if db.engine.dialect.name == "postgresql" else sqlite_insert
    claimed = db.session.execute(
        insert(table)
        .values(
            # Keep the existing passport throttle key across app upgrades.
            key="passport-mail:" + capability_tokens.email_digest(email),
            failures=0,
            window_expires_at=now + 60,
        )
        .on_conflict_do_update(
            index_elements=[table.c.key],
            set_={"window_expires_at": now + 60},
            where=table.c.window_expires_at <= now,
        )
        .returning(table.c.key)
    ).scalar_one_or_none()
    db.session.commit()
    return claimed is not None
