import enum
import hashlib
import secrets
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, ClassVar

from flask_sqlalchemy import SQLAlchemy  # pyright: ignore[reportMissingImports]
from services.hangar_time import hangar_today
from sqlalchemy import (
    BigInteger,
    Column,
    Float,
    Integer,
    Numeric,
    SmallInteger,
    String,
    event,
    inspect,
    select,
    text,
    update,
)
from sqlalchemy import false as sa_false
from sqlalchemy.orm import Session, validates

db = SQLAlchemy()


def N_(s: str) -> str:
    """Marks a string for pybabel extraction without translating it here —
    this model layer has no i18n dependency by design (see
    MaintenanceTrigger.service_basis), so the actual gettext() lookup
    happens later, at the template/route layer that renders a *LABELS
    dict value. A no-op at runtime; its literal-string argument is what
    lets pybabel discover these msgids despite them only being selected
    dynamically (by dict key) rather than passed straight to gettext()."""
    return s


def holds_non_demo_data(db: SQLAlchemy) -> bool:
    """True when the database holds accounts but no demo slot: a real
    instance, which demo mode's wipe must never touch.

    A demo database always has its visitor slots (demo_seed), and a real
    instance never does, so they mark which kind this is — including demo
    databases built before this check existed.
    """
    inspector = inspect(db.engine)
    if not inspector.has_table("users"):
        return False
    with db.engine.connect() as conn:
        if conn.execute(text("SELECT 1 FROM users LIMIT 1")).first() is None:
            return False
        if not inspector.has_table("demo_slots"):
            return True
        return conn.execute(text("SELECT 1 FROM demo_slots LIMIT 1")).first() is None


def _add_months(start: date, months: int) -> date:
    """`start` plus calendar months, the day clamped to the month's end
    (31 January + 1 month = 28/29 February)."""
    import calendar

    month_index = start.month - 1 + months
    year, month = start.year + month_index // 12, month_index % 12 + 1
    return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))


def next_due_date(start: date, interval_days: int) -> date:
    """Next due date `interval_days` after `start`, never later than the
    calendar deadline the interval stands for.

    Intervals are stored in days, months as 30 and years as 365 (the AMP
    import's "1MO" / "1YR"). A multiple of 365 is also read as that many
    calendar years, and a multiple of 30 as that many calendar months, and the
    earlier date wins: "1MO" from 31 January is due 28 February, not 2 March.
    A real 30-day interval comes due at most two days early, never late.
    """
    from datetime import timedelta

    by_days = start + timedelta(days=interval_days)
    if interval_days % 365 == 0:
        return min(by_days, _add_months(start, interval_days // 365 * 12))
    if interval_days % 30 == 0:
        return min(by_days, _add_months(start, interval_days // 30))
    return by_days


def reset_schema(db: SQLAlchemy) -> None:
    """Drop and recreate the demo database's public schema, then rebuild tables.

    Demo mode never runs Alembic migrations (see docker-init-db.py) and its
    Postgres volume persists across image updates. db.drop_all() only drops
    tables declared in the *current* models — a renamed/removed model (e.g.
    a past FlightEntry -> Flight rename) leaves the old physical table behind,
    invisible to drop_all() but still enforcing its FK constraints, which can
    block dropping tables that are still declared. Nuking the whole schema
    sidesteps that: nothing survives for a stale constraint to reference.

    On SQLite (dev/test), schemas don't work this way and each test already
    starts from a fresh in-memory database, so just create_all().
    """
    if db.engine.dialect.name == "postgresql":
        with db.engine.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
    db.create_all()


class Role(str, enum.Enum):
    ADMIN = "admin"
    OWNER = "owner"
    PILOT = "pilot"  # Pilot/Renter: log flights + view own; no config/cost edits
    MAINTENANCE = (
        "maintenance"  # Maintenance: view+update maintenance; no flights/aircraft edits
    )
    VIEWER = "viewer"  # Read-only across tenant
    STUDENT = "student"  # Student pilot — requires instructor sign-off on solo entries
    INSTRUCTOR = "instructor"  # Flight instructor — can countersign student entries


class OperatingModel(str, enum.Enum):
    SOLE_PILOT = "sole_pilot"
    SOLE_OPERATOR = "sole_operator"
    SHARED_OWNERSHIP = "shared_ownership"
    FLIGHT_CLUB = "flight_club"
    FLIGHT_SCHOOL = "flight_school"


class PermissionBit:
    """Bitmask constants for UserAircraftAccess.permissions_mask."""

    VIEW_AIRCRAFT = 0x01
    EDIT_AIRCRAFT = 0x02
    READ_MAINT_FULL = 0x04
    READ_MAINT_LIMITED = 0x08
    WRITE_MAINTENANCE = 0x10
    EDIT_COMPONENTS = 0x20
    WRITE_LOGBOOK = 0x40
    RESERVE_AIRCRAFT = 0x80
    ALL = 0xFF

    # Default masks per role (used when no explicit per-aircraft row exists)
    ROLE_DEFAULTS: ClassVar[dict[str, int]] = {
        "admin": ALL,
        "owner": ALL,
        "pilot": VIEW_AIRCRAFT | READ_MAINT_LIMITED | WRITE_LOGBOOK | RESERVE_AIRCRAFT,
        # Students log flights like pilots (booking stays a pilot's role) until
        # the Flying School phase brings supervised flows; an admin can remove
        # it per aircraft.
        "student": VIEW_AIRCRAFT | READ_MAINT_LIMITED | WRITE_LOGBOOK,
        "instructor": VIEW_AIRCRAFT
        | READ_MAINT_FULL
        | WRITE_LOGBOOK
        | RESERVE_AIRCRAFT,
        "maintenance": VIEW_AIRCRAFT
        | EDIT_AIRCRAFT
        | READ_MAINT_FULL
        | WRITE_MAINTENANCE
        | EDIT_COMPONENTS,
        "viewer": VIEW_AIRCRAFT | READ_MAINT_FULL,
    }


class Tenant(db.Model):
    __tablename__ = "tenants"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(128), nullable=False)
    slug = db.Column(db.String(64), nullable=True, unique=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    require_totp = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    users = db.relationship(
        "TenantUser", back_populates="tenant", cascade="all, delete-orphan"
    )
    aircraft = db.relationship(
        "Aircraft", back_populates="tenant", cascade="all, delete-orphan"
    )


class User(db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    auth_version = db.Column(
        db.String(32), nullable=False, default=lambda: secrets.token_hex(16)
    )
    totp_secret = db.Column(db.String(64), nullable=True, default=None)
    # Last TOTP time step accepted (RFC 6238 §5.2): a code is accepted once, in
    # any worker, by an atomic conditional UPDATE (services/totp.py).
    totp_last_step = db.Column(db.BigInteger, nullable=True, default=None)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    name = db.Column(db.String(128), nullable=True)
    language = db.Column(db.String(8), nullable=True, default="en")
    theme = db.Column(db.String(8), nullable=True, default=None)
    # Legacy account-wide capability flags, no longer read: the flags now
    # live on each TenantUser membership (migration ce32ed9d9ea6 copied them).
    is_pilot = db.Column(db.Boolean, nullable=False, default=False)
    is_maintenance = db.Column(db.Boolean, nullable=False, default=False)
    view_only = db.Column(db.Boolean, nullable=False, default=False)
    # Phase 29: instance-level super admin — set on the very first user created
    is_instance_admin = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    tenants = db.relationship(
        "TenantUser", back_populates="user", cascade="all, delete-orphan"
    )

    @property
    def display_name(self) -> str:
        return (self.name or "").strip() or self.email.split("@")[0]


class AuthSession(db.Model):
    """Revocable login, bound to the user's credentials and selected tenant."""

    __tablename__ = "auth_sessions"

    token_hash = db.Column(db.String(64), primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True
    )
    credential_binding = db.Column(db.String(64), nullable=False)
    expires_at = db.Column(db.BigInteger, nullable=False, index=True)


class AuthChallenge(db.Model):
    """Expiring authentication state; browsers receive only an opaque token."""

    __tablename__ = "auth_challenges"

    token_hash = db.Column(db.String(64), primary_key=True)
    purpose = db.Column(db.String(32), nullable=False)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    credential_binding = db.Column(db.String(64), nullable=True)
    expires_at = db.Column(db.BigInteger, nullable=False, index=True)
    payload = db.Column(db.JSON, nullable=False)


class LoginThrottle(db.Model):
    """Failed sign-in attempts per client address or e-mail, shared by every
    worker and kept across restarts (services/login_throttle.py)."""

    __tablename__ = "login_throttles"

    key = db.Column(db.String(320), primary_key=True)
    failures = db.Column(db.Integer, nullable=False, default=0)
    window_expires_at = db.Column(db.BigInteger, nullable=False, index=True)
    blocked_until = db.Column(db.BigInteger, nullable=True)


class TenantUser(db.Model):
    __tablename__ = "tenant_users"
    __table_args__ = (
        db.CheckConstraint(
            "access_scope IN ('full', 'personal', 'logbook')",
            name="ck_tenant_users_access_scope",
        ),
        # 'logbook' is a Personal account that also keeps its own pilot
        # logbook: still no role, so no fleet, reservation or maintenance access.
        db.CheckConstraint(
            "(access_scope = 'full' AND role IS NOT NULL) OR (access_scope IN ('personal', 'logbook') AND role IS NULL)",
            name="ck_tenant_users_scoped_role",
        ),
    )

    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True
    )
    access_scope = db.Column(
        db.String(24), nullable=False, default="full", server_default="full"
    )
    # Explicit None must stay NULL, never silently receive the OWNER default.
    role = db.Column(db.Enum(Role).evaluates_none(), nullable=True, default=Role.OWNER)
    # Capability flags, orthogonal to role, set by this hangar's admins and
    # applying in this hangar only (not on the account: another hangar the
    # account belongs to must neither change nor inherit them).
    is_pilot = db.Column(
        db.Boolean, nullable=False, default=False, server_default=sa_false()
    )
    is_maintenance = db.Column(
        db.Boolean, nullable=False, default=False, server_default=sa_false()
    )
    view_only = db.Column(
        db.Boolean, nullable=False, default=False, server_default=sa_false()
    )

    user = db.relationship("User", back_populates="tenants")
    tenant = db.relationship("Tenant", back_populates="users")


class UserAircraftAccess(db.Model):
    """Grants a non-owner/admin user explicit access to a specific aircraft."""

    __tablename__ = "user_aircraft_access"

    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), primary_key=True
    )
    # Phase 23: optional override mask; when NULL the role's default mask applies
    permissions_mask = db.Column(db.Integer, nullable=True)


class UserAllAircraftAccess(db.Model):
    """Grants a user access to every aircraft in a tenant (past and future).

    Admin users bypass access checks entirely and never need this row.
    For non-admin users, this row grants access to every aircraft in the
    tenant using the supplied permissions_mask (or the role default when NULL).
    """

    __tablename__ = "user_all_aircraft_access"

    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True
    )
    permissions_mask = db.Column(db.Integer, nullable=True)


class UserInvitation(db.Model):
    """Time-limited invitation for a new user to join a tenant."""

    __tablename__ = "user_invitations"

    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(
        db.String(64),
        unique=True,
        nullable=False,
        default=lambda: secrets.token_urlsafe(32),
    )
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    invited_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    email = db.Column(db.String(255), nullable=True)
    display_name = db.Column(db.String(128), nullable=True)
    role = db.Column(db.Enum(Role), nullable=False, default=Role.PILOT)
    aircraft_ids = db.Column(db.JSON, nullable=True)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    accepted_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    tenant = db.relationship("Tenant")
    invited_by = db.relationship("User", foreign_keys=[invited_by_user_id])

    @property
    def is_expired(self) -> bool:
        exp = self.expires_at
        # SQLite returns naive datetimes; compare with naive UTC in that case
        if exp.tzinfo is None:
            return datetime.now(UTC).replace(tzinfo=None) > exp
        return datetime.now(UTC) > exp

    @property
    def is_accepted(self) -> bool:
        return self.accepted_at is not None


# ── Phase 29: Password Reset Token ───────────────────────────────────────────


class PasswordResetToken(db.Model):
    """One-time password reset token generated by the instance admin for a tenant owner.

    Only the SHA-256 digest of the link's token is stored (`token`): a copy
    of the database or a backup gives no usable link. The link's own value
    is `raw_token` on a newly created row, shown once to the admin."""

    __tablename__ = "password_reset_tokens"

    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(64), unique=True, nullable=False)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    generated_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    used_at = db.Column(db.DateTime(timezone=True), nullable=True)

    user = db.relationship("User", foreign_keys=[user_id])
    generated_by = db.relationship("User", foreign_keys=[generated_by_user_id])

    def __init__(self, **kwargs: Any) -> None:
        raw = kwargs.pop("token", None) or secrets.token_urlsafe(32)
        super().__init__(token=self.digest(raw), **kwargs)
        self.raw_token = raw

    @staticmethod
    def digest(raw: str) -> str:
        return hashlib.sha256(raw.encode()).hexdigest()

    @classmethod
    def find(cls, raw: str) -> "PasswordResetToken | None":
        return cls.query.filter_by(token=cls.digest(raw)).first()

    @property
    def is_expired(self) -> bool:
        exp = self.expires_at
        if exp.tzinfo is None:
            return datetime.now(UTC).replace(tzinfo=None) > exp
        return datetime.now(UTC) > exp

    @property
    def is_used(self) -> bool:
        return self.used_at is not None


# ── Phase 26: Tenant Profile ─────────────────────────────────────────────────


class TenantProfile(db.Model):
    """Instance-level profile collected during the onboarding wizard."""

    __tablename__ = "tenant_profiles"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    operating_model = db.Column(db.Enum(OperatingModel), nullable=True)
    # 0 → logbook-only (no aircraft UI)
    # 1 → single-aircraft (hides fleet-level widgets)
    # N → show "Add aircraft" CTA until N aircraft exist
    planned_aircraft_count = db.Column(db.Integer, nullable=True)
    allows_rental = db.Column(db.Boolean, nullable=False, default=False)
    club_name = db.Column(db.String(128), nullable=True)
    school_name = db.Column(db.String(128), nullable=True)
    organisation_name = db.Column(db.String(128), nullable=True)
    setup_complete = db.Column(db.Boolean, nullable=False, default=False)
    # Phase 34: optional email subject prefix, e.g. "[MyClub]"
    email_subject_prefix = db.Column(db.String(64), nullable=True)
    # Phase 37c: "off" | "warn" | "block" — enforcement level when a renter
    # (non is_owner user) books an aircraft without a valid RenterAuthorization.
    rental_authorization_policy = db.Column(
        db.String(8), nullable=False, default="warn"
    )
    # Phase 37f: "warn" | "block" — enforcement level when creating/confirming a
    # reservation on an aircraft with an open grounding snag. Owners always get
    # warn-level at most (they may be booking the aircraft for the shop visit).
    grounded_reservation_policy = db.Column(
        db.String(8), nullable=False, default="warn"
    )
    # Phase 41: "admin" | "self" — who may start a personal pilot logbook on a
    # Personal account: only an administrator, or the account holder too.
    personal_logbook_policy = db.Column(
        db.String(8), nullable=False, default="admin", server_default="admin"
    )
    # Phase 39c: days a co-owner capital balance may stay negative before the
    # billing dashboard flags it. Only editable/read on a shared_ownership
    # tenant — see config.update_profile's gating.
    co_owner_overdue_days = db.Column(db.Integer, nullable=False, default=30)

    # cascade="all, delete-orphan" on the backref: without it, deleting a
    # Tenant object through the ORM (e.g. the demo-seed wipe cycle) tries to
    # NULL this row's NOT NULL tenant_id instead of deleting it, since this
    # is the only Tenant-side relationship that previously relied solely on
    # the DB's ondelete=CASCADE rather than mirroring it at the ORM level
    # (see Tenant.users/Tenant.aircraft above).
    tenant = db.relationship(
        "Tenant",
        backref=db.backref("profile", uselist=False, cascade="all, delete-orphan"),
    )


# ── Phase 1: Aircraft & Component Models ──────────────────────────────────────


# Application-level component type constants.
# Stored as plain strings in the DB so new types never require a migration.
class ComponentType:
    AIRFRAME = "airframe"
    ENGINE = "engine"
    PROPELLER = "propeller"
    AVIONICS = "avionics"
    OTHER = "other"

    ALL: ClassVar[set[str]] = {AIRFRAME, ENGINE, PROPELLER, AVIONICS, OTHER}


