"""One airfield lookup: the bundled list plus a hangar's own fields (#760).

The bundled list (app/data/airports.csv, loaded by
aircraft.gps_import._load_airports) has the world's airfields; a hangar adds
the ones it isn't in (models.HangarAirfield) — a private strip, a microlight
field. Data checks and GPS airfield naming take the merged lookup, so a
flight to a hangar's field is checked and named like one to a listed field.
"""

from __future__ import annotations

from collections.abc import Iterable

from models import HangarAirfield, TenantUser, db  # pyright: ignore[reportMissingImports]

Airfields = dict[str, tuple[float, float]]


def _catalogue() -> Airfields:
    from aircraft.gps_import import _load_airports  # pyright: ignore[reportMissingImports]

    return _load_airports()


def in_catalogue(code: str) -> bool:
    """Whether *code* is a field of the bundled list (a hangar can't add it)."""
    return code.strip().upper() in _catalogue()


def _merged(tenant_ids: Iterable[int]) -> Airfields:
    ids = sorted(set(tenant_ids))
    catalogue = _catalogue()
    if not ids:
        return catalogue
    rows = db.session.execute(
        db.select(
            HangarAirfield.code, HangarAirfield.latitude, HangarAirfield.longitude
        )
        .where(HangarAirfield.tenant_id.in_(ids))
        .order_by(HangarAirfield.tenant_id, HangarAirfield.code)
    ).all()
    if not rows:
        return catalogue  # the shared cached dict: no copy of ~19,000 fields
    merged = {code: (lat, lon) for code, lat, lon in rows}
    # The list wins: a hangar can't move a listed field.
    merged.update(catalogue)
    return merged


def airfields_for(tenant_id: int | None) -> Airfields:
    """{code: (lat, lon)}: the bundled list plus the hangar's own fields."""
    return _merged([tenant_id] if tenant_id is not None else [])


def user_tenant_ids(user_id: int | None) -> list[int]:
    """The hangars *user_id* belongs to."""
    if user_id is None:
        return []
    return list(
        db.session.scalars(
            db.select(TenantUser.tenant_id).where(TenantUser.user_id == user_id)
        )
    )


def airfields_for_user(user_id: int | None) -> Airfields:
    """The bundled list plus the fields of every hangar the user belongs to:
    a pilot's own logbook spans them (and flights on no hangar aircraft)."""
    return _merged(user_tenant_ids(user_id))


def fields_stamp(tenant_ids: Iterable[int]) -> str:
    """Changes whenever one of these hangars adds, edits or removes a field
    (for the data-check caches' fingerprints)."""
    ids = sorted(set(tenant_ids))
    if not ids:
        return "0|"
    count, last_change = (
        db.session.query(
            db.func.count(HangarAirfield.id), db.func.max(HangarAirfield.updated_at)
        )
        .filter(HangarAirfield.tenant_id.in_(ids))
        .one()
    )
    return f"{count}|{last_change or ''}"
