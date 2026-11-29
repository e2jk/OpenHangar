"""Membership permissions independent of pilot-role permissions."""

from typing import Any

from flask import abort, session
from models import (
    Passport,
    PassportParticipant,
    PassportSeries,
    PassportSeriesMember,
    TenantUser,
    User,
    db,
)
from utils import current_membership

from passports.participation import active_participation


def accessible_passports() -> Any:
    membership = current_membership()
    uid = session.get("user_id")
    if membership is None or uid is None:
        return Passport.query.filter(db.false())
    return passports_for_user(membership.tenant_id, uid)


def passports_for_user(tenant_id: int, user_id: int) -> Any:
    """Explicit account scope for account-export contributors and trusted jobs."""
    membership_exists = (
        db.session.query(TenantUser.user_id)
        .join(User, User.id == TenantUser.user_id)
        .filter(
            TenantUser.tenant_id == tenant_id,
            TenantUser.user_id == user_id,
            User.is_active.is_(True),
        )
        .exists()
        .correlate(None)
    )
    accepted = db.select(PassportParticipant.passport_id).where(
        PassportParticipant.user_id == user_id,
        *active_participation(),
    )
    group_memberships = db.select(PassportSeriesMember.series_id).where(
        PassportSeriesMember.user_id == user_id,
        PassportSeriesMember.tenant_id == tenant_id,
        PassportSeriesMember.is_active.is_(True),
        PassportSeriesMember.blocked.is_(False),
    )
    return Passport.query.filter(
        membership_exists,
        Passport.tenant_id == tenant_id,
        db.or_(Passport.is_group.is_(False), Passport.series_id.in_(group_memberships)),
        db.or_(
            db.and_(Passport.is_group.is_(False), Passport.owner_user_id == user_id),
            Passport.id.in_(accepted),
        ),
    )


def require_passport(passport_id: int) -> Passport:
    passport: Passport | None = (
        accessible_passports().filter(Passport.id == passport_id).first()
    )
    if passport is None:
        abort(404)
    return passport


def accessible_group_series() -> Any:
    membership = current_membership()
    uid = session.get("user_id")
    if membership is None or uid is None:
        return PassportSeries.query.filter(db.false())
    return _group_series_for_user(membership.tenant_id, uid)


def has_accessible_passports() -> bool:
    """Whether to show passport navigation without loading its records."""
    membership = current_membership()
    uid = session.get("user_id")
    if membership is None or uid is None:
        return False
    rows = passports_for_user(membership.tenant_id, uid)
    groups = _group_series_for_user(membership.tenant_id, uid)
    return bool(db.session.scalar(db.select(db.or_(rows.exists(), groups.exists()))))


def _group_series_for_user(tenant_id: int, uid: int) -> Any:
    return PassportSeries.query.join(
        PassportSeriesMember, PassportSeriesMember.series_id == PassportSeries.id
    ).filter(
        PassportSeries.tenant_id == tenant_id,
        PassportSeries.is_group.is_(True),
        PassportSeriesMember.user_id == uid,
        PassportSeriesMember.tenant_id == tenant_id,
        PassportSeriesMember.is_active.is_(True),
        PassportSeriesMember.blocked.is_(False),
    )