class Aircraft(db.Model):
    __tablename__ = "aircraft"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    registration = db.Column(db.String(16), nullable=False)
    make = db.Column(db.String(64), nullable=False)
    model = db.Column(db.String(64), nullable=False)
    year = db.Column(db.Integer, nullable=True)
    has_flight_counter = db.Column(db.Boolean, nullable=False, default=True)
    flight_counter_offset = db.Column(db.Numeric(3, 1), nullable=False, default=0.3)
    # Cumulative corrections for the installed meters, independent of the
    # per-flight estimate above. Raw logbook readings are preserved.
    engine_meter_offset = db.Column(db.Numeric(8, 1), nullable=True)
    flight_meter_offset = db.Column(db.Numeric(8, 1), nullable=True)
    fuel_flow = db.Column(
        db.Numeric(6, 2), nullable=True
    )  # typical fuel consumption in L/h
    home_airfield_id = db.Column(
        db.Integer,
        db.ForeignKey("passport_airfield_identities.id", ondelete="SET NULL"),
        nullable=True,
    )
    cruise_speed_knots = db.Column(db.Numeric(6, 2), nullable=True)
    home_airfield = db.relationship(
        "PassportAirfieldIdentity", foreign_keys=[home_airfield_id]
    )
    fuel_type = db.Column(
        db.String(8), nullable=False, default="avgas"
    )  # "avgas" | "jet_a1"
    # When this aircraft is usually refuelled ("before" | "after"): the
    # airframe import's side for a fuel quantity with no before/after note,
    # and the side the flight form lists first. None: not set — the import
    # takes after, the form lists before then after.
    refuel_timing = db.Column(db.String(8), nullable=True)
    # Oil consumption warning threshold in L/h; null = no warning on the
    # cost dashboard.
    oil_warning_lph = db.Column(db.Numeric(4, 2), nullable=True)
    # Both insurance_expiry and arc_expiry are synced caches, kept in step with
    # the currently-active (non-superseded) Document of the matching doc_type
    # by app/documents/routes.py — not directly user-editable.
    insurance_expiry = db.Column(db.Date, nullable=True)
    arc_expiry = db.Column(db.Date, nullable=True)
    # Retained for older databases and downgrades. Durations always use tenths.
    logbook_time_precision = db.Column(
        db.String(16), nullable=False, default="tenth_hour"
    )
    # Phase 36: optional engine-overhaul reserve accrual rate, surfaced as a
    # line item on the cost dashboard; null = not configured.
    reserve_hourly_rate = db.Column(db.Numeric(8, 2), nullable=True)
    # Phase 39: hourly rate charged to the flying co-owner, and the date from
    # which co-owner billing considers expenses/flights. Both null until the
    # owners form is first saved.
    co_owner_hourly_rate = db.Column(db.Numeric(8, 2), nullable=True)
    co_owner_billing_start = db.Column(db.Date, nullable=True)
    # Phase 39g: reserve/overhaul fund contribution — at most one of the two
    # may be set (mode exclusivity validated on the owners form, not here).
    reserve_contribution_hourly = db.Column(db.Numeric(8, 2), nullable=True)
    reserve_contribution_monthly = db.Column(db.Numeric(8, 2), nullable=True)
    # Archived (sold/retired) aircraft keep their full history but are hidden
    # from active-fleet views, reservations, and notification passes.
    archived_at = db.Column(db.DateTime(timezone=True), nullable=True)
    # Free-text "about this aircraft" blurb shown only on the public showcase
    # page (ShareToken.access_level == "showcase") — never on the owner-facing
    # aircraft pages or the operational summary/full share tiers.
    showcase_blurb = db.Column(db.Text, nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    tenant = db.relationship("Tenant", back_populates="aircraft")
    components = db.relationship(
        "Component", back_populates="aircraft", cascade="all, delete-orphan"
    )
    flights = db.relationship(
        "Flight", back_populates="aircraft", cascade="all, delete-orphan"
    )
    maintenance_triggers = db.relationship(
        "MaintenanceTrigger", back_populates="aircraft", cascade="all, delete-orphan"
    )
    expenses = db.relationship(
        "Expense", back_populates="aircraft", cascade="all, delete-orphan"
    )
    refuels = db.relationship(
        "Refuel", back_populates="aircraft", cascade="all, delete-orphan"
    )
    fuel_tanks = db.relationship(
        "AircraftFuelTank",
        back_populates="aircraft",
        cascade="all, delete-orphan",
        order_by="AircraftFuelTank.sort_order",
    )
    documents = db.relationship(
        "Document",
        back_populates="aircraft",
        cascade="all, delete-orphan",
        single_parent=True,
        foreign_keys="Document.aircraft_id",
        primaryjoin="Document.aircraft_id == Aircraft.id",
    )
    share_tokens = db.relationship(
        "ShareToken",
        back_populates="aircraft",
        cascade="all, delete-orphan",
    )
    snags = db.relationship(
        "Snag",
        back_populates="aircraft",
        cascade="all, delete-orphan",
    )
    maintenance_downtimes = db.relationship(
        "MaintenanceDowntime",
        back_populates="aircraft",
        cascade="all, delete-orphan",
    )
    wb_config = db.relationship(
        "WeightBalanceConfig",
        back_populates="aircraft",
        cascade="all, delete-orphan",
        uselist=False,
    )
    reservations = db.relationship(
        "Reservation",
        back_populates="aircraft",
        cascade="all, delete-orphan",
    )
    booking_settings = db.relationship(
        "AircraftBookingSettings",
        back_populates="aircraft",
        cascade="all, delete-orphan",
        uselist=False,
    )
    amp_declaration = db.relationship(
        "AmpDeclaration",
        back_populates="aircraft",
        cascade="all, delete-orphan",
        uselist=False,
    )
    amp_revisions = db.relationship(
        "AmpRevision",
        back_populates="aircraft",
        cascade="all, delete-orphan",
        order_by="AmpRevision.revision_date.asc().nullslast(), AmpRevision.id.asc()",
    )
    photos = db.relationship(
        "AircraftPhoto",
        back_populates="aircraft",
        cascade="all, delete-orphan",
        order_by="AircraftPhoto.sort_order",
    )
    airworthiness_statuses = db.relationship(
        "AirworthinessDocumentStatus",
        back_populates="aircraft",
        cascade="all, delete-orphan",
    )
    installed_stcs = db.relationship(
        "InstalledSTC",
        back_populates="aircraft",
        cascade="all, delete-orphan",
    )
    ad_sb_items = db.relationship(
        "AdSbItem",
        back_populates="aircraft",
        cascade="all, delete-orphan",
        order_by="AdSbItem.reference",
    )
    avionics_units = db.relationship(
        "AvionicsUnit",
        back_populates="aircraft",
        cascade="all, delete-orphan",
        order_by="AvionicsUnit.role",
    )
    equipment_wishlist_items = db.relationship(
        "EquipmentWishlistItem",
        back_populates="aircraft",
        cascade="all, delete-orphan",
        order_by="EquipmentWishlistItem.created_at",
    )
    owners = db.relationship(
        "AircraftOwner",
        back_populates="aircraft",
        cascade="all, delete-orphan",
        order_by="AircraftOwner.share_pct.desc()",
    )

    @property
    def total_engine_hours(self) -> float | None:
        return self.engine_hours_by_id([self.id])[self.id]

    @property
    def total_flight_hours(self) -> float | None:
        return self.flight_hours_by_id([self.id])[self.id]

    @staticmethod
    def engine_hours_by_id(aircraft_ids: list[int]) -> dict[int, float | None]:
        return Aircraft._meter_hours_by_id(
            aircraft_ids,
            Flight.engine_time_counter_end,
            Flight.engine_time,
            Aircraft.engine_meter_offset,
        )

    @staticmethod
    def flight_hours_by_id(aircraft_ids: list[int]) -> dict[int, float | None]:
        return Aircraft._meter_hours_by_id(
            aircraft_ids,
            Flight.flight_time_counter_end,
            Flight.flight_time,
            Aircraft.flight_meter_offset,
        )

    @staticmethod
    def _meter_hours_by_id(
        aircraft_ids: list[int], counter: Any, duration: Any, offset: Any
    ) -> dict[int, float | None]:
        """Read the latest meter and advance it by subsequent unmetered time.

        Keep missing readings distinct from zero so maintenance can fall back
        to its other meter. A fleet lookup uses the same query as a single
        aircraft and returns one row per aircraft with a recorded reading.
        """
        totals: dict[int, float | None] = dict.fromkeys(aircraft_ids)
        if not aircraft_ids:
            return totals

        flights = (
            db.select(
                Flight.aircraft_id,
                counter.label("reading"),
                duration.label("duration"),
                db.func.count(counter)
                .over(
                    partition_by=Flight.aircraft_id,
                    order_by=(
                        Flight.date.desc(),
                        Flight.departure_time.desc().nullslast(),
                        Flight.id.desc(),
                    ),
                    rows=(None, 0),
                )
                .label("reading_count"),
            )
            .where(Flight.aircraft_id.in_(aircraft_ids))
            .subquery()
        )
        # In newest-first order, zero readings means a flight is after the
        # latest reading. The first non-null reading supplies the baseline.
        base = db.func.max(flights.c.reading).filter(flights.c.reading_count == 1)
        later_time = db.func.sum(flights.c.duration).filter(
            flights.c.reading_count == 0
        )
        rows = db.session.execute(
            db.select(
                flights.c.aircraft_id,
                base + db.func.coalesce(later_time, 0) + db.func.coalesce(offset, 0),
            )
            .join(Aircraft, Aircraft.id == flights.c.aircraft_id)
            .group_by(flights.c.aircraft_id, offset)
            .having(base.is_not(None))
        )
        for aircraft_id, total in rows:
            totals[aircraft_id] = float(total)
        return totals

    @property
    def total_landings(self) -> "int | None":
        """Current cumulative landing count — sum of landing_count across all
        flight entries (unlike the engine/flight hour counters, landings
        aren't a running total already, so this sums rather than maxes)."""
        val = db.session.execute(
            db.select(db.func.sum(Flight.landing_count)).where(
                Flight.aircraft_id == self.id
            )
        ).scalar()
        return int(val) if val is not None else None

    @staticmethod
    def landings_by_id(aircraft_ids: "list[int]") -> "dict[int, int | None]":
        """Current cumulative landing count for a whole fleet in one aggregate
        query. Returns an entry for every requested id (None when the
        aircraft has no flight entries with a recorded landing count)."""
        totals: dict[int, int | None] = {aid: None for aid in aircraft_ids}
        if not aircraft_ids:
            return totals
        rows = db.session.execute(
            db.select(
                Flight.aircraft_id,
                db.func.sum(Flight.landing_count),
            )
            .where(Flight.aircraft_id.in_(aircraft_ids))
            .group_by(Flight.aircraft_id)
        ).all()
        for aid, total in rows:
            totals[aid] = int(total) if total is not None else None
        return totals

    @property
    def is_archived(self) -> bool:
        return self.archived_at is not None

    @property
    def is_grounded(self) -> bool:
        """True when any unresolved grounding snag exists, or insurance/the
        ARC has expired."""

        today = hangar_today()
        insurance = self.insurance_covered_until
        if insurance is not None and insurance < today:
            return True
        arc = self.arc_covered_until
        if arc is not None and arc < today:
            return True
        return any(s.is_grounding and s.is_open for s in self.snags)

    def _covered_until(self, doc_type: str, cached: date | None) -> date | None:
        """Through a renewal already on file (services.document_lifecycle),
        so a renewal uploaded ahead of time stops "expiring soon" warnings
        and takes over on its start date even before the daily job syncs
        the cached date. The cached date itself when no document backs it
        (e.g. demo/seed data that sets it directly)."""
        from services import (  # pyright: ignore[reportMissingImports]
            document_lifecycle,
        )

        # Remembered on this instance (one request / session): a page asks
        # for the status, the grounded check and the date several times.
        # document_lifecycle.refresh clears it when the documents change;
        # the key also changes with the day and the cached date.
        memo: dict[tuple[str, date, date | None], date | None] | None = getattr(
            self, "_coverage_memo", None
        )
        if memo is None:
            memo = self._coverage_memo = {}
        key = (doc_type, hangar_today(), cached)
        if key not in memo:
            memo[key] = (
                document_lifecycle.coverage_until(
                    document_lifecycle.Owner(aircraft_id=self.id), doc_type
                )
                or cached
            )
        return memo[key]

    @property
    def insurance_covered_until(self) -> date | None:
        return self._covered_until(DocType.INSURANCE_CERT, self.insurance_expiry)

    @property
    def arc_covered_until(self) -> date | None:
        return self._covered_until(DocType.ARC, self.arc_expiry)

    @staticmethod
    def _expiry_status(expiry: date | None) -> str:
        """Return 'expired', 'expiring_soon' (≤30 days), or 'ok' for a given date."""
        if expiry is None:
            return "ok"
        delta = (expiry - hangar_today()).days
        if delta < 0:
            return "expired"
        if delta <= 30:
            return "expiring_soon"
        return "ok"

    @property
    def insurance_status(self) -> str:
        """Return 'expired', 'expiring_soon' (≤30 days), or 'ok' — for
        coverage through any renewal already on file."""
        return self._expiry_status(self.insurance_covered_until)

    @property
    def arc_status(self) -> str:
        """Return 'expired', 'expiring_soon' (≤30 days), or 'ok' — for
        coverage through any renewal already on file."""
        return self._expiry_status(self.arc_covered_until)


class AircraftPhoto(db.Model):
    __tablename__ = "aircraft_photos"
    __table_args__ = (db.Index("ix_aircraft_photos_aircraft_id", "aircraft_id"),)

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    filename = db.Column(db.String(512), nullable=False)
    original_filename = db.Column(db.String(256), nullable=False)
    sort_order = db.Column(db.Integer, nullable=False, default=1)
    uploaded_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    uploaded_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    aircraft = db.relationship("Aircraft", back_populates="photos")


class Component(db.Model):
    """
    A generic aircraft component (engine, propeller, avionics, …).

    Common fields live as columns; type-specific attributes go in `extras` (JSON).
    `removed_at = NULL` means the component is currently installed.
    `position` disambiguates multiple components of the same type, e.g. "left" / "right"
    for a twin-engine aircraft.
    """

    __tablename__ = "components"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    # Plain string, validated at application layer — no DB ENUM so new types
    # never require a schema migration.
    type = db.Column(db.String(32), nullable=False)
    # Optional slot label: "left", "right", "1", "2", "center", …
    position = db.Column(db.String(32), nullable=True)

    make = db.Column(db.String(64), nullable=False)
    model = db.Column(db.String(64), nullable=False)
    serial_number = db.Column(db.String(64), nullable=True)
    # Hours on this component when it was installed on this aircraft
    time_at_install = db.Column(db.Numeric(8, 1), nullable=True)

    installed_at = db.Column(db.Date, nullable=True)
    removed_at = db.Column(db.Date, nullable=True)  # NULL = currently installed

    # Life limits: hours between overhauls (TBO) and/or a calendar life limit
    # (e.g. 12-year rubber hoses).  overhauled_at_hours records the component
    # hours at the last overhaul — it resets the TBO reference point without
    # touching history; overhauled_on is the matching date for the records.
    tbo_hours = db.Column(db.Numeric(8, 1), nullable=True)
    life_limit_date = db.Column(db.Date, nullable=True)
    overhauled_at_hours = db.Column(db.Numeric(8, 1), nullable=True)
    overhauled_on = db.Column(db.Date, nullable=True)

    # Type-specific attributes (blade count, TBO, firmware version, …)
    extras = db.Column(db.JSON, nullable=True)

    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    aircraft = db.relationship("Aircraft", back_populates="components")
    documents = db.relationship(
        "Document",
        back_populates="component",
        cascade="all, delete-orphan",
    )
    easa_source_nodes = db.relationship(
        "EASASourceNode",
        back_populates="component",
        cascade="all, delete-orphan",
    )
    airworthiness_documents = db.relationship(
        "AirworthinessDocument",
        back_populates="component",
        cascade="all, delete-orphan",
        foreign_keys="AirworthinessDocument.component_id",
    )
    # Phase 40: no cascade — deleting a component unscopes (SET NULL) rather
    # than deletes its maintenance triggers, per MaintenanceTrigger.component_id.
    maintenance_triggers = db.relationship(
        "MaintenanceTrigger", back_populates="component"
    )


# ── Phase 3: Flight Logging ───────────────────────────────────────────────────


class CrewRole:
    PIC = "PIC"
    IP = "IP"
    SP = "SP"
    COPILOT = "COPILOT"
    STUDENT = "STUDENT"
    ALL: ClassVar[list[str]] = [PIC, IP, SP, COPILOT, STUDENT]
    # N_()-marked: rendered through gettext() at the template layer, not here.
    LABELS: ClassVar[dict[str, str]] = {
        PIC: N_("PIC"),
        IP: N_("Instructor"),
        SP: N_("Safety Pilot"),
        COPILOT: N_("Co-Pilot"),
        STUDENT: N_("Student"),
    }


# ── GPS Track (standalone, linkable from Flight) ──────────────────────────────


class GpsTrack(db.Model):
    __tablename__ = "gps_tracks"

    id = db.Column(db.Integer, primary_key=True)
    source_filename = db.Column(db.String(256), nullable=True)
    # The kept original file(s) this track was extracted from, relative to
    # the uploads folder (services.gps_archive), in time order — several
    # when one flight's log is split over files (e.g. the logger lost power
    # in flight) or segments were combined (services.gps_link). None for
    # tracks imported before originals were linked.
    source_files = db.Column(db.JSON, nullable=True)
    device_id = db.Column(db.String(64), nullable=True, index=True)
    block_off_utc = db.Column(db.DateTime(timezone=True), nullable=True)
    block_on_utc = db.Column(db.DateTime(timezone=True), nullable=True)
    # Up to 8: a hangar's own airfield code (HangarAirfield) is named too.
    departure_icao = db.Column(db.String(8), nullable=True)
    arrival_icao = db.Column(db.String(8), nullable=True)
    geojson = db.Column(db.JSON, nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    # Render cache for the default (landscape, low-res) single-flight PNG/GIF,
    # cleared whenever the track changes (services.gps_link._store).
    # Rendered images, read only by their own endpoints: deferred so that
    # loading a track (maps, lists, the dashboard) never pulls them.
    cached_png = db.deferred(db.Column(db.LargeBinary, nullable=True))
    cached_gif = db.deferred(db.Column(db.LargeBinary, nullable=True))
    # The track's simplified line for maps of many flights
    # (services.track_overview), kept up to date by the listener below.
    overview = db.Column(db.JSON, nullable=True)
    # The overview's [west, south, east, north] (services.track_overview),
    # so a map's camera plan needn't walk every track's points on each
    # page load; kept up to date with the overview by the listener below.
    overview_bounds = db.Column(db.JSON, nullable=True)
    # Landings the track shows, touch-and-goes included
    # (services.gps_link.track_landings), compared with the logbook by the
    # data checks; kept up to date by the listener below. None when it
    # can't tell: a recording that started or ended in flight, or a track
    # imported before landings were counted (its stored points are thinned
    # and carry no times — too little to find a touch-and-go in).
    landing_count = db.Column(db.Integer, nullable=True)


@event.listens_for(Aircraft.registration, "set")
def _forget_aircraft_url_refs(_target: Any, _value: Any, _old: Any, _init: Any) -> None:
    """A renamed aircraft's links must use its new registration: drop the
    request's cache of aircraft URL segments (utils.AircraftRefConverter)."""
    from flask import g, has_app_context

    if has_app_context():
        from utils import AIRCRAFT_URL_REFS

        g.pop(AIRCRAFT_URL_REFS, None)


@event.listens_for(GpsTrack, "before_insert")
@event.listens_for(GpsTrack, "before_update")
def _refresh_track_overview(_mapper: Any, _connection: Any, track: GpsTrack) -> None:
    from services.gps_link import (  # pyright: ignore[reportMissingImports]
        track_landings,
    )
    from services.track_overview import (  # pyright: ignore[reportMissingImports]
        overview_bounds,
        overview_coords,
    )
    from sqlalchemy import inspect as _inspect  # pyright: ignore[reportMissingImports]

    geojson_changed = _inspect(track).attrs.geojson.history.has_changes()
    if geojson_changed or track.overview is None:
        track.overview = overview_coords(track.geojson)
        track.overview_bounds = overview_bounds(track.overview)
    if geojson_changed:
        track.landing_count = track_landings(track.geojson)


class GpsFileRemoval(db.Model):
    """A GPS file taken off a flight's track (services.gps_removal): the part
    of the track it gave, kept so the removal can be undone, and where its
    original file went — the trash folder, purged TRASH_DAYS later. Kept
    after that as a record of who removed what."""

    __tablename__ = "gps_file_removals"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    flight_id = db.Column(
        db.Integer,
        db.ForeignKey("flights.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # "2025-06-25 EGSU → EGSC" — still readable once the flight is gone.
    flight_label = db.Column(db.String(96), nullable=True)
    removed_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    removed_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    # "removed" (from the flight's page) | "import_undone" (Undo import) |
    # "flight_deleted" (the flight was deleted)
    reason = db.Column(db.String(16), nullable=False, default="removed")
    # [{"path": original path under the uploads folder, "trash": its path in
    # the trash, or None when it wasn't moved (missing, or still used)}]
    files = db.Column(db.JSON, nullable=False, default=list)
    # The removed part of the track: start, end, taxi, files, coords.
    part = db.Column(db.JSON, nullable=True)
    restored_at = db.Column(db.DateTime(timezone=True), nullable=True)
    purged_at = db.Column(db.DateTime(timezone=True), nullable=True)

    removed_by = db.relationship("User", foreign_keys=[removed_by_user_id])


class LogbookEntryType:
    FLIGHT = "flight"
    FSTD = "fstd"  # synthetic training device / simulator session
    ALL: ClassVar[set[str]] = {FLIGHT, FSTD}


class FstdType:
    FFS = "FFS"
    FTD = "FTD"
    FNPT = "FNPT"
    BITD = "BITD"
    AATD = "AATD"
    ALL: ClassVar[list[str]] = [FFS, FTD, FNPT, BITD, AATD]


class Flight(db.Model):
    """Unified logbook record — one row per real-world flight (or FSTD
    session), covering both the airframe-log ("aircraft side") and the
    EASA FCL.050 pilot-log ("pilot side") views of it, replacing the old
    FlightEntry + FlightCrew + PilotLogbookEntry three-table split.

    Covers all three real-world cases: (1) a managed aircraft flown by a
    pilot with no OpenHangar account (aircraft_id set, pic_user_id NULL,
    pic_name free text); (2) a pilot with an account flying an aircraft
    not managed here (aircraft_id NULL, other_aircraft_* free text,
    pic_user_id set); (3) both managed (aircraft_id and pic_user_id both
    set). At most one additional occupant is tracked via the
    second_crew_* identity fields (mirrors the pre-refactor FlightCrew's
    2-slot cap — every crew-creating code path already stopped at 2).

    EASA figures (night/instrument/cross-country time, landings,
    single_pilot_se/me, multi_pilot, the function_* breakdown, entry_type/
    fstd_*) live once on the row, not duplicated per pilot slot — they
    describe the flight/session itself (or, for function_*, are already
    unambiguously tied to a slot by column name), not a specific occupant.

    Two independent engine/flight duration tracks live side by side:
    departure_time/arrival_time + engine_time_counter_*/engine_time (engine
    start/end, pilot-log-facing) vs. takeoff_time/landing_time +
    flight_time_counter_*/flight_time (flight start/end, airframe-log-
    facing). Neither pair is derived from the other.
    Letting PIC and a second crew member log different figures for the
    same real flight was a bug in the old two-table design, not a
    feature — this schema makes that impossible by construction.
    """

    __tablename__ = "flights"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=True
    )
    # Free-text aircraft descriptor for flights on an aircraft not managed
    # in this instance (aircraft_id NULL) — mirrors PilotLogbookEntry's old
    # aircraft_type/_icao/registration. When aircraft_id is set, the type/
    # registration are derived live from the Aircraft join instead.
    other_aircraft_type = db.Column(db.String(64), nullable=True)
    other_aircraft_type_icao = db.Column(db.String(16), nullable=True)
    other_aircraft_registration = db.Column(db.String(16), nullable=True)

    date = db.Column(db.Date, nullable=False)
    # Widened from the old FlightEntry's strict 4-char ICAO-only String —
    # a standalone entry (rental/FSTD) may log a free-text place instead.
    departure_icao = db.Column(db.String(64), nullable=True)
    arrival_icao = db.Column(db.String(64), nullable=True)
    # Engine start/end (block-off/block-on — engine assumed on at block-off).
    # Pairs with engine_time_counter_*/engine_time below and feeds the pilot
    # logbook. Distinct from takeoff_time/landing_time (the flight/airborne
    # segment, pairs with flight_time_counter_*/flight_time, feeds the
    # airframe logbook) — the two pairs are never defaulted from each other.
    departure_time = db.Column(db.Time, nullable=True)
    arrival_time = db.Column(db.Time, nullable=True)
    # Flight start/end (wheels-up/wheels-down) — see comment above.
    takeoff_time = db.Column(db.Time, nullable=True)
    landing_time = db.Column(db.Time, nullable=True)
    flight_time = db.Column(db.Numeric(4, 1), nullable=True)
    nature_of_flight = db.Column(db.String(100), nullable=True)
    passenger_count = db.Column(db.Integer, nullable=True)
    landing_count = db.Column(db.Integer, nullable=True)
    flight_time_counter_start = db.Column(db.Numeric(8, 1), nullable=True)
    flight_time_counter_end = db.Column(db.Numeric(8, 1), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    engine_time_counter_start = db.Column(db.Numeric(8, 1), nullable=True)
    engine_time_counter_end = db.Column(db.Numeric(8, 1), nullable=True)
    # Raw engine-hours duration for this flight (engine counter end minus
    # start, no offset) — distinct from flight_time, which approximates the
    # airborne segment. Engine/propeller TBO tracking sums this, not
    # flight_time (see services/component_limits.py).
    engine_time = db.Column(db.Numeric(4, 1), nullable=True)
    flight_counter_photo = db.Column(db.String(255), nullable=True)
    engine_counter_photo = db.Column(db.String(255), nullable=True)
    # Pre-flight counterparts of the two columns above — taken before
    # departure (e.g. at block-off) rather than after shutdown. Independent
    # of the post-flight photos: a flight can have neither, either, or both.
    flight_counter_photo_preflight = db.Column(db.String(255), nullable=True)
    engine_counter_photo_preflight = db.Column(db.String(255), nullable=True)
    # Refueling before and after are independent events — a flight can have
    # neither, either, or both (e.g. topped off before departure, then
    # topped off again after landing).
    fuel_added_before_qty = db.Column(db.Numeric(8, 2), nullable=True)
    fuel_added_before_unit = db.Column(db.String(8), nullable=True)
    fuel_added_after_qty = db.Column(db.Numeric(8, 2), nullable=True)
    fuel_added_after_unit = db.Column(db.String(8), nullable=True)
    fuel_remaining_qty = db.Column(db.Numeric(8, 2), nullable=True)
    # Fuel left per tank, for aircraft with several tanks: a snapshot list of
    # {"tank": <tank name>, "liters": <float>} in the aircraft's tank order
    # at the time (names, not tank ids — the aircraft form recreates its
    # tank rows on every save). fuel_remaining_qty is then their sum; it
    # stays the figure everything else uses. None when only a total is known.
    fuel_remaining_by_tank = db.Column(db.JSON, nullable=True)
    fuel_photo = db.Column(db.String(255), nullable=True)
    # Same independence as the fuel_added_before/after pair above — oil can
    # be topped off before departure, after landing, or both.
    oil_added_before_l = db.Column(db.Numeric(4, 2), nullable=True)
    oil_added_after_l = db.Column(db.Numeric(4, 2), nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    # Last change through the ORM — lets services.data_checks tell which
    # aircraft's flights changed since their consistency checks last ran.
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    # ── EASA FCL.050 pilot-log figures (shared, once per row) ─────────────────
    night_time = db.Column(db.Numeric(4, 1), nullable=True)
    instrument_time = db.Column(db.Numeric(4, 1), nullable=True)
    cross_country = db.Column(db.Numeric(4, 1), nullable=True)
    landings_day = db.Column(db.Integer, nullable=True)
    landings_night = db.Column(db.Integer, nullable=True)
    single_pilot_se = db.Column(db.Numeric(4, 1), nullable=True)
    single_pilot_me = db.Column(db.Numeric(4, 1), nullable=True)
    multi_pilot = db.Column(db.Numeric(4, 1), nullable=True)
    # Each already unambiguously tied to a slot by name: function_pic is
    # always the pic_* slot's hours; whichever of the other three is
    # non-null belongs to the second_crew_* slot, per second_crew_role.
    function_pic = db.Column(db.Numeric(4, 1), nullable=True)
    function_copilot = db.Column(db.Numeric(4, 1), nullable=True)
    function_dual = db.Column(db.Numeric(4, 1), nullable=True)
    function_instructor = db.Column(db.Numeric(4, 1), nullable=True)

    # EASA AMC1 FCL.050 column 10 — FSTD/simulator sessions (LogbookEntryType constant)
    entry_type = db.Column(
        db.String(16),
        nullable=False,
        default=LogbookEntryType.FLIGHT,
        server_default=LogbookEntryType.FLIGHT,
    )
    fstd_type = db.Column(db.String(16), nullable=True)  # FstdType constant
    fstd_duration = db.Column(db.Numeric(4, 1), nullable=True)

    # ── Crew identity slots ────────────────────────────────────────────────────
    pic_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    pic_name = db.Column(db.String(128), nullable=True)
    second_crew_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    second_crew_name = db.Column(db.String(128), nullable=True)
    second_crew_role = db.Column(db.String(16), nullable=True)  # CrewRole constant
    # Personal remark per slot — only ever edited by the pilot in that slot,
    # unlike the shared `notes` (see flights/shared_flight.py).
    pic_remarks = db.Column(db.Text, nullable=True)
    second_crew_remarks = db.Column(db.Text, nullable=True)
    # Who logged the flight. While they're still linked to a slot, only they
    # (plus tenant owners/admins, for managed aircraft) edit the shared
    # fields; the other linked pilot suggests corrections instead. NULL for
    # rows created before this was tracked → every linked pilot may edit.
    created_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    # Phase 30: GPS import
    source = db.Column(db.String(32), nullable=True)
    # "gps_import" | "import" | "logbook_import" | None — see docs/backlog.md
    # "Step 2" for how this is used to flag rows needing the other side's data.
    gps_import_batch_id = db.Column(
        db.Integer,
        db.ForeignKey("aircraft_gps_import_batches.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Logbook photos it was read from and saved with (#689): the pages stay
    # with the flights they created.
    logbook_photo_update_id = db.Column(
        db.Integer,
        db.ForeignKey("logbook_photo_updates.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Bulk airframe logbook import (CSV/Excel)
    airframe_import_batch_id = db.Column(
        db.Integer,
        db.ForeignKey("airframe_import_batches.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    airframe_import_batch = db.relationship(
        "AirframeImportBatch", foreign_keys=[airframe_import_batch_id]
    )
    # Pilot logbook import (CSV/Excel) — independent of airframe_import_batch_id
    # above; a row can carry both once it's been touched from both sides.
    import_batch_id = db.Column(
        db.Integer,
        db.ForeignKey("logbook_import_batches.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    block_off_utc = db.Column(db.DateTime(timezone=True), nullable=True)
    block_on_utc = db.Column(db.DateTime(timezone=True), nullable=True)
    gps_track_id = db.Column(
        db.Integer,
        db.ForeignKey("gps_tracks.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Phase 37d: auto-linked when this flight falls inside a confirmed
    # reservation's dispatch window for the same pilot.
    reservation_id = db.Column(
        db.Integer,
        db.ForeignKey("reservations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    aircraft = db.relationship("Aircraft", back_populates="flights")
    reservation = db.relationship("Reservation", back_populates="flights")
    gps_track = db.relationship("GpsTrack", foreign_keys=[gps_track_id])
    logbook_photo_update = db.relationship("LogbookPhotoUpdate")
    gps_import_batch = db.relationship(
        "AircraftGpsImportBatch", foreign_keys=[gps_import_batch_id]
    )
    import_batch = db.relationship("LogbookImportBatch", foreign_keys=[import_batch_id])
    pic_user = db.relationship("User", foreign_keys=[pic_user_id])
    second_crew_user = db.relationship("User", foreign_keys=[second_crew_user_id])
    expenses = db.relationship("Expense", back_populates="flight_entry")
    documents = db.relationship(
        "Document",
        back_populates="flight_entry",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        # Matches the standard airframe-log ordering (date DESC, id DESC per aircraft).
        db.Index(
            "ix_flights_aircraft_id_date_id",
            aircraft_id,
            date.desc(),
            id.desc(),
        ),
        # Match the old per-pilot logbook ordering (date DESC, id DESC per
        # pilot) for each identity slot — "my logbook" is
        # WHERE pic_user_id = :uid OR second_crew_user_id = :uid.
        db.Index(
            "ix_flights_pic_user_id_date_id",
            pic_user_id,
            date.desc(),
            id.desc(),
        ),
        db.Index(
            "ix_flights_second_crew_user_id_date_id",
            second_crew_user_id,
            date.desc(),
            id.desc(),
        ),
    )

    @property
    def total_flight_time(self):
        parts = [self.single_pilot_se, self.single_pilot_me, self.multi_pilot]
        vals = [float(p) for p in parts if p is not None]
        return round(sum(vals), 1) if vals else None

    # Aircraft descriptor, resolved live from the managed Aircraft when
    # aircraft_id is set (Aircraft.make/model rarely changes) rather than
    # denormalized onto this row — falls back to the free-text
    # other_aircraft_* columns for a standalone (aircraft_id NULL) row.
    @property
    def display_aircraft_type(self) -> str | None:
        if self.aircraft_id and self.aircraft:
            return f"{self.aircraft.make} {self.aircraft.model}".strip()
        return self.other_aircraft_type

    @property
    def display_aircraft_type_icao(self) -> str | None:
        if self.aircraft_id and self.aircraft:
            return getattr(self.aircraft, "aircraft_type_icao", None)
        return self.other_aircraft_type_icao

    @property
    def display_registration(self) -> str | None:
        if self.aircraft_id and self.aircraft:
            return self.aircraft.registration
        return self.other_aircraft_registration

    def slot_for(self, user_id: int | None) -> str | None:
        """The crew slot ("pic" / "second") *user_id* is linked to, if any."""
        if user_id is None:
            return None
        if self.pic_user_id == user_id:
            return "pic"
        if self.second_crew_user_id == user_id:
            return "second"
        return None

    def visible_function_fields(self, user_id: int | None) -> set[str]:
        """function_* columns to show *user_id* in their logbook: on a flight
        shared with another linked pilot, only their own slot's hours."""
        if self.other_linked_user_ids(user_id):
            if self.slot_for(user_id) == "pic":
                return {"function_pic"}
            if self.slot_for(user_id) == "second":
                return {"function_copilot", "function_dual", "function_instructor"}
        return {
            "function_pic",
            "function_copilot",
            "function_dual",
            "function_instructor",
        }

    def personal_remark_for(self, user_id: int | None) -> str | None:
        slot = self.slot_for(user_id)
        if slot == "pic":
            remark: str | None = self.pic_remarks
            return remark
        if slot == "second":
            remark = self.second_crew_remarks
            return remark
        return None

    def other_linked_user_ids(self, user_id: int | None) -> set[int]:
        """Accounts linked to either crew slot, other than *user_id* — the
        pilots whose logbooks a delete by *user_id* must not touch (see
        flights/crew_removal.py)."""
        return {
            uid
            for uid in (self.pic_user_id, self.second_crew_user_id)
            if uid is not None and uid != user_id
        }


# ── Crew invites (ask another pilot to confirm their slot on a flight) ────────


class PilotPreflightCheck(db.Model):
    """A private assessment of the conditions recorded before a flight."""

    __tablename__ = "pilot_preflight_checks"
    __table_args__ = (
        db.UniqueConstraint("user_id", "flight_id", name="uq_preflight_author_flight"),
        db.Index("ix_preflight_flight_id", "flight_id"),
        db.Index("ix_preflight_aircraft_id", "aircraft_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="SET NULL"), nullable=True
    )
    flight_id = db.Column(
        db.Integer, db.ForeignKey("flights.id", ondelete="SET NULL"), nullable=True
    )
    captured_at = db.Column(db.DateTime(timezone=True), nullable=False)
    saved_at = db.Column(db.DateTime(timezone=True), nullable=False)
    answers = db.Column(db.JSON, nullable=False)
    snapshot = db.Column(db.JSON, nullable=False)
    borderline_flag = db.Column(db.Boolean, nullable=False)


class FlightDebrief(db.Model):
    """Reflections owned by a pilot, independent of the shared flight notes."""

    __tablename__ = "flight_debriefs"
    __table_args__ = (
        db.UniqueConstraint("user_id", "flight_id", name="uq_flight_debrief_author"),
        db.Index("ix_flight_debriefs_flight_id", "flight_id"),
    )
    ANSWER_LIMIT = 500

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    flight_id = db.Column(
        db.Integer, db.ForeignKey("flights.id", ondelete="CASCADE"), nullable=False
    )
    surprise = db.Column(db.String(ANSWER_LIMIT))
    workload = db.Column(db.String(ANSWER_LIMIT))
    skill = db.Column(db.String(ANSWER_LIMIT))
    decision = db.Column(db.String(ANSWER_LIMIT))
    goal = db.Column(db.String(ANSWER_LIMIT))
    goal_completed_at = db.Column(db.DateTime(timezone=True))


class CrewSlot:
    """Which of a Flight row's two identity slots an invite targets."""

    PIC = "pic"  # pic_user_id / pic_name
    SECOND = "second"  # second_crew_user_id / second_crew_name / second_crew_role
    ALL: ClassVar[list[str]] = [PIC, SECOND]


class CrewInviteStatus:
    PENDING = "pending"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    # The inviter changed/removed the name, or the slot got filled another way.
    CANCELLED = "cancelled"
    ALL: ClassVar[list[str]] = [PENDING, ACCEPTED, DECLINED, CANCELLED]


class CrewInviteKind:
    # The logger named a pilot; that pilot confirms or declines.
    INVITE = "invite"
    # A pilot found the flight already logged (duplicate warning) and asks to
    # be added; the pilot who owns the flight's shared fields approves.
    CLAIM = "claim"
    ALL: ClassVar[list[str]] = [INVITE, CLAIM]


class FlightCrewInvite(db.Model):
    """A request to link ``invited_user_id`` into one of a flight's crew slots.

    ``kind`` says who answers it: for an invite (a pilot named another pilot
    of the same tenant) the invited pilot confirms or declines; for a claim (a
    pilot asks to be added to a flight someone else logged) the pilot who owns
    the flight's shared fields approves or declines. Either way, on acceptance
    the user id is written into the slot and the flight appears in that
    pilot's logbook.

    The slot's user id is deliberately *not* set while the request is
    pending, so an unconfirmed flight never counts towards that pilot's totals
    or currency.
    """

    __tablename__ = "flight_crew_invites"

    id = db.Column(db.Integer, primary_key=True)
    flight_id = db.Column(
        db.Integer,
        db.ForeignKey("flights.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    slot = db.Column(db.String(16), nullable=False)  # CrewSlot constant
    invited_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    invited_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    status = db.Column(
        db.String(16),
        nullable=False,
        default=CrewInviteStatus.PENDING,
        server_default=CrewInviteStatus.PENDING,
    )
    kind = db.Column(
        db.String(16),
        nullable=False,
        default=CrewInviteKind.INVITE,
        server_default=CrewInviteKind.INVITE,
    )
    # Claims only: the second-crew role the claiming pilot says they flew as,
    # applied on approval when the flight doesn't name one yet.
    requested_role = db.Column(db.String(16), nullable=True)  # CrewRole constant
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    responded_at = db.Column(db.DateTime(timezone=True), nullable=True)

    flight = db.relationship(
        "Flight",
        backref=db.backref(
            "crew_invites", cascade="all, delete-orphan", passive_deletes=True
        ),
    )
    invited_user = db.relationship("User", foreign_keys=[invited_user_id])
    invited_by = db.relationship("User", foreign_keys=[invited_by_user_id])

    __table_args__ = (
        db.Index(
            "ix_flight_crew_invites_invited_user_id_status",
            invited_user_id,
            status,
        ),
    )


class CorrectionStatus:
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    ALL: ClassVar[list[str]] = [PENDING, ACCEPTED, REJECTED]


class FlightCorrectionSuggestion(db.Model):
    """A linked pilot who may not edit a shared flight's common fields
    proposes new values; the pilot who logged it accepts (applied for both)
    or rejects. ``changes`` maps field name → [old, new] canonical strings
    (flights/shared_flight.py)."""

    __tablename__ = "flight_correction_suggestions"

    id = db.Column(db.Integer, primary_key=True)
    flight_id = db.Column(
        db.Integer,
        db.ForeignKey("flights.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    suggested_by_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    changes = db.Column(db.JSON, nullable=False)
    status = db.Column(
        db.String(16),
        nullable=False,
        default=CorrectionStatus.PENDING,
        server_default=CorrectionStatus.PENDING,
    )
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    responded_at = db.Column(db.DateTime(timezone=True), nullable=True)

    flight = db.relationship(
        "Flight",
        backref=db.backref(
            "correction_suggestions", cascade="all, delete-orphan", passive_deletes=True
        ),
    )
    suggested_by = db.relationship("User", foreign_keys=[suggested_by_user_id])


# ── Pilot Profile ──────────────────────────────────────────────────────────────


class PilotProfile(db.Model):
    __tablename__ = "pilot_profiles"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    home_airfield_id = db.Column(
        db.Integer,
        db.ForeignKey("passport_airfield_identities.id", ondelete="SET NULL"),
        nullable=True,
    )
    home_airfield = db.relationship(
        "PassportAirfieldIdentity", foreign_keys=[home_airfield_id]
    )
    license_number = db.Column(db.String(64), nullable=True)
    medical_expiry = db.Column(db.Date, nullable=True)
    sep_expiry = db.Column(db.Date, nullable=True)
    first_solo_date = db.Column(db.Date, nullable=True)
    ppl_issue_date = db.Column(db.Date, nullable=True)

    user = db.relationship("User")


# ── Personal minimums ──────────────────────────────────────────────────────────


class PersonalMinimumsStatus:
    DRAFT = "draft"
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    ALL: ClassVar[set[str]] = {DRAFT, ACTIVE, SUPERSEDED}


class PersonalMinimumsTag:
    """Small semantic vocabulary — binding an item to one of these lets the
    app compute a recency nudge for it (the two MAX_DAYS_* tags only; the
    other two are display-only in v1, see docs/backlog.md). Stored as a
    plain string so new tags never need a migration."""

    MAX_DAYS_SINCE_LAST_FLIGHT = "max_days_since_last_flight"
    MAX_DAYS_SINCE_INSTRUCTOR_FLIGHT = "max_days_since_instructor_flight"
    MANOEUVRES_PRACTICE_INTERVAL_MONTHS = "manoeuvres_practice_interval_months"
    MIN_FUEL_RESERVE_MINUTES = "min_fuel_reserve_minutes"

    ALL: ClassVar[set[str]] = {
        MAX_DAYS_SINCE_LAST_FLIGHT,
        MAX_DAYS_SINCE_INSTRUCTOR_FLIGHT,
        MANOEUVRES_PRACTICE_INTERVAL_MONTHS,
        MIN_FUEL_RESERVE_MINUTES,
    }
    # Tags with an automatic recency check in v1 (see backlog decisions log).
    HAS_RECENCY_CHECK: ClassVar[set[str]] = {
        MAX_DAYS_SINCE_LAST_FLIGHT,
        MAX_DAYS_SINCE_INSTRUCTOR_FLIGHT,
    }


class PersonalMinimumsRevision(db.Model):
    """A pilot's personal minimums document, versioned: draft (editable) ->
    active (published, immutable) -> superseded (immutable, kept for
    history). At most one draft and one active per pilot at a time
    (enforced in route logic, not a DB constraint — see pilots/routes.py)."""

    __tablename__ = "personal_minimums_revisions"
    __table_args__ = (
        db.UniqueConstraint(
            "user_id", "revision_number", name="uq_personal_minimums_revision"
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    revision_number = db.Column(db.Integer, nullable=False)
    status = db.Column(
        db.String(16), nullable=False, default=PersonalMinimumsStatus.DRAFT
    )
    published_on = db.Column(db.Date, nullable=True)
    experience_hours = db.Column(db.Numeric(6, 1), nullable=True)
    experience_note = db.Column(db.String(128), nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    user = db.relationship("User")
    sections = db.relationship(
        "PersonalMinimumsSection",
        back_populates="revision",
        cascade="all, delete-orphan",
        order_by="PersonalMinimumsSection.sort_order",
    )


class PersonalMinimumsSection(db.Model):
    __tablename__ = "personal_minimums_sections"

    id = db.Column(db.Integer, primary_key=True)
    revision_id = db.Column(
        db.Integer,
        db.ForeignKey("personal_minimums_revisions.id", ondelete="CASCADE"),
        nullable=False,
    )
    title = db.Column(db.String(128), nullable=False)
    sort_order = db.Column(db.Integer, nullable=False, default=0)

    revision = db.relationship("PersonalMinimumsRevision", back_populates="sections")
    items = db.relationship(
        "PersonalMinimumsItem",
        back_populates="section",
        cascade="all, delete-orphan",
        order_by="PersonalMinimumsItem.sort_order",
    )


class PersonalMinimumsItem(db.Model):
    __tablename__ = "personal_minimums_items"

    id = db.Column(db.Integer, primary_key=True)
    section_id = db.Column(
        db.Integer,
        db.ForeignKey("personal_minimums_sections.id", ondelete="CASCADE"),
        nullable=False,
    )
    label = db.Column(db.String(128), nullable=False)
    value = db.Column(db.Text, nullable=True)
    semantic_tag = db.Column(
        db.String(64), nullable=True
    )  # PersonalMinimumsTag constant
    numeric_value = db.Column(db.Numeric(8, 2), nullable=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)

    section = db.relationship("PersonalMinimumsSection", back_populates="items")


# ── Phase 28: Pilot Logbook Import ───────────────────────────────────────────


class LogbookImportMapping(db.Model):
    __tablename__ = "logbook_import_mappings"

    id = db.Column(db.Integer, primary_key=True)
    pilot_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    source_fingerprint = db.Column(db.String(64), nullable=False, index=True)
    # JSON: {norm_col_key: target_field_or_"ignore"}
    column_mapping = db.Column(db.Text, nullable=False)
    # JSON list of norm_col_keys — stored for fuzzy matching future uploads
    source_columns = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)

    pilot = db.relationship("User")


class LogbookImportBatch(db.Model):
    __tablename__ = "logbook_import_batches"

    id = db.Column(db.Integer, primary_key=True)
    pilot_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    mapping_id = db.Column(
        db.Integer,
        db.ForeignKey("logbook_import_mappings.id", ondelete="SET NULL"),
        nullable=True,
    )
    source_filename = db.Column(db.String(256), nullable=False)
    imported_at = db.Column(db.DateTime(timezone=True), nullable=False)
    row_count = db.Column(db.Integer, nullable=False, default=0)
    subtotal_count = db.Column(db.Integer, nullable=False, default=0)
    skipped_count = db.Column(db.Integer, nullable=False, default=0)
    has_opening_balance = db.Column(db.Boolean, nullable=False, default=False)

    pilot = db.relationship("User")
    mapping = db.relationship("LogbookImportMapping")
    entries = db.relationship(
        "Flight",
        foreign_keys="Flight.import_batch_id",
        lazy="dynamic",
        overlaps="import_batch",
    )


class AirframeImportMapping(db.Model):
    """Fingerprint-keyed column mapping memory for airframe logbook imports
    (the aircraft-record twin of LogbookImportMapping)."""

    __tablename__ = "airframe_import_mappings"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    source_fingerprint = db.Column(db.String(64), nullable=False, index=True)
    # JSON: {norm_col_key: target_field_or_"ignore"}
    column_mapping = db.Column(db.Text, nullable=False)
    # JSON list of norm_col_keys
    source_columns = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)


class AirframeImportBatch(db.Model):
    """One executed airframe logbook import for one aircraft, undoable as a unit."""

    __tablename__ = "airframe_import_batches"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    mapping_id = db.Column(
        db.Integer,
        db.ForeignKey("airframe_import_mappings.id", ondelete="SET NULL"),
        nullable=True,
    )
    source_filename = db.Column(db.String(256), nullable=False)
    imported_at = db.Column(db.DateTime(timezone=True), nullable=False)
    row_count = db.Column(db.Integer, nullable=False, default=0)
    subtotal_count = db.Column(db.Integer, nullable=False, default=0)
    skipped_count = db.Column(db.Integer, nullable=False, default=0)
    warning_count = db.Column(db.Integer, nullable=False, default=0)
    has_opening_counters = db.Column(db.Boolean, nullable=False, default=False)
    # One-time digitization of pre-existing paper records: rows may contain
    # imprecision (OCR misreads, decimal/hours.minutes ambiguity) that must
    # still be imported as-is, and must not later block edits to that
    # imported flight. Regular/incremental catch-up imports leave this False
    # so they stay subject to the normal strict validation on edit.
    is_historical = db.Column(db.Boolean, nullable=False, default=False)

    aircraft = db.relationship("Aircraft")


# ── Phase 30: Aircraft GPS Log Import ────────────────────────────────────────


class AircraftGpsImportBatch(db.Model):
    """Metadata for one GPS-import session (1+ files → 1+ Flight records)."""

    __tablename__ = "aircraft_gps_import_batches"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    pilot_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # JSON list of original filenames, e.g. ["log_260518_EBNM.csv", "track.gpx"]
    source_filenames = db.Column(db.JSON, nullable=False, default=list)
    imported_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    format_detected = db.Column(
        db.String(16), nullable=False
    )  # "gpx"|"kml"|"garmin_csv"|"mixed"
    segments_found = db.Column(db.Integer, nullable=False, default=0)
    segments_imported = db.Column(db.Integer, nullable=False, default=0)
    # IDs of pre-existing Flight rows that received a GPS track (not created).
    linked_flight_entry_ids = db.Column(db.JSON, nullable=False, default=list)
    # Pilot role selected during import: 'pic' | 'dual' | 'none'
    pilot_role = db.Column(db.String(8), nullable=True)
    # Set when the import is for an aircraft not in this instance (Phase 31).
    other_aircraft_make_model = db.Column(db.String(128), nullable=True)
    other_aircraft_registration = db.Column(db.String(16), nullable=True)

    aircraft = db.relationship(
        "Aircraft",
        backref=db.backref("gps_import_batches", cascade="all, delete-orphan"),
    )
    pilot = db.relationship("User", foreign_keys=[pilot_user_id])
    # Merges the old FlightEntry.gps_import_batch_id and
    # PilotLogbookEntry.gps_batch_id (two separate FKs to this same table)
    # into one — a unified Flight row only ever needs one link back here.
    flight_entries = db.relationship(
        "Flight",
        foreign_keys="Flight.gps_import_batch_id",
        lazy="dynamic",
        overlaps="gps_import_batch",
    )


# ── Phase 4: Maintenance Tracking ────────────────────────────────────────────


class TriggerType:
    CALENDAR = "calendar"  # due on a specific date
    HOURS = "hours"  # due at a specific hobbs reading
    LANDINGS = "landings"  # due at a specific cumulative landing count
    ALL: ClassVar[set[str]] = {CALENDAR, HOURS, LANDINGS}


class HoursBasis:
    """Which running total an HOURS-type MaintenanceTrigger's
    due_engine_hours/interval_hours are measured against — engine/propeller
    TBO-style items are naturally engine-hours based, while airframe life
    limits and other flight-hours-quoted items need the aircraft's flight
    (airborne) hours instead."""

    ENGINE = "engine"
    FLIGHT = "flight"
    ALL: ClassVar[set[str]] = {ENGINE, FLIGHT}
    LABELS: ClassVar[dict[str, str]] = {ENGINE: "Engine hours", FLIGHT: "Flight hours"}


class AmpCategory:
    """The 9 additional-maintenance-requirement categories from EASA Form
    AMP block 4 / Appendix B (AMC2 ML.A.302), used verbatim as
    ``MaintenanceTrigger.category`` values so that block 4's Yes/No table
    and Appendix B can be computed from the trigger set at export time
    rather than stored separately (Phase 40). ``ALL`` preserves the
    official form's own row order for rendering."""

    EQUIPMENT_AND_MODIFICATIONS = (
        "Maintenance due to specific equipment and modifications"
    )
    REPAIRS = "Maintenance due to repairs"
    LIFE_LIMITED_COMPONENTS = "Maintenance due to life-limited components"
    MANDATORY_CONTINUING_AIRWORTHINESS = (
        "Maintenance due to mandatory continuing airworthiness information "
        "(ALIs, CMRs, TCDS)"
    )
    TBO_RECOMMENDATIONS = "Maintenance recommendations (TBO via SB/SL, non-mandatory)"
    REPETITIVE_ADS = "Maintenance due to repetitive ADs"
    OPERATIONAL_AIRSPACE_DIRECTIVES = (
        "Maintenance due to specific operational/airspace directives/requirements"
    )
    TYPE_OF_OPERATION = "Maintenance due to type of operation or operational approvals"
    OTHER = "Other"

    ALL: ClassVar[list[str]] = [
        EQUIPMENT_AND_MODIFICATIONS,
        REPAIRS,
        LIFE_LIMITED_COMPONENTS,
        MANDATORY_CONTINUING_AIRWORTHINESS,
        TBO_RECOMMENDATIONS,
        REPETITIVE_ADS,
        OPERATIONAL_AIRSPACE_DIRECTIVES,
        TYPE_OF_OPERATION,
        OTHER,
    ]


class MaintenanceTrigger(db.Model):
    __tablename__ = "maintenance_triggers"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    # Phase 40: optional component scoping (engine, propeller, …). NULL means
    # airframe-general. SET NULL on component deletion — removing a component
    # shouldn't delete its maintenance history, just unscope the trigger.
    component_id = db.Column(
        db.Integer, db.ForeignKey("components.id", ondelete="SET NULL"), nullable=True
    )
    name = db.Column(db.String(128), nullable=False)
    trigger_type = db.Column(db.String(16), nullable=False)  # TriggerType constant

    # Calendar trigger fields
    due_date = db.Column(db.Date, nullable=True)
    interval_days = db.Column(db.Integer, nullable=True)  # advance due_date on service
    # Days before due_date to flag 'due_soon'. NULL falls back to a flat
    # 30-day default (status()) — lets an admin override per trigger without
    # requiring every existing row to be re-saved.
    warn_days = db.Column(db.Integer, nullable=True)

    # Hours trigger fields — despite the column name, due_engine_hours is
    # measured against engine or flight hours depending on hours_basis.
    due_engine_hours = db.Column(db.Numeric(8, 1), nullable=True)
    interval_hours = db.Column(
        db.Numeric(8, 1), nullable=True
    )  # advance due_engine_hours on service
    hours_basis = db.Column(
        db.String(16),
        nullable=False,
        default=HoursBasis.ENGINE,
        server_default=HoursBasis.ENGINE,
    )
    # Hours before due_engine_hours to flag 'due_soon'. NULL falls back to
    # max(interval_hours * 10%, 5.0), or a flat 10.0 with no interval set.
    warn_hours = db.Column(db.Numeric(6, 1), nullable=True)

    # Landings trigger fields
    due_landings = db.Column(db.Integer, nullable=True)
    interval_landings = db.Column(
        db.Integer, nullable=True
    )  # advance due_landings on service
    # Landings before due_landings to flag 'due_soon'. NULL falls back to
    # max(interval_landings * 10%, 5), or a flat 10 with no interval set.
    warn_landings = db.Column(db.Integer, nullable=True)

    notes = db.Column(db.Text, nullable=True)

    # Phase 40: AMP import/export provenance and classification fields — all
    # nullable free text/flags, orthogonal to the calendar/hours/landings due
    # fields above. See docs/maintenance_import.md once written.
    category = db.Column(db.String(128), nullable=True)  # AmpCategory value, or NULL
    is_alternative_to_ica = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    alternative_task_notes = db.Column(db.Text, nullable=True)
    reference = db.Column(db.String(255), nullable=True)  # AD/SB/manual doc reference
    action = db.Column(db.String(32), nullable=True)  # e.g. INSPECTION/REPLACE/TBO/SLL
    part_number = db.Column(db.String(64), nullable=True)
    serial_number = db.Column(db.String(64), nullable=True)
    # Set on import for rows with an unresolved/unparseable interval, so they
    # read as "not yet scheduled" rather than silently evaluating as 'ok'.
    needs_review = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    import_batch_id = db.Column(
        db.Integer,
        db.ForeignKey("maintenance_import_batches.id", ondelete="SET NULL"),
        nullable=True,
    )

    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    aircraft = db.relationship("Aircraft", back_populates="maintenance_triggers")
    component = db.relationship("Component", back_populates="maintenance_triggers")
    import_batch = db.relationship("MaintenanceImportBatch", back_populates="triggers")
    records = db.relationship(
        "MaintenanceRecord",
        back_populates="trigger",
        cascade="all, delete-orphan",
        order_by="MaintenanceRecord.performed_at.desc()",
    )

    __table_args__ = (
        db.Index("ix_maintenance_triggers_aircraft_id", aircraft_id),
        db.Index("ix_maintenance_triggers_component_id", component_id),
        db.Index("ix_maintenance_triggers_import_batch_id", import_batch_id),
    )

    def status(
        self,
        current_engine_hours: "float | None" = None,
        current_landings: "int | None" = None,
        current_flight_hours: "float | None" = None,
    ) -> str:
        """Return 'overdue', 'due_soon', or 'ok'.

        Evaluates every populated field group (calendar ``due_date``, hours
        ``due_engine_hours``, landings ``due_landings``) independently and
        returns the worst result. This is what lets a trigger represent a
        "due at whichever comes first" combined interval (e.g. an AMP task
        quoted as "100FH / 12MO") simply by having more than one field group
        populated at once, with no separate ``trigger_type`` value or
        duplicate rows needed. A trigger with only one field group populated
        (the common case) behaves exactly as before this method started
        evaluating groups independently. For the hours group, ``hours_basis``
        picks which of ``current_engine_hours``/``current_flight_hours`` is
        compared against ``due_engine_hours``."""

        statuses: list[str] = []

        if self.due_date is not None:
            delta = (self.due_date - hangar_today()).days
            if delta < 0:
                statuses.append("overdue")
            else:
                warn_days = self.warn_days if self.warn_days is not None else 30
                if delta <= warn_days:
                    statuses.append("due_soon")

        if self.due_engine_hours is not None:
            current_hobbs = (
                current_flight_hours
                if self.hours_basis == HoursBasis.FLIGHT
                else current_engine_hours
            )
            if current_hobbs is None:
                # No reading on this basis (an aircraft without a flight
                # counter, say): use the other counter rather than never
                # evaluating the limit. Engine time runs at least as fast as
                # flight time, so a flight-hours item comes due early, never
                # late.
                current_hobbs = (
                    current_engine_hours
                    if self.hours_basis == HoursBasis.FLIGHT
                    else current_flight_hours
                )
            if current_hobbs is not None:
                remaining = float(self.due_engine_hours) - float(current_hobbs)
                if remaining <= 0:
                    statuses.append("overdue")
                else:
                    if self.warn_hours is not None:
                        warn_h = float(self.warn_hours)
                    else:
                        warn_h = (
                            max(float(self.interval_hours) * 0.1, 5.0)
                            if self.interval_hours
                            else 10.0
                        )
                    if remaining <= warn_h:
                        statuses.append("due_soon")

        if self.due_landings is not None and current_landings is not None:
            remaining_l = self.due_landings - current_landings
            if remaining_l <= 0:
                statuses.append("overdue")
            else:
                if self.warn_landings is not None:
                    warn_l = self.warn_landings
                else:
                    warn_l = (
                        max(int(self.interval_landings * 0.1), 5)
                        if self.interval_landings
                        else 10
                    )
                if remaining_l <= warn_l:
                    statuses.append("due_soon")

        if "overdue" in statuses:
            return "overdue"
        if "due_soon" in statuses:
            return "due_soon"
        return "ok"

    @property
    def last_record(self):
        return self.records[0] if self.records else None

    @property
    def service_basis(self) -> "dict[str, Any] | None":
        """Raw data behind "how was this due value computed": the last
        service's date (+ reading, if logged) and this trigger's configured
        interval(s) — so a template can show the basis for a due figure
        without drilling into service history. Returns plain values (not a
        pre-formatted string) so the template can apply unit words via
        gettext — this model layer has no i18n dependency by design.
        None when there's no service history yet (nothing to summarize: an
        initial/imported due value isn't derived from a last-done reading +
        interval)."""
        lr = self.last_record
        if lr is None:
            return None
        return {
            "date": lr.performed_at,
            "hobbs": float(lr.hobbs_at_service)
            if lr.hobbs_at_service is not None
            else None,
            "landings": lr.landings_at_service,
            "interval_days": self.interval_days,
            "interval_hours": float(self.interval_hours)
            if self.interval_hours
            else None,
            "interval_landings": self.interval_landings,
        }


# ── Phase 6: Demo Mode ────────────────────────────────────────────────────────


class DemoSlot(db.Model):
    """One isolated visitor slot in demo mode. Each slot is its own tenant+user pair."""

    __tablename__ = "demo_slots"

    id = db.Column(db.Integer, primary_key=True)  # slot number 1..N
    display_id = db.Column(db.Integer, nullable=True)  # random 1000-9999, shown in UI
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    renter_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    maintenance_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    viewer_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    sole_pilot_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    sole_operator_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    # Phase 39h: shared-ownership sub-tenant (3 co-owner users on one shared
    # aircraft) — tracked by tenant id rather than a single user id, since
    # this sub-tenant has 3 users, not 1. SET NULL (not CASCADE): the demo
    # wipe cycle deletes this tenant explicitly (cascading its co-owners'
    # AircraftOwner/BillingAccount/etc. rows), it doesn't rely on the FK to
    # do it.
    shared_ownership_tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="SET NULL"), nullable=True
    )
    # One representative co-owner (of the 3 seeded on shared_ownership_tenant_id)
    # for the "Shared ownership" demo-role login button — mirrors the direct
    # *_user_id columns above rather than looking one up via the tenant at
    # login time.
    shared_ownership_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    last_activity_at = db.Column(db.DateTime(timezone=True), nullable=True)


class MaintenanceRecord(db.Model):
    __tablename__ = "maintenance_records"

    id = db.Column(db.Integer, primary_key=True)
    trigger_id = db.Column(
        db.Integer,
        db.ForeignKey("maintenance_triggers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    performed_at = db.Column(db.Date, nullable=False)
    hobbs_at_service = db.Column(db.Numeric(8, 1), nullable=True)
    landings_at_service = db.Column(db.Integer, nullable=True)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    trigger = db.relationship("MaintenanceTrigger", back_populates="records")


# ── Phase 40: AMP Declaration Profile ────────────────────────────────────────


class AmpBasis:
    """EASA Form AMP block 2 — what the programme is based on."""

    DAH_ICA = "dah_ica"
    MIP = "mip"
    ALL: ClassVar[set[str]] = {DAH_ICA, MIP}


class AmpDeclarationType:
    """EASA Form AMP block 7 — declaration by the owner, or approval by a
    contracted CAMO/CAO."""

    OWNER = "owner"
    CAMO_CAO = "camo_cao"
    ALL: ClassVar[set[str]] = {OWNER, CAMO_CAO}


class AmpCertifyingPartyKind:
    """EASA Form AMP block 8 — who signs the certification statement."""

    OWNER_LESSEE_OPERATOR = "owner_lessee_operator"
    CAMO_CAO = "camo_cao"
    ALL: ClassVar[set[str]] = {OWNER_LESSEE_OPERATOR, CAMO_CAO}


class AmpDeclaration(db.Model):
    """One-to-one with Aircraft: the EASA Form AMP (AMC2 ML.A.302) fields
    that aren't derivable from Aircraft/Component/MaintenanceTrigger. Block
    4/5's Yes/No tables and Appendix B/C are computed from MaintenanceTrigger
    at export time, not stored here — see docs/maintenance_import.md."""

    __tablename__ = "amp_declarations"

    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), primary_key=True
    )

    # Block 1 — aircraft owner. Distinct from block 8's certifying party
    # below: real AMPs can have a contracted CAMO/CAO (block 8) acting on
    # behalf of a different aircraft owner (block 1) — e.g. a declaration
    # by the owner themselves has these match, but a CAMO/CAO approval
    # doesn't. Optional: when unset, export falls back to the certifying
    # party (the common case where they're the same person/entity).
    owner_name = db.Column(db.String(128), nullable=True)
    owner_address = db.Column(db.Text, nullable=True)

    # Block 2 — basis for the maintenance programme
    basis = db.Column(
        db.String(16),
        nullable=False,
        default=AmpBasis.DAH_ICA,
        server_default=AmpBasis.DAH_ICA,
    )
    mip_details = db.Column(db.Text, nullable=True)  # Appendix A content, if basis=MIP

    # Block 3a-3c — DAH ICA reference per equipment (manufacturer/type/model
    # is already on Aircraft/Component; only the reference is stored here).
    # Balloon fields 3d-3g are out of scope — no balloon support elsewhere.
    dah_ica_airframe_ref = db.Column(db.String(255), nullable=True)
    dah_ica_engine_ref = db.Column(db.String(255), nullable=True)
    dah_ica_propeller_ref = db.Column(db.String(255), nullable=True)

    # Block 6 — pilot-owner maintenance (ML.A.803)
    pilot_owner_maintenance = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    pilot_owner_name = db.Column(db.String(128), nullable=True)
    pilot_owner_licence_number = db.Column(db.String(64), nullable=True)

    # Block 7 — declaration/approval of the maintenance programme
    declaration_type = db.Column(
        db.String(16),
        nullable=False,
        default=AmpDeclarationType.OWNER,
        server_default=AmpDeclarationType.OWNER,
    )
    camo_cao_approval_reference = db.Column(db.String(128), nullable=True)

    # Block 8 — certification statement
    certifying_party_kind = db.Column(
        db.String(24),
        nullable=False,
        default=AmpCertifyingPartyKind.OWNER_LESSEE_OPERATOR,
        server_default=AmpCertifyingPartyKind.OWNER_LESSEE_OPERATOR,
    )
    certifying_party_name = db.Column(db.String(128), nullable=True)
    certifying_party_address = db.Column(db.Text, nullable=True)
    certifying_party_phone = db.Column(db.String(32), nullable=True)
    certifying_party_email = db.Column(db.String(128), nullable=True)

    # Appendix D — optional free text. Block 10 (revision history) is a
    # separate one-to-many AmpRevision table, not stored here — see below.
    appendix_d_notes = db.Column(db.Text, nullable=True)

    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    aircraft = db.relationship("Aircraft", back_populates="amp_declaration")


class AmpRevision(db.Model):
    """Block 10 — Revision control & periodic reviews of the Aircraft
    Maintenance Programme. One-to-many with Aircraft (not AmpDeclaration)
    so revision history survives even if the declaration profile is ever
    deleted and recreated. Real shop-produced AMPs consistently carry
    multiple rows here (e.g. "R00 initial release", "R01 <what changed>",
    ...) — mirrors MaintenanceRecord's shape/relationship style."""

    __tablename__ = "amp_revisions"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    revision_number = db.Column(db.String(16), nullable=False)
    revision_content = db.Column(db.Text, nullable=True)
    revision_date = db.Column(db.Date, nullable=True)
    # SHA-256 of the export HTML rendered at the moment this revision was
    # added — the "what did the AMP look like when this revision was
    # declared" snapshot. A later export whose freshly-rendered HTML hashes
    # to something else means the AMP's data has drifted since this
    # revision, so a download at that point is a draft, not this revision.
    content_hash = db.Column(db.String(64), nullable=True)
    # Path (relative to UPLOAD_FOLDER, mirrors Document.filename) of the
    # canonical PDF for this revision — set the first time a download
    # happens while content_hash still matches the live data, so this
    # revision's exact bytes stay re-downloadable even after later edits.
    # Never set at all if this revision was superseded before anyone ever
    # downloaded it while current — there is no way to reconstruct that.
    pdf_path = db.Column(db.String(512), nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    aircraft = db.relationship("Aircraft", back_populates="amp_revisions")

    __table_args__ = (db.Index("ix_amp_revisions_aircraft_id", "aircraft_id"),)


class MaintenanceImportBatch(db.Model):
    """One AMP task-list spreadsheet import — mirrors LogbookImportBatch
    (Phase 28): links every MaintenanceTrigger it created so the whole
    import can be reviewed or rolled back as a unit."""

    __tablename__ = "maintenance_import_batches"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    source_filename = db.Column(db.String(256), nullable=False)
    imported_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    row_count = db.Column(db.Integer, nullable=False, default=0)
    needs_review_count = db.Column(db.Integer, nullable=False, default=0)

    aircraft = db.relationship("Aircraft")
    triggers = db.relationship(
        "MaintenanceTrigger",
        back_populates="import_batch",
        foreign_keys="MaintenanceTrigger.import_batch_id",
        lazy="dynamic",
    )

    __table_args__ = (
        db.Index("ix_maintenance_import_batches_aircraft_id", aircraft_id),
    )


# ── Phase 8: Cost Tracking ────────────────────────────────────────────────────


class ExpenseType:
    FUEL = "fuel"
    PARTS = "parts"
    INSURANCE = "insurance"
    OTHER = "other"
    LANDING_FEE = "landing_fee"
    TAKEOFF_FEE = "takeoff_fee"
    AIRFIELD_FEES = "airfield_fees"

    ALL: ClassVar[set[str]] = {
        FUEL,
        PARTS,
        INSURANCE,
        OTHER,
        LANDING_FEE,
        TAKEOFF_FEE,
        AIRFIELD_FEES,
    }
    # N_()-marked: rendered through gettext() at the template/route layer, not here.
    LABELS: ClassVar[dict[str, str]] = {
        FUEL: N_("Fuel"),
        PARTS: N_("Parts & Maintenance"),
        INSURANCE: N_("Insurance"),
        OTHER: N_("Other"),
        LANDING_FEE: N_("Landing fee"),
        TAKEOFF_FEE: N_("Takeoff fee"),
        AIRFIELD_FEES: N_("Landing and takeoff fees"),
    }


class ExpenseCategory:
    """Phase 36: fixed costs (pro-rated by time) vs. operating costs (usage-based)."""

    FIXED = "fixed"
    OPERATING = "operating"

    ALL: ClassVar[set[str]] = {FIXED, OPERATING}
    LABELS: ClassVar[dict[str, str]] = {
        FIXED: "Fixed",
        OPERATING: "Operating",
    }
    # Default category per expense type; user may override on a per-entry basis.
    DEFAULTS: ClassVar[dict[str, str]] = {
        ExpenseType.FUEL: OPERATING,
        ExpenseType.PARTS: OPERATING,
        ExpenseType.INSURANCE: FIXED,
        ExpenseType.OTHER: OPERATING,
        ExpenseType.LANDING_FEE: OPERATING,
        ExpenseType.TAKEOFF_FEE: OPERATING,
        ExpenseType.AIRFIELD_FEES: OPERATING,
    }


class ExpenseRecurrence:
    """Recurring fixed costs: how often a template expense repeats."""

    MONTHLY = "monthly"
    QUARTERLY = "quarterly"
    YEARLY = "yearly"

    MONTHS: ClassVar[dict[str, int]] = {MONTHLY: 1, QUARTERLY: 3, YEARLY: 12}
    ALL: ClassVar[set[str]] = set(MONTHS)


class Expense(db.Model):
    __tablename__ = "expenses"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    flight_entry_id = db.Column(
        db.Integer,
        db.ForeignKey("flights.id", ondelete="SET NULL"),
        nullable=True,
    )
    is_flight_expense = db.Column(
        db.Boolean, nullable=False, default=False, server_default=sa_false()
    )
    date = db.Column(db.Date, nullable=False)
    expense_type = db.Column(db.String(32), nullable=False, default=ExpenseType.OTHER)
    expense_category = db.Column(
        db.String(16), nullable=False, default=ExpenseCategory.OPERATING
    )
    description = db.Column(db.String(255), nullable=True)
    amount = db.Column(db.Numeric(10, 2), nullable=False)
    currency = db.Column(db.String(4), nullable=False, default="EUR")
    # What was actually paid when that was in another currency (e.g. fuel
    # bought abroad in GBP, settled in EUR on the bank statement — `amount`
    # / `currency` above). Informative only: every cost figure uses
    # `amount`; this is never converted or summed.
    paid_amount = db.Column(db.Numeric(10, 2), nullable=True)
    paid_currency = db.Column(db.String(4), nullable=True)
    quantity = db.Column(db.Numeric(8, 2), nullable=True)  # litres or gallons of fuel
    unit = db.Column(db.String(8), nullable=True)  # L, gal
    # Phase 36: optional coverage span for fixed costs (e.g. an annual insurance
    # premium), used to pro-rate the amount across a report period shorter than
    # the coverage span. Left null, the expense counts in full on its `date`.
    coverage_start = db.Column(db.Date, nullable=True)
    coverage_end = db.Column(db.Date, nullable=True)
    # Recurring fixed costs: a template expense carries `recurrence`
    # (ExpenseRecurrence value, optionally bounded by recurrence_end); the
    # daily pass materialises ordinary Expense rows linked back through
    # recurring_template_id.  recurrence_last_date is the materialiser's
    # cursor — deleting a generated row must not resurrect it next run.
    recurrence = db.Column(db.String(16), nullable=True)
    recurrence_end = db.Column(db.Date, nullable=True)
    recurrence_last_date = db.Column(db.Date, nullable=True)
    recurring_template_id = db.Column(
        db.Integer, db.ForeignKey("expenses.id", ondelete="SET NULL"), nullable=True
    )
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    # Phase 37e: who recorded this expense — used to attribute a renter's own
    # fuel-purchase expenses on a rental's linked flights for the fuel credit.
    created_by_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    aircraft = db.relationship("Aircraft", back_populates="expenses")
    flight_entry = db.relationship("Flight", back_populates="expenses")
    created_by = db.relationship("User", foreign_keys=[created_by_id])
    receipts = db.relationship(
        "Document",
        back_populates="expense",
        cascade="all, delete-orphan",
    )
    recurring_template = db.relationship(
        "Expense",
        foreign_keys=[recurring_template_id],
        remote_side="Expense.id",
        uselist=False,
    )

    @validates("flight_entry_id", "flight_entry")
    def _remember_flight_expense(self, _key: str, value: Any) -> Any:
        if value is not None:
            self.is_flight_expense = True
        return value

    __table_args__ = (db.Index("ix_expenses_aircraft_id", aircraft_id),)


# ── Fuel: standalone refuel record (backlog) ─────────────────────────────────


class Refuel(db.Model):
    """A refuel not bracketed by a flight (e.g. topping off while at the
    airfield for maintenance). Mirrors Flight.fuel_added_*_qty/_unit but
    carries no flight linkage — findable from the aircraft page. Can be
    turned into a costed Expense the same way a flight's fuel-added figure
    can (see expenses._fuel_expense_prefill): only the date and aircraft
    matter for cost tracking, not whether the volume was logged here or
    on a Flight row."""

    __tablename__ = "refuels"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    date = db.Column(db.Date, nullable=False)
    quantity = db.Column(db.Numeric(8, 2), nullable=False)
    unit = db.Column(db.String(8), nullable=False, default="L")  # L, gal
    note = db.Column(db.String(255), nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    created_by_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    aircraft = db.relationship("Aircraft", back_populates="refuels")
    created_by = db.relationship("User", foreign_keys=[created_by_id])

    __table_args__ = (db.Index("ix_refuels_aircraft_id", aircraft_id),)


# ── Fuel: per-tank capacity tracking (backlog) ───────────────────────────────


class AircraftFuelTank(db.Model):
    """One independently-tracked fuel tank on an aircraft (e.g. left/right
    wing, or a main + aux tank). An aircraft with a single combined tank
    still needs exactly one row here (name it e.g. "Main") — there is no
    separate scalar-capacity fallback."""

    __tablename__ = "aircraft_fuel_tanks"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    name = db.Column(db.String(64), nullable=False)
    capacity_liters = db.Column(db.Numeric(6, 1), nullable=False)
    sort_order = db.Column(db.Integer, nullable=False, default=0)

    aircraft = db.relationship("Aircraft", back_populates="fuel_tanks")

    __table_args__ = (db.Index("ix_aircraft_fuel_tanks_aircraft_id", aircraft_id),)


# ── Phase 9 / 27: Document & Photo Uploads ───────────────────────────────────


class DocType:
    LICENSE = "license"
    MEDICAL = "medical"
    INSURANCE_CERT = "insurance_certificate"
    ARC = "arc_certificate"


class DocCategory:
    """Broad document categories that map 1-to-1 to on-disk folder names.

    Used by the Syncthing-compatible canonical path layout:
      {tenant_slug}/{aircraft_reg}/{category}/{YYYY-MM-DD} - {title}.{ext}
    """

    MAINTENANCE = "maintenance"
    INSURANCE = "insurance"
    POH = "poh"
    AIRWORTHINESS = "airworthiness"
    LOGBOOK = "logbook"
    INVOICE = "invoice"
    OTHER = "other"
    UNCATEGORISED = "uncategorised"

    ALL: ClassVar[list[str]] = [
        MAINTENANCE,
        INSURANCE,
        POH,
        AIRWORTHINESS,
        LOGBOOK,
        INVOICE,
        OTHER,
        UNCATEGORISED,
    ]


class Document(db.Model):
    """
    A document or photo attached to an aircraft, component, flight entry, or
    pilot profile.  aircraft_id or pilot_user_id must be set (not both).
    """

    __tablename__ = "documents"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=True
    )
    pilot_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    component_id = db.Column(
        db.Integer, db.ForeignKey("components.id", ondelete="CASCADE"), nullable=True
    )
    flight_entry_id = db.Column(
        db.Integer,
        db.ForeignKey("flights.id", ondelete="CASCADE"),
        nullable=True,
    )
    # Receipt/invoice attached to an expense; such documents also carry
    # aircraft_id so access control and the aircraft document list apply.
    expense_id = db.Column(
        db.Integer, db.ForeignKey("expenses.id", ondelete="CASCADE"), nullable=True
    )
    # Signed rental agreement attached to a RenterAuthorization (Phase 37c).
    # Carries no aircraft_id — visible to the renter concerned and is_owner
    # users, not to the aircraft document list.
    renter_authorization_id = db.Column(
        db.Integer,
        db.ForeignKey("renter_authorizations.id", ondelete="CASCADE"),
        nullable=True,
    )
    filename = db.Column(
        db.String(512), nullable=False
    )  # stored path on disk (may include subdirectories)
    original_filename = db.Column(db.String(255), nullable=False)  # as uploaded
    mime_type = db.Column(db.String(128), nullable=True)
    size_bytes = db.Column(db.Integer, nullable=True)
    title = db.Column(db.String(128), nullable=True)  # optional display name
    doc_type = db.Column(db.String(32), nullable=True)  # DocType constant
    category = db.Column(
        db.String(32), nullable=True
    )  # DocCategory value; drives on-disk folder
    # NULL means "in force as soon as uploaded" (the original behaviour,
    # before valid_from existed) -- only set it to model a document that
    # shouldn't become the active one until a future date, e.g. next
    # quarter's insurance cert uploaded ahead of time. See
    # documents/routes.py active_document_for().
    valid_from = db.Column(db.Date, nullable=True)
    valid_until = db.Column(db.Date, nullable=True)
    superseded_by_id = db.Column(
        db.Integer, db.ForeignKey("documents.id", ondelete="SET NULL"), nullable=True
    )
    is_sensitive = db.Column(db.Boolean, nullable=False, default=False)
    uploaded_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    aircraft = db.relationship(
        "Aircraft",
        back_populates="documents",
        foreign_keys=[aircraft_id],
    )
    pilot_user = db.relationship("User", foreign_keys=[pilot_user_id])
    component = db.relationship("Component", back_populates="documents")
    flight_entry = db.relationship("Flight", back_populates="documents")
    expense = db.relationship("Expense", back_populates="receipts")
    renter_authorization = db.relationship(
        "RenterAuthorization", back_populates="agreement_documents"
    )
    superseded_by = db.relationship(
        "Document",
        foreign_keys=[superseded_by_id],
        remote_side="Document.id",
        uselist=False,
    )

    __table_args__ = (
        db.Index("ix_documents_aircraft_id", aircraft_id),
        db.Index("ix_documents_pilot_user_id", pilot_user_id),
        db.Index("ix_documents_component_id", component_id),
        db.Index("ix_documents_flight_entry_id", flight_entry_id),
        db.Index("ix_documents_expense_id", expense_id),
    )

    @property
    def owner_type(self) -> str:
        if self.pilot_user_id:
            return "pilot"
        if self.component_id:
            return "component"
        if self.flight_entry_id:
            return "entry"
        if self.expense_id:
            return "expense"
        return "aircraft"

    @property
    def is_image(self) -> bool:
        return bool(self.mime_type and self.mime_type.startswith("image/"))

    @property
    def is_pdf(self) -> bool:
        return self.mime_type == "application/pdf"

    @property
    def is_expiring_soon(self) -> bool:
        """True when valid_until is set and within 90 days from today."""

        if self.valid_until is None:
            return False
        return (self.valid_until - hangar_today()).days <= 90

    @property
    def is_upcoming(self) -> bool:
        """True when valid_from is set and still in the future -- this
        document is on file but not yet in force."""

        if self.valid_from is None:
            return False
        return self.valid_from > hangar_today()


# ── Syncthing reconcile queue ─────────────────────────────────────────────────


class PendingReconcile(db.Model):
    """Files found on disk (via Syncthing or manual copy) that are not yet
    tracked in the documents table.  The reconcile screen lets owners review
    these files and import them as Document rows with a single click.

    filepath is relative to UPLOAD_FOLDER (e.g. 'my-hangar/OO-PNH/maintenance/
    2024-03-15 - Annual inspection.pdf').  The unique constraint prevents the
    same file from appearing twice in the queue.
    """

    __tablename__ = "pending_reconcile"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="SET NULL"), nullable=True
    )
    filepath = db.Column(db.String(512), nullable=False, unique=True)
    category = db.Column(db.String(32), nullable=True)
    title_hint = db.Column(db.String(255), nullable=True)
    date_hint = db.Column(db.Date, nullable=True)
    detected_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    reconciled_at = db.Column(db.DateTime(timezone=True), nullable=True)
    ignored = db.Column(db.Boolean, nullable=False, default=False)

    tenant = db.relationship("Tenant")
    aircraft = db.relationship("Aircraft")


# ── Phase 10: Backup & Restore ────────────────────────────────────────────────


class BackupRecord(db.Model):
    __tablename__ = "backup_records"

    id = db.Column(db.Integer, primary_key=True)
    filename = db.Column(db.String(255), nullable=False)
    path = db.Column(db.String(512), nullable=False)
    size_bytes = db.Column(db.Integer, nullable=True)
    sha256 = db.Column(db.String(64), nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    status = db.Column(db.String(32), nullable=False, default="ok")  # ok / failed
    app_version = db.Column(db.String(64), nullable=True)
    alembic_head = db.Column(db.String(64), nullable=True)


# ── Phase 11: Read-only Share Links ──────────────────────────────────────────


class ShareToken(db.Model):
    __tablename__ = "share_tokens"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    token_digest = db.Column(
        "token", db.String(64), unique=True, nullable=False, index=True
    )
    expires_at = db.Column(db.DateTime(timezone=True), nullable=True)
    access_level = db.Column(
        db.String(16), nullable=False, default="summary"
    )  # summary / full
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    revoked_at = db.Column(db.DateTime(timezone=True), nullable=True, default=None)

    aircraft = db.relationship("Aircraft", back_populates="share_tokens")

    def __init__(self, *, token: str, **kwargs: Any) -> None:
        super().__init__(token_digest=self.digest(token), **kwargs)

    @staticmethod
    def digest(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    @property
    def is_active(self) -> bool:
        expires_at = self.expires_at
        if expires_at is not None and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        return self.revoked_at is None and (
            expires_at is None or expires_at > datetime.now(UTC)
        )

    @property
    def inactive_at(self) -> datetime | None:
        return self.revoked_at or self.expires_at

    @property
    def opens_publicly(self) -> bool:
        """Whether the link still shows its aircraft: not revoked, aircraft
        not archived, hangar not deactivated (an archived aircraft or a
        closed hangar used to stay public through its old links)."""
        ac = self.aircraft
        return self.is_active and ac.archived_at is None and ac.tenant.is_active


class PublicShare(db.Model):
    """A revocable capability; resource adapters enforce ownership and projection.

    Binding the resource creation time prevents an old URL from becoming valid
    if a deleted resource's integer ID is reused.
    """

    __tablename__ = "public_shares"
    __table_args__ = (db.UniqueConstraint("tenant_id", "resource_type", "resource_id"),)

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    issuer_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    resource_type = db.Column(db.String(32), nullable=False)
    resource_id = db.Column(db.Integer, nullable=False)
    resource_created_at = db.Column(db.DateTime(timezone=True), nullable=False)
    token_digest = db.Column(db.String(64), nullable=False, unique=True)
    key_nonce = db.Column(db.String(43), nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    expires_at = db.Column(db.DateTime(timezone=True), nullable=True)
    revoked_at = db.Column(db.DateTime(timezone=True), nullable=True)


# ── Phase 12: Snag List ───────────────────────────────────────────────────────


class Snag(db.Model):
    __tablename__ = "snags"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    title = db.Column(db.String(128), nullable=False)
    description = db.Column(db.Text, nullable=True)
    reporter = db.Column(db.String(128), nullable=True)
    is_grounding = db.Column(db.Boolean, nullable=False, default=False)
    reported_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    resolved_at = db.Column(db.DateTime(timezone=True), nullable=True, default=None)
    resolution_note = db.Column(db.Text, nullable=True)

    aircraft = db.relationship("Aircraft", back_populates="snags")

    __table_args__ = (db.Index("ix_snags_aircraft_id", aircraft_id),)

    @property
    def is_open(self) -> bool:
        return self.resolved_at is None


# ── Phase 22: Reservations ───────────────────────────────────────────────────


class ReservationStatus(str, enum.Enum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"


class Reservation(db.Model):
    __tablename__ = "reservations"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    pilot_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    start_dt = db.Column(db.DateTime(timezone=True), nullable=False)
    end_dt = db.Column(db.DateTime(timezone=True), nullable=False)
    status = db.Column(
        db.Enum(ReservationStatus), nullable=False, default=ReservationStatus.PENDING
    )
    notes = db.Column(db.Text, nullable=True)
    hourly_rate = db.Column(db.Numeric(8, 2), nullable=True)  # EUR/h snapshot
    estimated_cost = db.Column(db.Numeric(10, 2), nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    aircraft = db.relationship("Aircraft", back_populates="reservations")
    pilot = db.relationship("User", foreign_keys=[pilot_user_id])
    flights = db.relationship("Flight", back_populates="reservation")
    dispatch = db.relationship(
        "DispatchRecord", back_populates="reservation", uselist=False
    )
    rental_charge = db.relationship(
        "RentalCharge", back_populates="reservation", uselist=False
    )

    __table_args__ = (db.Index("ix_reservations_aircraft_id", aircraft_id),)

    @property
    def duration_hours(self) -> float:
        delta = self.end_dt - self.start_dt
        return round(delta.total_seconds() / 3600, 2)


class DispatchRecord(db.Model):
    """Phase 37d: check-out / check-in record for a rental reservation. One
    row per reservation (unique constraint) — created at check-out, updated
    at check-in."""

    __tablename__ = "dispatch_records"

    id = db.Column(db.Integer, primary_key=True)
    reservation_id = db.Column(
        db.Integer,
        db.ForeignKey("reservations.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    # Check-out
    out_at = db.Column(db.DateTime(timezone=True), nullable=True)
    out_by_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    out_engine_counter = db.Column(db.Numeric(8, 1), nullable=True)
    out_flight_counter = db.Column(db.Numeric(8, 1), nullable=True)
    out_fuel_state = db.Column(db.String(64), nullable=True)
    out_walkaround_ok = db.Column(db.Boolean, nullable=False, default=False)
    out_snags_acknowledged = db.Column(db.Boolean, nullable=False, default=False)
    # is_owner explicitly dispatched despite a grounding snag — auditability.
    out_grounded_override = db.Column(db.Boolean, nullable=False, default=False)
    # Check-in
    in_at = db.Column(db.DateTime(timezone=True), nullable=True)
    in_by_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    in_engine_counter = db.Column(db.Numeric(8, 1), nullable=True)
    in_flight_counter = db.Column(db.Numeric(8, 1), nullable=True)
    in_fuel_state = db.Column(db.String(64), nullable=True)
    in_notes = db.Column(db.Text, nullable=True)

    reservation = db.relationship("Reservation", back_populates="dispatch")
    out_by = db.relationship("User", foreign_keys=[out_by_id])
    in_by = db.relationship("User", foreign_keys=[in_by_id])

    @property
    def is_checked_out(self) -> bool:
        return self.out_at is not None

    @property
    def is_checked_in(self) -> bool:
        return self.in_at is not None


class RentalChargeStatus:
    DRAFT = "draft"
    FINAL = "final"

    ALL: ClassVar[set[str]] = {DRAFT, FINAL}


class RentalCharge(db.Model):
    """Phase 37e: rental charge for one reservation. Drafted automatically at
    check-in (see reservations.routes.checkin); the owner reviews and
    finalizes it, which posts one CHARGE to the billing ledger (Phase 37a).
    A finalized charge is immutable — corrections go through
    BillingService.reverse plus a new adjustment, never an edit."""

    __tablename__ = "rental_charges"

    id = db.Column(db.Integer, primary_key=True)
    reservation_id = db.Column(
        db.Integer,
        db.ForeignKey("reservations.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    renter_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    status = db.Column(db.String(12), nullable=False, default=RentalChargeStatus.DRAFT)
    billable_hours = db.Column(db.Numeric(6, 1), nullable=False)
    hourly_rate = db.Column(db.Numeric(8, 2), nullable=False)  # snapshot
    rate_type = db.Column(db.String(8), nullable=False)  # snapshot
    fuel_credit = db.Column(
        db.Numeric(10, 2), nullable=False, default=0
    )  # positive, subtracted
    adjustment = db.Column(db.Numeric(10, 2), nullable=False, default=0)  # signed
    adjustment_note = db.Column(db.String(255), nullable=True)
    # True when the drafting logic fell back to the non-preferred counter
    # (the rate_basis one was left blank at dispatch) — shown as a note on
    # the draft review, not a data-quality error.
    fallback_counter_used = db.Column(db.Boolean, nullable=False, default=False)
    total = db.Column(
        db.Numeric(10, 2), nullable=False
    )  # hours*rate - credit + adjustment
    finalized_at = db.Column(db.DateTime(timezone=True), nullable=True)
    finalized_by_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    reservation = db.relationship("Reservation", back_populates="rental_charge")
    renter_user = db.relationship("User", foreign_keys=[renter_user_id])
    finalized_by = db.relationship("User", foreign_keys=[finalized_by_id])

    @property
    def is_final(self) -> bool:
        return self.status == RentalChargeStatus.FINAL


class MaintenanceDowntime(db.Model):
    """Phase 37f: owner-entered planned unavailability window (e.g. a shop
    appointment). Behaves like a confirmed reservation in conflict
    detection and is rendered on the booking calendar in a distinct style.
    Downtime is scheduling; a grounding snag is airworthiness — related but
    separate records."""

    __tablename__ = "maintenance_downtimes"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    start_dt = db.Column(db.DateTime(timezone=True), nullable=False)
    end_dt = db.Column(db.DateTime(timezone=True), nullable=False)
    reason = db.Column(db.String(255), nullable=True)
    created_by_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    aircraft = db.relationship("Aircraft", back_populates="maintenance_downtimes")
    created_by = db.relationship("User", foreign_keys=[created_by_id])


class RateBasis:
    """Phase 37b: which counter delta a rental charge is billed against."""

    ENGINE_TIME = "engine_time"
    FLIGHT_TIME = "flight_time"

    ALL: ClassVar[set[str]] = {ENGINE_TIME, FLIGHT_TIME}
    LABELS: ClassVar[dict[str, str]] = {
        ENGINE_TIME: "Engine time",
        FLIGHT_TIME: "Flight time",
    }


class RateType:
    """Phase 37b: wet (fuel included) vs. dry (fuel billed separately)."""

    WET = "wet"
    DRY = "dry"

    ALL: ClassVar[set[str]] = {WET, DRY}
    LABELS: ClassVar[dict[str, str]] = {
        WET: "Wet",
        DRY: "Dry",
    }


class AircraftBookingSettings(db.Model):
    """Per-aircraft booking rules and hourly rate for cost estimation."""

    __tablename__ = "aircraft_booking_settings"

    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), primary_key=True
    )
    min_booking_hours = db.Column(db.Numeric(4, 1), nullable=True)
    max_booking_hours = db.Column(db.Numeric(4, 1), nullable=True)
    hourly_rate = db.Column(db.Numeric(8, 2), nullable=True)  # EUR/h
    rate_basis = db.Column(db.String(16), nullable=False, default=RateBasis.ENGINE_TIME)
    rate_type = db.Column(db.String(8), nullable=False, default=RateType.WET)
    min_hours_per_day = db.Column(db.Numeric(4, 1), nullable=True)

    aircraft = db.relationship("Aircraft", back_populates="booking_settings")


class RenterAuthorization(db.Model):
    """Phase 37c: owner-verified rental qualification for one renter, scoped
    to one aircraft or the whole fleet (aircraft_id is NULL).

    These are owner-entered verification facts — deliberately NOT automatic
    reads of the renter's private PilotProfile.
    """

    __tablename__ = "renter_authorizations"
    __table_args__ = (
        db.Index("ix_renter_authorizations_tenant_id", "tenant_id"),
        db.Index("ix_renter_authorizations_renter_user_id", "renter_user_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    renter_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=True
    )  # NULL = whole fleet
    authorized_by_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    granted_on = db.Column(db.Date, nullable=False)
    expires_on = db.Column(db.Date, nullable=True)  # NULL = does not expire
    checkout_flight_on = db.Column(db.Date, nullable=True)
    licence_seen_on = db.Column(db.Date, nullable=True)
    medical_valid_until = db.Column(db.Date, nullable=True)  # owner-entered
    notes = db.Column(db.Text, nullable=True)
    revoked_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    tenant = db.relationship("Tenant")
    renter_user = db.relationship("User", foreign_keys=[renter_user_id])
    authorized_by = db.relationship("User", foreign_keys=[authorized_by_id])
    aircraft = db.relationship("Aircraft")
    agreement_documents = db.relationship(
        "Document", back_populates="renter_authorization"
    )

    @property
    def is_valid(self) -> bool:

        if self.revoked_at is not None:
            return False
        today = hangar_today()
        if self.expires_on is not None and self.expires_on < today:
            return False
        return not (
            self.medical_valid_until is not None and self.medical_valid_until < today
        )

    @staticmethod
    def valid_for(
        renter_user_id: int, aircraft_id: int
    ) -> "RenterAuthorization | None":
        """Return a valid authorization covering this renter+aircraft — a
        fleet-wide row (aircraft_id IS NULL) or a per-aircraft row — or None."""
        candidates = RenterAuthorization.query.filter(
            RenterAuthorization.renter_user_id == renter_user_id,
            RenterAuthorization.revoked_at.is_(None),
            db.or_(
                RenterAuthorization.aircraft_id.is_(None),
                RenterAuthorization.aircraft_id == aircraft_id,
            ),
        ).all()
        return next((c for c in candidates if c.is_valid), None)


# ── Phase 20: Mass & Balance ──────────────────────────────────────────────────

FUEL_DENSITY = {
    "avgas": 0.72,  # Avgas 100LL
    "ul91": 0.72,  # UL91 — unleaded avgas replacement
    "mogas": 0.74,  # Automotive gasoline (Mogas)
    "jet_a1": 0.81,  # Jet-A1 (kerosene)
}  # kg/L
GAL_TO_L = 3.78541  # US gallons to litres


class WeightBalanceConfig(db.Model):
    __tablename__ = "wb_configs"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer,
        db.ForeignKey("aircraft.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    empty_weight = db.Column(db.Numeric(7, 2), nullable=False)  # kg
    empty_cg_arm = db.Column(db.Numeric(7, 2), nullable=False)  # m from datum
    max_takeoff_weight = db.Column(db.Numeric(7, 2), nullable=False)  # kg
    forward_cg_limit = db.Column(db.Numeric(7, 2), nullable=False)  # m
    aft_cg_limit = db.Column(db.Numeric(7, 2), nullable=False)  # m
    fuel_unit = db.Column(db.String(3), nullable=False, default="L")  # "L" or "gal"
    # Optional non-rectangular envelope: list of [arm_m, weight_kg] pairs in polygon order.
    # When ≥ 3 points are present they override forward_cg_limit/aft_cg_limit/max_takeoff_weight
    # for the in-envelope check.
    envelope_points = db.Column(db.JSON, nullable=True)
    datum_note = db.Column(db.String(200), nullable=True)

    aircraft = db.relationship("Aircraft", back_populates="wb_config")
    stations = db.relationship(
        "WeightBalanceStation",
        back_populates="config",
        cascade="all, delete-orphan",
        order_by="WeightBalanceStation.position",
    )
    entries = db.relationship(
        "WeightBalanceEntry",
        back_populates="config",
        cascade="all, delete-orphan",
    )


class WeightBalanceStation(db.Model):
    __tablename__ = "wb_stations"

    id = db.Column(db.Integer, primary_key=True)
    config_id = db.Column(
        db.Integer, db.ForeignKey("wb_configs.id", ondelete="CASCADE"), nullable=False
    )
    label = db.Column(db.String(64), nullable=False)
    arm = db.Column(db.Numeric(7, 2), nullable=False)  # m from datum
    max_weight = db.Column(db.Numeric(6, 2), nullable=True)  # kg limit (non-fuel only)
    capacity = db.Column(db.Float, nullable=True)  # L or gal (fuel stations)
    is_fuel = db.Column(db.Boolean, nullable=False, default=False)
    position = db.Column(db.Integer, nullable=False, default=0)  # display order

    config = db.relationship("WeightBalanceConfig", back_populates="stations")


class WeightBalanceEntry(db.Model):
    __tablename__ = "wb_entries"

    id = db.Column(db.Integer, primary_key=True)
    config_id = db.Column(
        db.Integer, db.ForeignKey("wb_configs.id", ondelete="CASCADE"), nullable=False
    )
    date = db.Column(db.Date, nullable=False)
    label = db.Column(db.String(100), nullable=True)
    total_weight = db.Column(db.Numeric(7, 2), nullable=False)  # kg
    loaded_cg = db.Column(db.Numeric(7, 2), nullable=False)  # mm
    is_in_envelope = db.Column(db.Boolean, nullable=False)
    # {station_id_str: value} — fuel stations store volume (L or gal), non-fuel store kg
    station_weights = db.Column(db.JSON, nullable=False, default=dict)
    # Who made the calculation: only they (or an owner/admin) change it.
    # NULL for calculations made before this was recorded.
    created_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    config = db.relationship("WeightBalanceConfig", back_populates="entries")


class DataCheckDismissal(db.Model):
    """A data-check finding (services.data_checks) someone looked at and
    decided to leave as it is. Keyed by the finding's key, which includes
    the GPS-side value: if the track changes, the finding comes back."""

    __tablename__ = "data_check_dismissals"
    __table_args__ = (db.UniqueConstraint("flight_id", "key"),)

    id = db.Column(db.Integer, primary_key=True)
    flight_id = db.Column(
        db.Integer,
        db.ForeignKey("flights.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    key = db.Column(db.String(96), nullable=False)
    dismissed_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class HangarAirfield(db.Model):
    """An airfield a hangar adds itself (#760): a private strip, a microlight
    field — one not in the bundled airfield list (app/data/airports.csv),
    whose codes it can't take, so a listed field can't be moved.
    services.airfields merges these with the list: data checks and GPS
    airfield naming then treat it like a listed one."""

    __tablename__ = "hangar_airfields"
    __table_args__ = (
        db.UniqueConstraint("tenant_id", "code"),
        db.CheckConstraint(
            "latitude >= -90 AND latitude <= 90",
            name="ck_hangar_airfields_latitude",
        ),
        db.CheckConstraint(
            "longitude >= -180 AND longitude <= 180",
            name="ck_hangar_airfields_longitude",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    code = db.Column(db.String(8), nullable=False)
    name = db.Column(db.String(128), nullable=False)
    latitude = db.Column(db.Float, nullable=False)
    longitude = db.Column(db.Float, nullable=False)
    created_by_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    # Data checks are cached per aircraft (services.data_checks): a field
    # added, moved or removed must change the cache's fingerprint.
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    created_by = db.relationship("User", foreign_keys=[created_by_user_id])


class AppSetting(db.Model):
    __tablename__ = "app_settings"

    key = db.Column(db.String(64), primary_key=True)
    value = db.Column(db.Text, nullable=True)


# ── Phase 33: Airworthiness Requirements Tracker ──────────────────────────────


class EASASourceNode(db.Model):
    """
    Maps a Component to one leaf node in the EASA Safety Publications Tool
    taxonomy tree (TC holder → type → model). One component may have multiple
    nodes (e.g. base TC plus an installed STC that also carries ADs).
    """

    __tablename__ = "easa_source_nodes"

    id = db.Column(db.Integer, primary_key=True)
    component_id = db.Column(
        db.Integer, db.ForeignKey("components.id", ondelete="CASCADE"), nullable=False
    )
    tc_holder_node_id = db.Column(db.String(16), nullable=False)
    tc_holder_name = db.Column(db.String(128), nullable=False)
    type_node_id = db.Column(db.String(16), nullable=False)
    type_name = db.Column(db.String(128), nullable=False)
    model_node_id = db.Column(db.String(16), nullable=False)
    model_name = db.Column(db.String(128), nullable=False)
    last_synced_at = db.Column(db.DateTime(timezone=True), nullable=True)
    consecutive_errors = db.Column(db.Integer, nullable=False, default=0)

    component = db.relationship("Component", back_populates="easa_source_nodes")
    documents = db.relationship(
        "AirworthinessDocument",
        back_populates="source_node",
        cascade="all, delete-orphan",
    )

    @property
    def display_path(self) -> str:
        return f"{self.tc_holder_name} / {self.type_name} / {self.model_name}"


class AirworthinessDocType:
    AD = "ad"
    MANDATORY_SB = "mandatory_sb"
    SB = "sb"
    SIB = "sib"
    ARC = "arc"
    MANUAL = "manual"

    ALL = (AD, MANDATORY_SB, SB, SIB, ARC, MANUAL)
    SYNCED = (AD, SIB)  # types populated by EASA sync
    # N_()-marked: rendered through gettext() at the template layer, not here.
    LABELS: ClassVar[dict[str, str]] = {
        AD: N_("AD"),
        MANDATORY_SB: N_("Mandatory SB"),
        SB: N_("SB"),
        SIB: N_("SIB"),
        ARC: N_("ARC"),
        MANUAL: N_("Manual"),
    }


class AirworthinessDocStatus:
    PENDING_REVIEW = "pending_review"
    COMPLIED = "complied"
    NOT_APPLICABLE = "not_applicable"
    DEFERRED = "deferred"
    QUESTION = "question"

    ALL = (PENDING_REVIEW, COMPLIED, NOT_APPLICABLE, DEFERRED, QUESTION)


class AirworthinessDocument(db.Model):
    """
    One airworthiness-related document (AD, SB, SIB, ARC, …) applicable to a
    component.  Synced documents reference a source_node; manually entered
    documents have source_node_id = NULL.
    """

    __tablename__ = "airworthiness_documents"

    id = db.Column(db.Integer, primary_key=True)
    doc_type = db.Column(db.String(16), nullable=False)
    reference = db.Column(db.String(64), nullable=False)
    title = db.Column(db.String(256), nullable=True)
    source_node_id = db.Column(
        db.Integer,
        db.ForeignKey("easa_source_nodes.id", ondelete="CASCADE"),
        nullable=True,
    )
    # For manual entries without a source node, store the component directly
    component_id = db.Column(
        db.Integer, db.ForeignKey("components.id", ondelete="CASCADE"), nullable=True
    )
    doc_url = db.Column(db.String(512), nullable=True)
    # For ARC: date the certificate expires
    expiry_date = db.Column(db.Date, nullable=True)
    first_seen_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    source_node = db.relationship("EASASourceNode", back_populates="documents")
    component = db.relationship("Component", back_populates="airworthiness_documents")
    statuses = db.relationship(
        "AirworthinessDocumentStatus",
        back_populates="document",
        cascade="all, delete-orphan",
    )

    @property
    def is_manual(self) -> bool:
        return self.source_node_id is None


class AirworthinessDocumentStatus(db.Model):
    """
    Compliance state of one AirworthinessDocument for one aircraft.
    Unique per (aircraft_id, document_id).
    """

    __tablename__ = "airworthiness_document_statuses"
    __table_args__ = (
        db.UniqueConstraint("aircraft_id", "document_id", name="uq_aw_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    document_id = db.Column(
        db.Integer,
        db.ForeignKey("airworthiness_documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    status = db.Column(
        db.String(24), nullable=False, default=AirworthinessDocStatus.PENDING_REVIEW
    )
    notes = db.Column(db.Text, nullable=True)
    compliance_date = db.Column(db.Date, nullable=True)
    next_review_date = db.Column(db.Date, nullable=True)
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    aircraft = db.relationship("Aircraft", back_populates="airworthiness_statuses")
    document = db.relationship("AirworthinessDocument", back_populates="statuses")


class InstalledSTC(db.Model):
    """
    Registry of Supplemental Type Certificates physically installed on an
    aircraft.  No compliance workflow — presence/absence is the record.
    """

    __tablename__ = "installed_stcs"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    stc_number = db.Column(db.String(64), nullable=False)
    title = db.Column(db.String(256), nullable=True)
    tc_holder = db.Column(db.String(128), nullable=True)
    installation_date = db.Column(db.Date, nullable=True)
    notes = db.Column(db.Text, nullable=True)

    aircraft = db.relationship("Aircraft", back_populates="installed_stcs")


class AdSbStatus:
    """Status tags for an AD/SB compliance-board item (backlog: AD/SB
    compliance board — an owner's working summary, not the authoritative
    FAA/EASA record)."""

    RECURRING = "recurring"
    CONDITIONAL = "conditional"
    VERIFY_PART_NUMBER = "verify_part_number"
    CLOSED = "closed"
    NOT_APPLICABLE = "not_applicable"
    ALL: ClassVar[set[str]] = {
        RECURRING,
        CONDITIONAL,
        VERIFY_PART_NUMBER,
        CLOSED,
        NOT_APPLICABLE,
    }
    LABELS: ClassVar[dict[str, str]] = {
        RECURRING: "Recurring",
        CONDITIONAL: "Conditional",
        VERIFY_PART_NUMBER: "Verify part number",
        CLOSED: "Closed",
        NOT_APPLICABLE: "N/A",
    }
    # Statuses that still need attention at the next annual — drives both
    # the board's "open" filter and the print/checklist item list.
    OPEN: ClassVar[set[str]] = {RECURRING, CONDITIONAL, VERIFY_PART_NUMBER}


class AdSbItem(db.Model):
    """An owner's working AD/SB (Airworthiness Directive / Service
    Bulletin) compliance-tracking entry for one aircraft. Explicitly not
    the authoritative FAA/EASA record — see the disclaimer shown on the
    board itself."""

    __tablename__ = "ad_sb_items"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    component_id = db.Column(
        db.Integer, db.ForeignKey("components.id", ondelete="SET NULL"), nullable=True
    )
    # Keep the recorded serial even if the component is later edited or deleted.
    component_serial_number = db.Column(db.String(64), nullable=True)
    reference = db.Column(db.String(64), nullable=False)  # e.g. "AD 2023-0048"
    title = db.Column(db.String(256), nullable=True)
    status = db.Column(
        db.String(32),
        nullable=False,
        default=AdSbStatus.CONDITIONAL,
        server_default=AdSbStatus.CONDITIONAL,
    )
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    aircraft = db.relationship("Aircraft", back_populates="ad_sb_items")

    __table_args__ = (
        db.Index("ix_ad_sb_items_aircraft_id", aircraft_id),
        db.Index("ix_ad_sb_items_component_id", component_id),
    )


class EquipmentStatus:
    """Per-unit status for an avionics/equipment inventory item (backlog:
    avionics inventory with per-unit status and an upgrade wish list)."""

    SERVICEABLE = "serviceable"
    OPEN_SQUAWK = "open_squawk"
    PLACARDED_INOPERATIVE = "placarded_inoperative"
    ALL: ClassVar[set[str]] = {SERVICEABLE, OPEN_SQUAWK, PLACARDED_INOPERATIVE}
    LABELS: ClassVar[dict[str, str]] = {
        SERVICEABLE: "Serviceable",
        OPEN_SQUAWK: "Open squawk",
        PLACARDED_INOPERATIVE: "Placarded inoperative",
    }


class AvionicsUnit(db.Model):
    """An installed avionics/equipment unit tracked separately from the
    generic Component/maintenance-trigger model — this is a simple
    inventory entry (role, status, certification notes), not a TBO/life-
    limit-tracked part."""

    __tablename__ = "avionics_units"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    role = db.Column(db.String(64), nullable=False)  # e.g. "COM1", "Transponder"
    make = db.Column(db.String(64), nullable=True)
    model = db.Column(db.String(64), nullable=True)
    serial_number = db.Column(db.String(64), nullable=True)
    status = db.Column(
        db.String(32),
        nullable=False,
        default=EquipmentStatus.SERVICEABLE,
        server_default=EquipmentStatus.SERVICEABLE,
    )
    # Certification history and STC/AFMS approvals — free text rather than a
    # separate sub-model, matching this table's own "simple inventory" scope.
    certification_notes = db.Column(db.Text, nullable=True)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    aircraft = db.relationship("Aircraft", back_populates="avionics_units")

    __table_args__ = (db.Index("ix_avionics_units_aircraft_id", aircraft_id),)


class EquipmentWishlistItem(db.Model):
    """A planned equipment upgrade an owner is considering — separate from
    what's actually installed (AvionicsUnit)."""

    __tablename__ = "equipment_wishlist_items"

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    title = db.Column(db.String(256), nullable=False)
    rough_cost = db.Column(db.Numeric(10, 2), nullable=True)
    # What installing it would require — downtime, STC, panel space, etc.
    requirements = db.Column(db.Text, nullable=True)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    aircraft = db.relationship("Aircraft", back_populates="equipment_wishlist_items")

    __table_args__ = (db.Index("ix_equipment_wishlist_items_aircraft_id", aircraft_id),)


# ── Phase 34: Email Notifications ─────────────────────────────────────────────


class NotificationType:
    """String constants for all supported notification types.

    Stored as plain strings in the DB — no enum migration needed to add types.
    """

    GROUNDING_SNAG_OPENED = "grounding_snag_opened"
    SNAG_REPORTED = "snag_reported"
    RESERVATION_CONFIRMED = "reservation_confirmed"
    RESERVATION_CANCELLED = "reservation_cancelled"
    RESERVATION_REQUEST = "reservation_request"
    MAINTENANCE_DUE_SOON = "maintenance_due_soon"
    MAINTENANCE_OVERDUE = "maintenance_overdue"
    INSURANCE_EXPIRING = "insurance_expiring"
    ARC_EXPIRY = "arc_expiry"
    MEDICAL_EXPIRING = "medical_expiring"
    SEP_RATING_EXPIRING = "sep_rating_expiring"
    DOCUMENT_EXPIRING = "document_expiring"
    NEW_MEMBER_JOINED = "new_member_joined"
    AIRWORTHINESS_REVIEW_DUE = "airworthiness_review_due"
    EASA_SYNC_NEW_AD = "easa_sync_new_ad"
    RENTER_AUTHORIZATION_EXPIRY = "renter_authorization_expiry"
    RESERVATION_AIRCRAFT_GROUNDED = "reservation_aircraft_grounded"
    PERSONAL_MINIMUMS_RECENCY = "personal_minimums_recency"
    CREW_INVITE = "crew_invite"
    CREW_INVITE_ANSWERED = "crew_invite_answered"
    SHARED_FLIGHT_CHANGED = "shared_flight_changed"
    FLIGHT_CORRECTION = "flight_correction"
    CREW_CLAIM = "crew_claim"
    PASSPORT_EXPIRING = "passport_expiring"
    AIRWORTHINESS_DIGEST = "airworthiness_digest"
    DATA_CHECKS_DIGEST = "data_checks_digest"

    ALL: ClassVar[list[str]] = [
        GROUNDING_SNAG_OPENED,
        SNAG_REPORTED,
        RESERVATION_CONFIRMED,
        RESERVATION_CANCELLED,
        RESERVATION_REQUEST,
        MAINTENANCE_DUE_SOON,
        MAINTENANCE_OVERDUE,
        INSURANCE_EXPIRING,
        ARC_EXPIRY,
        MEDICAL_EXPIRING,
        SEP_RATING_EXPIRING,
        DOCUMENT_EXPIRING,
        NEW_MEMBER_JOINED,
        AIRWORTHINESS_REVIEW_DUE,
        EASA_SYNC_NEW_AD,
        RENTER_AUTHORIZATION_EXPIRY,
        RESERVATION_AIRCRAFT_GROUNDED,
        PERSONAL_MINIMUMS_RECENCY,
        CREW_INVITE,
        CREW_INVITE_ANSWERED,
        SHARED_FLIGHT_CHANGED,
        FLIGHT_CORRECTION,
        CREW_CLAIM,
        PASSPORT_EXPIRING,
        AIRWORTHINESS_DIGEST,
        DATA_CHECKS_DIGEST,
    ]

    # System defaults — coded constants; DB only stores per-user or per-tenant overrides
    SYSTEM_DEFAULTS: ClassVar[dict[str, dict]] = {
        GROUNDING_SNAG_OPENED: {"enabled": True, "threshold_days": None},
        SNAG_REPORTED: {"enabled": False, "threshold_days": None},
        RESERVATION_CONFIRMED: {"enabled": True, "threshold_days": None},
        RESERVATION_CANCELLED: {"enabled": True, "threshold_days": None},
        RESERVATION_REQUEST: {"enabled": True, "threshold_days": None},
        MAINTENANCE_DUE_SOON: {"enabled": True, "threshold_days": 30},
        MAINTENANCE_OVERDUE: {"enabled": True, "threshold_days": None},
        INSURANCE_EXPIRING: {"enabled": True, "threshold_days": 30},
        ARC_EXPIRY: {"enabled": True, "threshold_days": 60},
        MEDICAL_EXPIRING: {"enabled": True, "threshold_days": 60},
        SEP_RATING_EXPIRING: {"enabled": True, "threshold_days": 60},
        DOCUMENT_EXPIRING: {"enabled": True, "threshold_days": 30},
        NEW_MEMBER_JOINED: {"enabled": False, "threshold_days": None},
        AIRWORTHINESS_REVIEW_DUE: {"enabled": True, "threshold_days": 30},
        EASA_SYNC_NEW_AD: {"enabled": True, "threshold_days": None},
        RENTER_AUTHORIZATION_EXPIRY: {"enabled": True, "threshold_days": 30},
        RESERVATION_AIRCRAFT_GROUNDED: {"enabled": True, "threshold_days": None},
        PERSONAL_MINIMUMS_RECENCY: {"enabled": True, "threshold_days": None},
        CREW_INVITE: {"enabled": True, "threshold_days": None},
        CREW_INVITE_ANSWERED: {"enabled": True, "threshold_days": None},
        SHARED_FLIGHT_CHANGED: {"enabled": True, "threshold_days": None},
        FLIGHT_CORRECTION: {"enabled": True, "threshold_days": None},
        CREW_CLAIM: {"enabled": True, "threshold_days": None},
        PASSPORT_EXPIRING: {"enabled": False, "threshold_days": 30},
        # Weekly summary (Mondays) — opt-in, on top of the per-event alerts.
        AIRWORTHINESS_DIGEST: {"enabled": True, "threshold_days": None},
        # Weekly (Mondays), only when the data checks found something new.
        DATA_CHECKS_DIGEST: {"enabled": True, "threshold_days": None},
    }

    # Capability flags required — user sees this type in their prefs if they have >= 1
    # "is_owner" | "is_pilot" | "is_maint" match init.py context processor naming
    REQUIRED_CAPS: ClassVar[dict[str, list[str]]] = {
        GROUNDING_SNAG_OPENED: ["is_owner", "is_maint"],
        SNAG_REPORTED: ["is_owner"],
        RESERVATION_CONFIRMED: ["is_pilot"],
        RESERVATION_CANCELLED: ["is_pilot"],
        RESERVATION_REQUEST: ["is_owner"],
        MAINTENANCE_DUE_SOON: ["is_owner", "is_maint"],
        MAINTENANCE_OVERDUE: ["is_owner", "is_maint"],
        INSURANCE_EXPIRING: ["is_owner"],
        ARC_EXPIRY: ["is_owner"],
        MEDICAL_EXPIRING: ["is_pilot"],
        SEP_RATING_EXPIRING: ["is_pilot"],
        DOCUMENT_EXPIRING: ["is_owner", "is_maint"],
        NEW_MEMBER_JOINED: ["is_owner"],
        AIRWORTHINESS_REVIEW_DUE: ["is_owner", "is_maint"],
        EASA_SYNC_NEW_AD: ["is_owner", "is_maint"],
        RENTER_AUTHORIZATION_EXPIRY: ["is_owner"],
        # Any authenticated role that could hold a reservation.
        RESERVATION_AIRCRAFT_GROUNDED: ["is_owner", "is_pilot", "is_maint"],
        PERSONAL_MINIMUMS_RECENCY: ["is_pilot"],
        CREW_INVITE: ["is_pilot"],
        CREW_INVITE_ANSWERED: ["is_pilot"],
        SHARED_FLIGHT_CHANGED: ["is_pilot"],
        FLIGHT_CORRECTION: ["is_pilot"],
        CREW_CLAIM: ["is_pilot"],
        PASSPORT_EXPIRING: ["is_passport"],
        AIRWORTHINESS_DIGEST: ["is_owner", "is_maint"],
        DATA_CHECKS_DIGEST: ["is_owner"],
    }

    # Types that have a configurable days-ahead threshold
    HAS_THRESHOLD: ClassVar[set[str]] = {
        MAINTENANCE_DUE_SOON,
        INSURANCE_EXPIRING,
        ARC_EXPIRY,
        MEDICAL_EXPIRING,
        SEP_RATING_EXPIRING,
        DOCUMENT_EXPIRING,
        AIRWORTHINESS_REVIEW_DUE,
        RENTER_AUTHORIZATION_EXPIRY,
        PASSPORT_EXPIRING,
    }


class NotificationPreference(db.Model):
    """Per-user notification preference override within a tenant (level 1 of 3)."""

    __tablename__ = "notification_preferences"
    __table_args__ = (
        db.UniqueConstraint(
            "user_id", "tenant_id", "notification_type", name="uq_notif_pref"
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    notification_type = db.Column(db.String(64), nullable=False)
    enabled = db.Column(db.Boolean, nullable=False)
    threshold_days = db.Column(db.Integer, nullable=True)
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    user = db.relationship("User")
    tenant = db.relationship("Tenant")


class TenantNotificationDefault(db.Model):
    """Per-tenant override of system notification defaults (level 2 of 3)."""

    __tablename__ = "tenant_notification_defaults"
    __table_args__ = (
        db.UniqueConstraint(
            "tenant_id", "notification_type", name="uq_tenant_notif_default"
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    notification_type = db.Column(db.String(64), nullable=False)
    enabled = db.Column(db.Boolean, nullable=False)
    threshold_days = db.Column(db.Integer, nullable=True)
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    tenant = db.relationship("Tenant")


class NotificationSendLog(db.Model):
    """Records that a given (user, notification instance) was emailed on a
    given calendar day -- makes run_daily_checks() idempotent within a day,
    so a server restart mid-day (or a second manual run) does not resend
    everything already sent earlier. subject_ref identifies the specific
    instance a notification is about (e.g. "aircraft:12", "document:34"),
    distinct from notification_type which identifies the kind of alert."""

    __tablename__ = "notification_send_log"
    __table_args__ = (
        db.UniqueConstraint(
            "user_id",
            "tenant_id",
            "notification_type",
            "subject_ref",
            "sent_date",
            name="uq_notif_send_log",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    notification_type = db.Column(db.String(64), nullable=False)
    subject_ref = db.Column(db.String(128), nullable=False)
    sent_date = db.Column(db.Date, nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    user = db.relationship("User")
    tenant = db.relationship("Tenant")


class NotificationSnooze(db.Model):
    """Per-recipient, per-instance reminder snooze, keyed the same way as
    NotificationSendLog (notification_type + subject_ref). snoozed_value is
    NULL until the user follows the one-click email link and confirms;
    once set, it is compared against the live deadline value on every
    subsequent check -- a match suppresses the email, a mismatch means the
    underlying deadline changed (e.g. a renewed document was uploaded) and
    the snooze is treated as stale/cleared automatically."""

    __tablename__ = "notification_snoozes"
    __table_args__ = (
        db.UniqueConstraint(
            "user_id",
            "tenant_id",
            "notification_type",
            "subject_ref",
            name="uq_notif_snooze",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    notification_type = db.Column(db.String(64), nullable=False)
    subject_ref = db.Column(db.String(128), nullable=False)
    token = db.Column(
        db.String(64),
        unique=True,
        nullable=False,
        default=lambda: secrets.token_urlsafe(32),
    )
    label = db.Column(db.String(256), nullable=False)
    current_value = db.Column(db.String(64), nullable=False)
    snoozed_value = db.Column(db.String(64), nullable=True)
    snoozed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    user = db.relationship("User")
    tenant = db.relationship("Tenant")

    @property
    def is_active(self) -> bool:
        return (
            self.snoozed_value is not None and self.snoozed_value == self.current_value
        )


class BillingAccountKind:
    """Shared billing core (Phases 37/39/41) — see docs/billing_service_design.md."""

    RENTER = "renter"  # Phase 37 — scoped to the tenant (all aircraft)
    CO_OWNER = "co_owner"  # Phase 39 — scoped to one aircraft
    MEMBER = "member"  # Phase 43 — scoped to the tenant

    ALL: ClassVar[set[str]] = {RENTER, CO_OWNER, MEMBER}


class BillingAccount(db.Model):
    """One row per (tenant, user, scope). Created lazily by BillingService —
    there is no UI to create an account directly."""

    __tablename__ = "billing_accounts"
    __table_args__ = (
        # A plain UniqueConstraint on (tenant_id, user_id, kind, aircraft_id)
        # would NOT prevent duplicate renter/member accounts: aircraft_id is
        # NULL for those (tenant-scoped, not aircraft-scoped) kinds, and SQL
        # unique constraints treat NULL as distinct from every other NULL.
        # Two partial unique indexes close that gap: one for aircraft-scoped
        # (co_owner) rows, one for tenant-scoped (renter/member) rows.
        db.Index(
            "uq_billing_account_scope_aircraft",
            "tenant_id",
            "user_id",
            "kind",
            "aircraft_id",
            unique=True,
            sqlite_where=db.text("aircraft_id IS NOT NULL"),
            postgresql_where=db.text("aircraft_id IS NOT NULL"),
        ),
        db.Index(
            "uq_billing_account_scope_fleet",
            "tenant_id",
            "user_id",
            "kind",
            unique=True,
            sqlite_where=db.text("aircraft_id IS NULL"),
            postgresql_where=db.text("aircraft_id IS NULL"),
        ),
        db.Index("ix_billing_accounts_tenant_id", "tenant_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=True
    )  # co_owner only
    kind = db.Column(db.String(16), nullable=False)  # BillingAccountKind
    currency = db.Column(db.String(4), nullable=False, default="EUR")
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    tenant = db.relationship("Tenant")
    user = db.relationship("User", foreign_keys=[user_id])
    aircraft = db.relationship("Aircraft")
    entries = db.relationship(
        "LedgerEntry", back_populates="account", cascade="all, delete-orphan"
    )


class LedgerEntryType:
    """Append-only ledger entry types. No update/delete route may ever exist
    for LedgerEntry — corrections are posted as reversal entries."""

    CHARGE = "charge"  # money the account holder owes (positive amount)
    PAYMENT = "payment"  # money received from the holder (negative amount)
    CREDIT = "credit"  # reduction of debt, e.g. fuel reimbursement (negative)
    ADJUSTMENT = "adjustment"  # manual correction, either sign, requires note
    OPENING = "opening"  # opening balance / co-owner buy-in

    ALL: ClassVar[set[str]] = {CHARGE, PAYMENT, CREDIT, ADJUSTMENT, OPENING}


class LedgerEntry(db.Model):
    """Append-only. Sign convention: positive amount = the holder owes more;
    negative = the holder owes less. balance = sum(amount)."""

    __tablename__ = "ledger_entries"
    __table_args__ = (
        db.Index("ix_ledger_entries_account_id", "account_id"),
        # An entry is reversed at most once, even by concurrent requests.
        # NULLs (every entry that is not a reversal) never conflict.
        db.Index("uq_ledger_entries_reverses_id", "reverses_id", unique=True),
    )

    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(
        db.Integer,
        db.ForeignKey("billing_accounts.id", ondelete="CASCADE"),
        nullable=False,
    )
    entry_type = db.Column(db.String(16), nullable=False)  # LedgerEntryType
    amount = db.Column(db.Numeric(10, 2), nullable=False)  # signed
    description = db.Column(db.String(255), nullable=False)
    entry_date = db.Column(db.Date, nullable=False)  # business date, not created_at
    # Link back to the domain object that produced the entry, for drill-down:
    source_type = db.Column(db.String(32), nullable=True)  # e.g. "rental_charge"
    source_id = db.Column(db.Integer, nullable=True)
    # Hourly charges (co-owner flight usage, hourly reserve contribution):
    # the rate they were billed at, kept when the aircraft's rate changes.
    unit_rate = db.Column(db.Numeric(10, 2), nullable=True)
    # SET NULL, not RESTRICT: entries are never deleted in the app (append-only,
    # no delete route) so this only matters for admin-level DB surgery / test
    # cleanup — a self-referential RESTRICT here blocks a bulk DELETE FROM
    # ledger_entries entirely, since SQLite can't order same-table FK checks.
    reverses_id = db.Column(
        db.Integer,
        db.ForeignKey("ledger_entries.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_by_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    account = db.relationship("BillingAccount", back_populates="entries")
    reverses = db.relationship(
        "LedgerEntry", foreign_keys=[reverses_id], remote_side="LedgerEntry.id"
    )
    created_by = db.relationship("User", foreign_keys=[created_by_id])


# ── Phase 39: Shared Ownership ────────────────────────────────────────────────


class AircraftOwner(db.Model):
    """A co-owner of one aircraft. share_pct values for one aircraft always
    sum to exactly 100.00 (enforced in the manage-owners route — rows are
    only ever written through that form, which replaces the full owner set
    for an aircraft atomically). Share percentage is financial only — each
    co-owner always has exactly one vote regardless of share size, so no
    voting-weight column exists."""

    __tablename__ = "aircraft_owners"
    __table_args__ = (
        db.UniqueConstraint("aircraft_id", "user_id", name="uq_aircraft_owner"),
        db.Index("ix_aircraft_owners_aircraft_id", "aircraft_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    share_pct = db.Column(db.Numeric(5, 2), nullable=False)  # 0.01 - 100.00
    buy_in_amount = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    aircraft = db.relationship("Aircraft", back_populates="owners")
    user = db.relationship("User")


class CoOwnerValuationSnapshot(db.Model):
    """Phase 39e: immutable point-in-time capital value per co-owner. No
    update or delete route may ever exist for this table — reproducible by
    construction, since the ledger it summarises is itself append-only."""

    __tablename__ = "co_owner_valuation_snapshots"
    __table_args__ = (db.Index("ix_covs_aircraft_id", "aircraft_id"),)

    id = db.Column(db.Integer, primary_key=True)
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False
    )
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    valuation_date = db.Column(db.Date, nullable=False)
    share_pct = db.Column(db.Numeric(5, 2), nullable=False)  # copied at snapshot time
    capital_balance = db.Column(
        db.Numeric(10, 2), nullable=False
    )  # -balance(account, as_of=valuation_date)
    note = db.Column(db.String(255), nullable=True)
    created_by_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    aircraft = db.relationship("Aircraft")
    user = db.relationship("User", foreign_keys=[user_id])
    created_by = db.relationship("User", foreign_keys=[created_by_id])


# Session.info key: user ids whose password_hash change in the current flush is a
# re-hash of the same verified password (see services.auth_sessions).
SAME_PASSWORD_REHASH = "same_password_rehash"


@event.listens_for(User, "before_update")
def _rotate_auth_version(_mapper: Any, _connection: Any, user: User) -> None:
    """A security change must remain revoking even if its old value is restored.

    Exception: a stronger re-hash of the same verified password
    (services.auth_sessions.rehash_password), when nothing else changed.
    """
    state = inspect(user)
    flagged = (
        state.session.info.get(SAME_PASSWORD_REHASH, set()) if state.session else set()
    )
    same_password_rehash = user.id in flagged
    flagged.discard(user.id)
    changed = [
        name
        for name in ("password_hash", "totp_secret", "is_active")
        if state.attrs[name].history.has_changes()
    ]
    if changed and not (same_password_rehash and changed == ["password_hash"]):
        user.auth_version = secrets.token_hex(16)


@event.listens_for(Tenant, "before_update")
def _revoke_changed_tenant_sessions(
    _mapper: Any, connection: Any, tenant: Tenant
) -> None:
    if inspect(tenant).attrs.is_active.history.has_changes():
        connection.execute(
            update(User)
            .where(
                User.is_instance_admin.is_(False),
                User.id.in_(
                    select(TenantUser.user_id).where(TenantUser.tenant_id == tenant.id)
                ),
            )
            .values(auth_version=secrets.token_hex(16))
        )


@event.listens_for(TenantUser, "after_delete")
def _revoke_removed_membership(
    _mapper: Any, connection: Any, membership: TenantUser
) -> None:
    connection.execute(
        update(User)
        .where(User.id == membership.user_id, User.is_instance_admin.is_(False))
        .values(auth_version=secrets.token_hex(16))
    )


# ── Airfield passports ──────────────────────────────────────────────────────


class PassportAirfieldIdentity(db.Model):
    """A referenced airfield, independent of its current code or any passport."""

    __tablename__ = "passport_airfield_identities"
    __table_args__ = (
        db.UniqueConstraint("tenant_id", "source", "source_id"),
        db.UniqueConstraint("tenant_id", "id"),
        db.CheckConstraint("latitude BETWEEN -90 AND 90"),
        db.CheckConstraint("longitude BETWEEN -180 AND 180"),
        db.CheckConstraint("(latitude IS NULL) = (longitude IS NULL)"),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    source = db.Column(db.String(32), nullable=False)
    source_id = db.Column(db.String(64), nullable=True)
    ident = db.Column(db.String(64), nullable=True)
    icao_code = db.Column(db.String(16), nullable=True)
    name = db.Column(db.String(255), nullable=False)
    latitude = db.Column(db.Numeric(10, 7), nullable=True)
    longitude = db.Column(db.Numeric(11, 7), nullable=True)
    country = db.Column(db.String(2), nullable=True)
    region = db.Column(db.String(32), nullable=True)
    airfield_type = db.Column(db.String(32), nullable=True)
    is_closed = db.Column(db.Boolean, nullable=False, default=False)
    # User corrections never overwrite source-owned values on a refresh.
    overrides = db.Column(db.JSON, nullable=False, default=dict)
    source_url = db.Column(db.String(512), nullable=True)
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class PassportAirfieldAlias(db.Model):
    """Dated code history; collisions remain explicit rather than guessed."""

    __tablename__ = "passport_airfield_aliases"
    __table_args__ = (
        db.CheckConstraint(
            "valid_from IS NULL OR valid_until IS NULL OR valid_from <= valid_until"
        ),
        db.Index("ix_passport_alias_code_dates", "code", "valid_from", "valid_until"),
    )

    id = db.Column(db.Integer, primary_key=True)
    airfield_id = db.Column(
        db.Integer,
        db.ForeignKey("passport_airfield_identities.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    code = db.Column(db.String(64), nullable=False)
    # Set only for aliases derived from the bundled public catalogue.
    catalogue_source_id = db.Column(db.String(64), nullable=True)
    valid_from = db.Column(db.Date, nullable=True)
    valid_until = db.Column(db.Date, nullable=True)


class PassportSeries(db.Model):
    """A simple relationship between independent passports, not a schedule."""

    __tablename__ = "passport_series"
    __table_args__ = (db.UniqueConstraint("tenant_id", "id"),)

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    owner_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    title = db.Column(db.String(128), nullable=False)
    is_group = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )


class PassportSeriesMember(db.Model):
    """Persistent group access; never grants participation or historical vouchers."""

    __tablename__ = "passport_series_members"
    __table_args__ = (
        db.ForeignKeyConstraint(
            ["tenant_id", "series_id"],
            ["passport_series.tenant_id", "passport_series.id"],
            ondelete="CASCADE",
        ),
        db.ForeignKeyConstraint(
            ["user_id", "tenant_id"],
            ["tenant_users.user_id", "tenant_users.tenant_id"],
            ondelete="CASCADE",
        ),
    )
    series_id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, nullable=False, index=True)
    display_name = db.Column(db.String(128), nullable=False)
    is_active = db.Column(
        db.Boolean, nullable=False, default=True, server_default=db.true()
    )
    blocked = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    joined_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class PassportOwnershipOffer(db.Model):
    """Authenticated, expiring offer; never a link that identifies a participant."""

    __tablename__ = "passport_ownership_offers"
    series_id = db.Column(
        db.Integer,
        db.ForeignKey("passport_series.id", ondelete="CASCADE"),
        primary_key=True,
    )
    requester_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    target_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    request_key = db.Column(db.String(32), nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)


class Passport(db.Model):
    __tablename__ = "passports"
    __table_args__ = (
        db.CheckConstraint("series_display_order >= 0"),
        db.CheckConstraint("default_voucher_quantity BETWEEN 0 AND 100000"),
        db.CheckConstraint(
            "start_date IS NULL OR end_date IS NULL OR start_date <= end_date"
        ),
        db.UniqueConstraint("tenant_id", "id"),
        db.UniqueConstraint("series_id", "id"),
        db.ForeignKeyConstraint(
            ["tenant_id", "series_id"],
            ["passport_series.tenant_id", "passport_series.id"],
            ondelete="NO ACTION",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    owner_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Series deletion detaches editions; it never destroys their evidence.
    series_id = db.Column(
        db.Integer,
        db.ForeignKey("passport_series.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    series_display_order = db.Column(
        db.Integer, nullable=False, default=0, server_default="0"
    )
    default_voucher_quantity = db.Column(
        db.Integer, nullable=False, default=0, server_default="0"
    )
    is_group = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    title = db.Column(db.String(128), nullable=False)
    description = db.Column(db.Text, nullable=True)
    start_date = db.Column(db.Date, nullable=True)
    end_date = db.Column(db.Date, nullable=True)
    edition_label = db.Column(db.String(128), nullable=True)
    source_url = db.Column(db.String(512), nullable=True)
    source_retrieved_at = db.Column(db.DateTime(timezone=True), nullable=True)
    archived_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class PassportInvitation(db.Model):
    """A shareable admission capability for one edition, never a user identity."""

    __tablename__ = "passport_invitations"
    passport_id = db.Column(
        db.Integer, db.ForeignKey("passports.id", ondelete="CASCADE"), primary_key=True
    )
    token_hash = db.Column(db.String(64), nullable=False, unique=True)
    key_nonce = db.Column(db.String(64), nullable=False)
    enabled = db.Column(
        db.Boolean, nullable=False, default=True, server_default=db.true()
    )
    expires_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class PassportGroupBlock(db.Model):
    """Removal survives account/membership deletion without retaining an email."""

    __tablename__ = "passport_group_blocks"
    __table_args__ = (
        db.ForeignKeyConstraint(
            ["series_id", "passport_id"],
            ["passports.series_id", "passports.id"],
            ondelete="CASCADE",
        ),
        db.UniqueConstraint("series_id", "passport_id", "email_hash"),
        db.Index(
            "uq_passport_group_block",
            "series_id",
            "email_hash",
            unique=True,
            postgresql_where=text("passport_id IS NULL"),
            sqlite_where=text("passport_id IS NULL"),
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    series_id = db.Column(
        db.Integer,
        db.ForeignKey("passport_series.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    passport_id = db.Column(db.Integer, nullable=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    email_hash = db.Column(db.String(64), nullable=False)
    display_name = db.Column(db.String(128), nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class PassportDraft(db.Model):
    """Bounded, expiring builder state; browsers receive only an opaque token."""

    __tablename__ = "passport_drafts"

    token_hash = db.Column(db.String(64), primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    passport_id = db.Column(
        db.Integer,
        db.ForeignKey("passports.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    base_fingerprint = db.Column(db.String(64), nullable=False)
    revision = db.Column(db.Integer, nullable=False, default=0)
    expires_at = db.Column(db.BigInteger, nullable=False, index=True)
    payload = db.Column(db.JSON, nullable=False)


class PassportAirfield(db.Model):
    __tablename__ = "passport_airfields"
    __table_args__ = (
        db.UniqueConstraint("passport_id", "airfield_id"),
        db.UniqueConstraint("passport_id", "id"),
        db.ForeignKeyConstraint(
            ["tenant_id", "passport_id"],
            ["passports.tenant_id", "passports.id"],
            ondelete="CASCADE",
        ),
        db.ForeignKeyConstraint(
            ["tenant_id", "airfield_id"],
            [
                "passport_airfield_identities.tenant_id",
                "passport_airfield_identities.id",
            ],
            ondelete="CASCADE",
        ),
        db.CheckConstraint("display_order >= 0"),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, nullable=False)
    passport_id = db.Column(db.Integer, nullable=False, index=True)
    airfield_id = db.Column(db.Integer, nullable=False, index=True)
    display_order = db.Column(db.Integer, nullable=False, default=0)
    note = db.Column(db.Text, nullable=True)
    public_catalogue = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    classification_overrides = db.Column(
        db.JSON, nullable=False, default=dict, server_default="{}"
    )


class PassportParticipant(db.Model):
    __tablename__ = "passport_participants"
    __table_args__ = (
        db.UniqueConstraint("passport_id", "user_id"),
        db.UniqueConstraint("passport_id", "id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    passport_id = db.Column(
        db.Integer,
        db.ForeignKey("passports.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    blocked = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    share_visits = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    share_history = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    display_name = db.Column(db.String(128), nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    accepted_at = db.Column(db.DateTime(timezone=True), nullable=True)
    # Internet publication is distinct from sharing inside the group.
    public_shared_at = db.Column(db.DateTime(timezone=True), nullable=True)
    public_frequency_at = db.Column(db.DateTime(timezone=True), nullable=True)
    public_name = db.Column(db.String(128), nullable=True)


class PassportVisit(db.Model):
    __tablename__ = "passport_visits"
    __table_args__ = (
        db.ForeignKeyConstraint(
            ["passport_id", "participant_id"],
            ["passport_participants.passport_id", "passport_participants.id"],
            ondelete="CASCADE",
        ),
        db.ForeignKeyConstraint(
            ["passport_id", "target_id"],
            ["passport_airfields.passport_id", "passport_airfields.id"],
            ondelete="CASCADE",
        ),
        db.CheckConstraint("evidence_kind IN ('manual', 'confirmed_gps')"),
        db.Index("ix_passport_visits_participant_date", "participant_id", "visit_date"),
    )

    id = db.Column(db.Integer, primary_key=True)
    passport_id = db.Column(db.Integer, nullable=False, index=True)
    participant_id = db.Column(db.Integer, nullable=False)
    target_id = db.Column(db.Integer, nullable=False, index=True)
    visit_date = db.Column(db.Date, nullable=False)
    note = db.Column(db.Text, nullable=True)
    flight_id = db.Column(
        db.Integer,
        db.ForeignKey("flights.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    author_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    evidence_kind = db.Column(db.String(32), nullable=False, default="manual")
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class PassportAirfieldComment(db.Model):
    """A deliberately group-visible discussion, independent of annual visits."""

    __tablename__ = "passport_airfield_comments"
    __table_args__ = (
        db.ForeignKeyConstraint(
            ["tenant_id", "series_id"],
            ["passport_series.tenant_id", "passport_series.id"],
            ondelete="CASCADE",
        ),
        db.ForeignKeyConstraint(
            ["tenant_id", "airfield_id"],
            [
                "passport_airfield_identities.tenant_id",
                "passport_airfield_identities.id",
            ],
            ondelete="CASCADE",
        ),
        db.CheckConstraint("category IN ('airfield', 'nearby', 'question')"),
        db.CheckConstraint("length(body) BETWEEN 1 AND 8000"),
        db.Index(
            "ix_passport_comments_group_field_created",
            "series_id",
            "airfield_id",
            "created_at",
            "id",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, nullable=False)
    series_id = db.Column(db.Integer, nullable=False)
    airfield_id = db.Column(db.Integer, nullable=False)
    author_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Retain the explicitly shared group alias if the member subsequently leaves.
    author_display_name = db.Column(db.String(128), nullable=False)
    category = db.Column(db.String(16), nullable=False)
    body = db.Column(db.Text, nullable=False)
    experience_date = db.Column(db.Date, nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    edited_at = db.Column(db.DateTime(timezone=True), nullable=True)


class PassportVoucherAllocation(db.Model):
    """One personal entitlement or explicitly shared pool for a target."""

    __tablename__ = "passport_voucher_allocations"
    __table_args__ = (
        db.UniqueConstraint("passport_id", "id"),
        db.UniqueConstraint("passport_id", "target_id", "personal_user_id"),
        db.ForeignKeyConstraint(
            ["passport_id", "target_id"],
            ["passport_airfields.passport_id", "passport_airfields.id"],
            ondelete="CASCADE",
        ),
        db.CheckConstraint("quantity BETWEEN 0 AND 100000"),
        db.CheckConstraint(
            "valid_from IS NULL OR valid_until IS NULL OR valid_from <= valid_until"
        ),
        db.Index(
            "uq_passport_voucher_shared",
            "passport_id",
            "target_id",
            unique=True,
            postgresql_where=db.text("personal_user_id IS NULL"),
            sqlite_where=db.text("personal_user_id IS NULL"),
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    passport_id = db.Column(
        db.Integer,
        db.ForeignKey("passports.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    target_id = db.Column(db.Integer, nullable=False, index=True)
    personal_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    quantity = db.Column(db.Integer, nullable=False)
    valid_from = db.Column(db.Date, nullable=True)
    valid_until = db.Column(db.Date, nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class PassportVoucherRedemption(db.Model):
    """Explicit use, independent of stamps. Corrections void rather than erase."""

    __tablename__ = "passport_voucher_redemptions"
    # Let identity SET NULL actions run before validating composite scope.
    __table_args__ = (
        db.UniqueConstraint("passport_id", "id"),
        db.ForeignKeyConstraint(
            ["passport_id", "replaces_id"],
            [
                "passport_voucher_redemptions.passport_id",
                "passport_voucher_redemptions.id",
            ],
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        db.ForeignKeyConstraint(
            ["passport_id", "allocation_id"],
            [
                "passport_voucher_allocations.passport_id",
                "passport_voucher_allocations.id",
            ],
            ondelete="CASCADE",
        ),
        db.ForeignKeyConstraint(
            ["passport_id", "participant_id"],
            ["passport_participants.passport_id", "passport_participants.id"],
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        db.CheckConstraint("quantity BETWEEN 1 AND 100000"),
        db.CheckConstraint("saving_amount IS NULL OR saving_amount >= 0"),
        db.CheckConstraint("(saving_amount IS NULL) = (currency IS NULL)"),
    )

    id = db.Column(db.Integer, primary_key=True)
    passport_id = db.Column(db.Integer, nullable=False, index=True)
    allocation_id = db.Column(db.Integer, nullable=False, index=True)
    # Preserve consumed shared vouchers when a participant/account is removed.
    participant_id = db.Column(
        db.Integer,
        db.ForeignKey("passport_participants.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    redemption_date = db.Column(db.Date, nullable=False)
    quantity = db.Column(db.Integer, nullable=False)
    flight_id = db.Column(
        db.Integer,
        db.ForeignKey("flights.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    saving_amount = db.Column(db.Numeric(12, 2), nullable=True)
    currency = db.Column(db.String(3), nullable=True)
    note = db.Column(db.Text, nullable=True)
    request_key = db.Column(db.String(32), nullable=False, unique=True)
    replaces_id = db.Column(
        db.Integer,
        db.ForeignKey("passport_voucher_redemptions.id", ondelete="SET NULL"),
        nullable=True,
        unique=True,
    )
    voided_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class PassportArrivalExclusion(db.Model):
    __tablename__ = "passport_arrival_exclusions"
    __table_args__ = (db.UniqueConstraint("participant_id", "flight_id"),)

    id = db.Column(db.Integer, primary_key=True)
    participant_id = db.Column(
        db.Integer,
        db.ForeignKey("passport_participants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    flight_id = db.Column(
        db.Integer,
        db.ForeignKey("flights.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )


class PassportGpsStopDismissal(db.Model):
    """A GPS stop suggestion the pilot said was not a stop: that flight is no
    longer suggested at that airfield to that user, in any passport."""

    __tablename__ = "passport_gps_stop_dismissals"
    __table_args__ = (db.UniqueConstraint("user_id", "airfield_id", "flight_id"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    airfield_id = db.Column(
        db.Integer,
        db.ForeignKey("passport_airfield_identities.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    flight_id = db.Column(
        db.Integer,
        db.ForeignKey("flights.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )


class PassportStampPhoto(db.Model):
    """Attached to participant/target, never to whichever flight earns a stamp."""

    __tablename__ = "passport_stamp_photos"
    __table_args__ = (
        db.UniqueConstraint("participant_id", "target_id"),
        db.ForeignKeyConstraint(
            ["passport_id", "participant_id"],
            ["passport_participants.passport_id", "passport_participants.id"],
            ondelete="CASCADE",
        ),
        db.ForeignKeyConstraint(
            ["passport_id", "target_id"],
            ["passport_airfields.passport_id", "passport_airfields.id"],
            ondelete="CASCADE",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    passport_id = db.Column(db.Integer, nullable=False, index=True)
    participant_id = db.Column(db.Integer, nullable=False, index=True)
    target_id = db.Column(db.Integer, nullable=False, index=True)
    uploader_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    filename = db.Column(db.String(128), nullable=False, unique=True)
    public_consent = db.Column(db.Boolean, nullable=False, default=False)
    # Explicitly shown to this edition's group; counts only while newer than
    # the uploader's current acceptance, so a rejoin never revives it.
    group_shared_at = db.Column(db.DateTime(timezone=True), nullable=True)
    public_shared_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class PlaceCollection(db.Model):
    """An independently shared set of destinations, separate from fleet roles."""

    __tablename__ = "place_collections"
    __table_args__ = (
        db.UniqueConstraint("tenant_id", "id"),
        db.Index(
            "uq_place_personal_collection",
            "tenant_id",
            "created_by_user_id",
            unique=True,
            postgresql_where=db.text("is_personal"),
            sqlite_where=db.text("is_personal = 1"),
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = db.Column(db.String(128), nullable=False)
    created_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    is_personal = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class PlaceCollectionMember(db.Model):
    __tablename__ = "place_collection_members"
    __table_args__ = (
        db.ForeignKeyConstraint(
            ["tenant_id", "collection_id"],
            ["place_collections.tenant_id", "place_collections.id"],
            ondelete="CASCADE",
        ),
        db.ForeignKeyConstraint(
            ["user_id", "tenant_id"],
            ["tenant_users.user_id", "tenant_users.tenant_id"],
            ondelete="CASCADE",
        ),
    )
    collection_id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, nullable=False, index=True)
    can_edit = db.Column(
        db.Boolean, nullable=False, default=True, server_default=db.true()
    )
    joined_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class PlaceCollectionInvitation(db.Model):
    """Blind exact-email invitation; joining requires the recipient's own login."""

    __tablename__ = "place_collection_invitations"
    __table_args__ = (
        db.UniqueConstraint("collection_id", "email_digest"),
        db.ForeignKeyConstraint(
            ["tenant_id", "collection_id"],
            ["place_collections.tenant_id", "place_collections.id"],
            ondelete="CASCADE",
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    collection_id = db.Column(db.Integer, nullable=False, index=True)
    tenant_id = db.Column(db.Integer, nullable=False, index=True)
    # Supplied by the sender, never filled from the instance user directory.
    email = db.Column(db.String(255), nullable=False)
    email_digest = db.Column(db.String(64), nullable=False)
    can_edit = db.Column(
        db.Boolean, nullable=False, default=True, server_default=db.true()
    )
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False, index=True)


class PlacePreference(db.Model):
    """Defaults belong to a user within one tenant, never to their global profile."""

    __tablename__ = "place_preferences"
    __table_args__ = (
        db.ForeignKeyConstraint(
            ["user_id", "tenant_id"],
            ["tenant_users.user_id", "tenant_users.tenant_id"],
            ondelete="CASCADE",
        ),
    )
    user_id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, primary_key=True)
    default_collection_id = db.Column(
        db.Integer,
        db.ForeignKey("place_collections.id", ondelete="SET NULL"),
        nullable=True,
    )


class Place(db.Model):
    __tablename__ = "places"
    __table_args__ = (
        db.UniqueConstraint("collection_id", "id"),
        db.CheckConstraint("latitude BETWEEN -90 AND 90", name="ck_place_latitude"),
        db.CheckConstraint("longitude BETWEEN -180 AND 180", name="ck_place_longitude"),
        db.CheckConstraint(
            "(latitude IS NULL AND longitude IS NULL) OR (latitude IS NOT NULL AND longitude IS NOT NULL)",
            name="ck_place_coordinate_pair",
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    collection_id = db.Column(
        db.Integer,
        db.ForeignKey("place_collections.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    owner_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    title = db.Column(db.String(200), nullable=True)
    description = db.Column(db.Text, nullable=True)
    latitude = db.Column(db.Float, nullable=True)
    longitude = db.Column(db.Float, nullable=True)
    address = db.Column(db.String(500), nullable=True)
    external_url = db.Column(db.String(2048), nullable=True)
    photo_filename = db.Column(db.String(128), nullable=True, unique=True)
    archived = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    deleted_at = db.Column(db.DateTime(timezone=True), nullable=True, index=True)
    deleted_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    # User edits set this explicitly. Automatic ownership transfers must not
    # change the date attributed to the last human editor.
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class PlaceTag(db.Model):
    __tablename__ = "place_tags"
    __table_args__ = (
        db.UniqueConstraint("collection_id", "id"),
        db.UniqueConstraint("collection_id", "name"),
    )
    id = db.Column(db.Integer, primary_key=True)
    collection_id = db.Column(
        db.Integer,
        db.ForeignKey("place_collections.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = db.Column(db.String(80), nullable=False)


class PlaceTagAssignment(db.Model):
    """Composite references prevent tags leaking across collection boundaries."""

    __tablename__ = "place_tag_assignments"
    __table_args__ = (
        db.ForeignKeyConstraint(
            ["collection_id", "place_id"],
            ["places.collection_id", "places.id"],
            ondelete="CASCADE",
        ),
        db.ForeignKeyConstraint(
            ["collection_id", "tag_id"],
            ["place_tags.collection_id", "place_tags.id"],
            ondelete="CASCADE",
        ),
    )
    place_id = db.Column(db.Integer, primary_key=True)
    tag_id = db.Column(db.Integer, primary_key=True)
    collection_id = db.Column(db.Integer, nullable=False)


class PlaceAirfield(db.Model):
    """A collection's explicit route to a place, sharing only chosen metadata."""

    __tablename__ = "place_airfields"
    __table_args__ = (
        db.ForeignKeyConstraint(
            ["tenant_id", "collection_id"],
            ["place_collections.tenant_id", "place_collections.id"],
            ondelete="CASCADE",
        ),
        db.ForeignKeyConstraint(
            ["collection_id", "place_id"],
            ["places.collection_id", "places.id"],
            ondelete="CASCADE",
            onupdate="CASCADE",
        ),
        db.ForeignKeyConstraint(
            ["tenant_id", "airfield_id"],
            [
                "passport_airfield_identities.tenant_id",
                "passport_airfield_identities.id",
            ],
            ondelete="CASCADE",
        ),
    )
    place_id = db.Column(db.Integer, primary_key=True)
    airfield_id = db.Column(db.Integer, primary_key=True, index=True)
    tenant_id = db.Column(db.Integer, nullable=False, index=True)
    collection_id = db.Column(db.Integer, nullable=False, index=True)
    note = db.Column(db.String(2000), nullable=True)
    preferred = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    # Public-source links must not later reveal private passport corrections.
    public_catalogue = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )


class PlaceVisit(db.Model):
    """An explicit personal visit; losing a membership does not erase history."""

    __tablename__ = "place_visits"
    id = db.Column(db.Integer, primary_key=True)
    place_id = db.Column(
        db.Integer,
        db.ForeignKey("places.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    visit_date = db.Column(db.Date, nullable=False)
    flight_id = db.Column(
        db.Integer,
        db.ForeignKey("flights.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    note = db.Column(db.Text, nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class PlaceVisitDismissal(db.Model):
    """A "record a visit?" suggestion after a flight that its pilot dismissed:
    each flight and place is suggested once (Phase 42e)."""

    __tablename__ = "place_visit_dismissals"
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    flight_id = db.Column(
        db.Integer, db.ForeignKey("flights.id", ondelete="CASCADE"), primary_key=True
    )
    place_id = db.Column(
        db.Integer, db.ForeignKey("places.id", ondelete="CASCADE"), primary_key=True
    )
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


# ---------------------------------------------------------------------------
# Numbers too large, and text too long, for their column
# ---------------------------------------------------------------------------
# PostgreSQL refuses a number beyond its column's range ("numeric field
# overflow", "integer out of range") and a text longer than its column
# ("value too long for type character varying(n)"), and the request ends in
# a server error; SQLite stores either anyway. Refusing them before the
# flush gives every form the same outcome on both: the change is not saved
# and the user is told why (the DoesNotFitColumn handler in init.py).

_INTEGER_LIMITS: dict[type, int] = {
    SmallInteger: 2**15 - 1,
    BigInteger: 2**63 - 1,
}
_INTEGER_LIMIT = 2**31 - 1


class DoesNotFitColumn(Exception):
    """A value does not fit the column it is being saved to."""

    problem = "does not fit"

    def __init__(self, column: Column[Any]) -> None:
        self.column = column
        super().__init__(f"{column.table.name}.{column.name} {self.problem}")


class NumberTooLarge(DoesNotFitColumn):
    problem = "is too large"


class TextTooLong(DoesNotFitColumn):
    problem = "is too long"


def fits_column(column: Column[Any], value: Any) -> bool:
    """Whether *value* can be stored in *column* (numbers and text only;
    anything else is left to the column type)."""
    col_type = column.type
    if isinstance(value, str):
        length = col_type.length if isinstance(col_type, String) else None
        return length is None or len(value) <= length
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        return True
    if isinstance(col_type, Integer):
        limit = _INTEGER_LIMITS.get(type(col_type), _INTEGER_LIMIT)
        return -limit - 1 <= value <= limit
    if isinstance(col_type, Float) or not isinstance(col_type, Numeric):
        return True
    if col_type.precision is None:
        return True
    number = Decimal(str(value)) if isinstance(value, float) else Decimal(value)
    if not number.is_finite():
        return False
    scale = col_type.scale or 0
    limit = Decimal(10) ** (col_type.precision - scale)
    if abs(number) >= limit:  # before rounding: a huge one cannot be quantized
        return False
    # The database rounds to the column's scale: 999.95 in NUMERIC(4, 1)
    # becomes 1000.0, which no longer fits.
    rounded = number.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)
    return abs(rounded) < limit


@event.listens_for(Session, "before_flush")
def _refuse_values_too_large(session: Session, _context: Any, _instances: Any) -> None:
    for obj in (*session.new, *session.dirty):
        state = inspect(obj)
        loaded = state.dict  # only what is loaded: never triggers a query
        for attr in state.mapper.column_attrs:
            if attr.key not in loaded:
                continue
            for column in attr.columns:
                value = loaded[attr.key]
                if isinstance(column, Column) and not fits_column(column, value):
                    raise (TextTooLong if isinstance(value, str) else NumberTooLarge)(
                        column
                    )


@event.listens_for(TenantUser, "after_update")
def _revoke_changed_account_scope(
    _mapper: Any, connection: Any, membership: TenantUser
) -> None:
    history = inspect(membership).attrs.access_scope.history
    if not history.has_changes():
        return
    # Adding a personal logbook only widens a Personal account to its own
    # entries; every other scope change signs the account out everywhere.
    if list(history.deleted) == ["personal"] and list(history.added) == ["logbook"]:
        return
    connection.execute(
        update(User)
        .where(User.id == membership.user_id)
        .values(auth_version=secrets.token_hex(16))
    )


# ── Logbook photos: pending updates from photographed paper logbooks ─────────


class LogbookPhotoUpdateStatus:
    """A pending update is a draft until its flights are saved or it is discarded."""

    PENDING = "pending"  # photos stored, not reviewed yet
    SAVED = "saved"


class LogbookPhotoUpdate(db.Model):
    """Photos of the latest paper-logbook pages (airframe and/or pilot),
    taken e.g. at the airfield and reviewed later, on any device (#694)."""

    __tablename__ = "logbook_photo_updates"
    __table_args__ = (
        db.Index(
            "ix_logbook_photo_updates_tenant_user", "tenant_id", "created_by_user_id"
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    created_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # The aircraft whose airframe logbook was photographed (None: pilot log only).
    aircraft_id = db.Column(
        db.Integer, db.ForeignKey("aircraft.id", ondelete="SET NULL"), nullable=True
    )
    status = db.Column(
        db.String(16), nullable=False, default=LogbookPhotoUpdateStatus.PENDING
    )
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    # Reading by the logbook reader (#695): None when it isn't enabled;
    # "queued", then "done" (rows proposed) or "failed" (reading_error).
    # When its flights were saved: its photos' originals go to the trash
    # some months later (#890, services.logbook_photo_retention).
    saved_at = db.Column(db.DateTime(timezone=True), nullable=True)
    reading_status = db.Column(db.String(16), nullable=True)
    reading_error = db.Column(db.String(32), nullable=True)
    reading_result = db.Column(db.Text, nullable=True)  # JSON list of rows

    aircraft = db.relationship("Aircraft")
    photos = db.relationship(
        "LogbookPhoto",
        backref="update",
        cascade="all, delete-orphan",
        order_by="LogbookPhoto.id",
    )


class LogbookPhoto(db.Model):
    """One photo of an update: a logbook ("airframe"/"pilot") and a slot
    ("left"/"right") of a spread. A lone "left" photo holds the whole spread."""

    __tablename__ = "logbook_photos"

    id = db.Column(db.Integer, primary_key=True)
    update_id = db.Column(
        db.Integer,
        db.ForeignKey("logbook_photo_updates.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    book = db.Column(db.String(8), nullable=False)  # "airframe" | "pilot"
    slot = db.Column(db.String(8), nullable=False)  # "left" | "right"
    # Which spread of the logbook, in reading order (#725): each continues
    # where the previous one ends.
    spread = db.Column(db.Integer, nullable=False, default=1, server_default="1")
    filename = db.Column(db.String(64), nullable=False)
    # The page as the logbook reader straightened it (cropped, perspective
    # corrected, upright), kept for the logbook archive (#690); None until
    # it is read, or when the reader couldn't straighten it.
    page_filename = db.Column(db.String(64), nullable=True)
    # Where the user placed the corners of each page on the photo (#888),
    # when the reader couldn't find them: [[[x, y] * 4] per page], as
    # fractions of the photo's width and height (a lone photo of a spread
    # holds both pages, left first). None: the reader finds the pages.
    corners = db.Column(db.JSON, nullable=True)
    # The original photo, once its page was straightened and its update
    # saved some months ago, goes to the trash (#890): its path there
    # (relative to UPLOAD_FOLDER) until it is purged a month later, and when.
    # `filename` then no longer exists; the straightened page stays.
    original_trash = db.Column(db.String(160), nullable=True)
    original_trashed_at = db.Column(db.DateTime(timezone=True), nullable=True)
