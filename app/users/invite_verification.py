"""Verify the address selected by a user accepting a link-only invitation."""

import hmac
import re

import pw_hash
from flask import session
from flask_babel import get_locale
from flask_babel import gettext as _
from models import AuthChallenge, UserInvitation, db
from services import (
    auth_challenges,
    capability_tokens,
    email_service,
    email_verification,
)

KEY = "invite_email_verification"
_MAX_ATTEMPTS = 5


class VerificationError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def begin(invitation: UserInvitation, email: str, password: str) -> None:
    if not email_verification.claim_send(email):
        raise VerificationError(
            _("Please wait a minute before requesting another verification email."), 429
        )
    code, nonce = email_verification.new_code()
    auth_challenges.issue(
        KEY,
        KEY,
        payload={
            "invitation_id": invitation.id,
            "invitation_digest": capability_tokens.digest(invitation.token),
            "email": email,
            "password_hash": pw_hash.hash(password),
            "code_hash": email_verification.code_digest(code, nonce, KEY),
            "nonce": nonce,
            "attempts": 0,
        },
    )
    try:
        email_service.send_email(
            email,
            _("Verify your OpenHangar email"),
            _(
                "Your verification code is %(code)s. It expires in 10 minutes. "
                "If you did not request it, ignore this email.",
                code=code,
            ),
            locale=str(get_locale()),
        )
    except (email_service.EmailNotConfiguredError, email_service.EmailSendError) as exc:
        challenge = auth_challenges.get(KEY, KEY)
        if challenge is not None:
            auth_challenges.consume(challenge)
            db.session.commit()
        session.pop(KEY, None)
        raise VerificationError(
            _(
                "We could not send the verification email. Please try again or contact the instance administrator."
            ),
            503,
        ) from exc


def pending(invitation: UserInvitation) -> AuthChallenge | None:
    challenge = auth_challenges.get(KEY, KEY)
    if (
        challenge is None
        or challenge.payload["invitation_id"] != invitation.id
        or challenge.payload["invitation_digest"]
        != capability_tokens.digest(invitation.token)
    ):
        return None
    return challenge


def consume(challenge: AuthChallenge, code: str) -> tuple[str, str]:
    # Lock before checking or incrementing attempts so concurrent submissions
    # with the same browser token cannot bypass the attempt limit.
    active = (
        AuthChallenge.query.filter_by(token_hash=challenge.token_hash)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if active is None:
        raise VerificationError(
            _("This email verification has expired. Start again from the invitation."),
            409,
        )
    payload = active.payload
    if payload["attempts"] >= _MAX_ATTEMPTS:
        raise VerificationError(
            _("Too many incorrect codes. Request a new verification email."), 429
        )
    if not re.fullmatch(r"[0-9]{6}", code) or not hmac.compare_digest(
        email_verification.code_digest(code, payload["nonce"], KEY),
        payload["code_hash"],
    ):
        active.payload = {**payload, "attempts": payload["attempts"] + 1}
        db.session.commit()
        raise VerificationError(_("That verification code is not correct."))
    if not auth_challenges.consume(active):
        raise VerificationError(
            _("This email verification has expired. Start again from the invitation."),
            409,
        )
    return payload["email"], payload["password_hash"]
