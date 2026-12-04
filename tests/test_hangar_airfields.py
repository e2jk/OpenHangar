"""A hangar's own airfields (#760): the model, the Configuration → Airfields
page, the merged lookup (services.airfields), and what uses it — data
checks and GPS airfield naming."""

from datetime import UTC, date, datetime, time, timedelta

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
import pytest  # pyright: ignore[reportMissingImports]
from aircraft.gps_import import (  # pyright: ignore[reportMissingImports]
    TrackPoint,
    _load_airports,
    apply_review_cuts,
    detect_segments,
    resolve_icao,
)
from models import (  # pyright: ignore[reportMissingImports]
    DataCheckDismissal,
    Flight,
    GpsTrack,
    HangarAirfield,
    Role,
    Tenant,
    TenantUser,
    User,
    db,
)
from services import airfields as af  # pyright: ignore[reportMissingImports]
from services import data_checks as dc  # pyright: ignore[reportMissingImports]
from sqlalchemy.exc import IntegrityError  # pyright: ignore[reportMissingImports]

from tests.test_data_checks import EBAW, _line, _t
from tests.test_gps_import import (  # pyright: ignore[reportMissingImports]
    _login,
    _make_user_and_aircraft,
)

STRIP = (50.62, 5.05)  # a private strip: no listed field within 5 km
ELSEWHERE = (50.50, 4.50)


def _field(app, tenant_id, code="XSTR", at=STRIP, name="Private strip"):
    with app.app_context():
        field = HangarAirfield(
            tenant_id=tenant_id,
            code=code,
            name=name,
            latitude=at[0],
            longitude=at[1],
        )
        db.session.add(field)
        db.session.commit()
        return field.id


def _member(app, tenant_id, role, email):
    with app.app_context():
        user = User(email=email, password_hash=_pw_hash.hash("pw"), is_active=True)
        db.session.add(user)
        db.session.flush()
        db.session.add(TenantUser(user_id=user.id, tenant_id=tenant_id, role=role))
        db.session.commit()
        return user.id


def _tenant(app, name="Other hangar"):
    with app.app_context():
        tenant = Tenant(name=name)
        db.session.add(tenant)
        db.session.commit()
        return tenant.id


# ── Model ─────────────────────────────────────────────────────────────────────


class TestModel:
    def test_code_unique_per_hangar(self, app):
        _uid, tid, _ac = _make_user_and_aircraft(app)
        _field(app, tid)
        _field(app, _tenant(app), code="XSTR")  # another hangar: fine
        with pytest.raises(IntegrityError):
            _field(app, tid)

    @pytest.mark.parametrize("at", [(90.5, 5.0), (-91.0, 5.0), (50.0, 180.5)])
    def test_position_in_range(self, app, at):
        _uid, tid, _ac = _make_user_and_aircraft(app)
        with pytest.raises(IntegrityError):
            _field(app, tid, at=at)

    def test_gone_with_its_hangar(self, app):
        tid = _tenant(app)
        _field(app, tid)
        with app.app_context():
            db.session.delete(db.session.get(Tenant, tid))
            db.session.commit()
            assert HangarAirfield.query.count() == 0


# ── One lookup ────────────────────────────────────────────────────────────────


class TestLookup:
    def test_catalogue_alone(self, app):
        _uid, tid, _ac = _make_user_and_aircraft(app)
        with app.app_context():
            assert af.airfields_for(None) is _load_airports()
            assert af.airfields_for(tid) is _load_airports()  # no fields yet
            assert af.in_catalogue(" ebaw ") and not af.in_catalogue("XSTR")

    def test_merged_and_the_list_wins(self, app):
        _uid, tid, _ac = _make_user_and_aircraft(app)
        _field(app, tid)
        _field(app, tid, code="EBAW", at=STRIP)  # can't move a listed field
        _field(app, _tenant(app), code="XOTH")
        with app.app_context():
            merged = af.airfields_for(tid)
            assert merged["XSTR"] == STRIP
            assert merged["EBAW"] == _load_airports()["EBAW"]
            assert "XOTH" not in merged
            assert "XSTR" not in _load_airports()  # the cached list untouched

    def test_a_users_hangars(self, app):
        uid, tid, _ac = _make_user_and_aircraft(app)
        other = _tenant(app)
        _field(app, tid)
        _field(app, other, code="XOTH")
        with app.app_context():
            db.session.add(TenantUser(user_id=uid, tenant_id=other, role=Role.PILOT))
            db.session.commit()
            assert sorted(af.user_tenant_ids(uid)) == sorted([tid, other])
            assert af.user_tenant_ids(None) == []
            merged = af.airfields_for_user(uid)
            assert {"XSTR", "XOTH"} <= merged.keys()
            assert af.airfields_for_user(None) is _load_airports()

    def test_stamp_follows_every_change(self, app):
        _uid, tid, _ac = _make_user_and_aircraft(app)
        with app.app_context():
            assert af.fields_stamp([]) == "0|"
            empty = af.fields_stamp([tid])
        fid = _field(app, tid)
        with app.app_context():
            added = af.fields_stamp([tid])
            assert added != empty
            field = db.session.get(HangarAirfield, fid)
            field.updated_at = datetime.now(UTC) + timedelta(minutes=1)
            field.latitude = 50.81
            db.session.commit()
            moved = af.fields_stamp([tid])
            assert moved != added
            db.session.delete(field)
            db.session.commit()
            assert af.fields_stamp([tid]) == empty


# ── Configuration → Airfields ────────────────────────────────────────────────


def _post(client, path, **form):
    data = {"code": "XSTR", "name": "Private strip", "latitude": "50.62"}
    data["longitude"] = "5.05"
    data.update(form)
    return client.post(path, data=data)


class TestPage:
    def test_list_add_edit_delete(self, app, client):
        uid, tid, _ac = _make_user_and_aircraft(app)
        _login(client, uid)
        html = client.get("/config/airfields/").get_data(as_text=True)
        assert "No airfields of this hangar yet." in html
        assert client.get("/config/airfields/add").status_code == 200
        # Lower case, a decimal comma: as typed.
        resp = _post(client, "/config/airfields/add", code=" xstr ", latitude="50,62")
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/config/airfields/")
        with app.app_context():
            field = HangarAirfield.query.one()
            assert (field.code, field.latitude, field.longitude) == (
                "XSTR",
                50.62,
                5.05,
            )
            assert field.tenant_id == tid and field.created_by_user_id == uid
            fid = field.id
        html = client.get("/config/airfields/").get_data(as_text=True)
        assert "XSTR" in html and "50.62000, 5.05000" in html
        assert "Airfields" in client.get("/config/").get_data(as_text=True)
        edit = client.get(f"/config/airfields/{fid}/edit").get_data(as_text=True)
        assert 'value="Private strip"' in edit
        # Same code kept, name and position changed.
        resp = _post(
            client,
            f"/config/airfields/{fid}/edit",
            name="Strip Nord",
            latitude="-33.5",
            longitude="-70.25",
        )
        assert resp.status_code == 302
        with app.app_context():
            field = db.session.get(HangarAirfield, fid)
            assert (field.name, field.latitude, field.longitude) == (
                "Strip Nord",
                -33.5,
                -70.25,
            )
        resp = client.post(f"/config/airfields/{fid}/delete")
        assert resp.status_code == 302
        with app.app_context():
            assert HangarAirfield.query.count() == 0

    @pytest.mark.parametrize(
        ("form", "message"),
        [
            ({"code": "X"}, "The code is 2 to 8 letters or digits."),
            ({"code": "XS-TR"}, "The code is 2 to 8 letters or digits."),
            ({"code": "ABCDEFGHI"}, "The code is 2 to 8 letters or digits."),
            ({"code": "ebaw"}, "EBAW is already in the airfield list"),
            ({"name": "  "}, "Enter the airfield&#39;s name."),
            ({"name": "N" * 129}, "The name is too long."),
            ({"latitude": "91"}, "Enter valid latitude and longitude"),
            ({"longitude": "east"}, "Enter valid latitude and longitude"),
            ({"latitude": "nan"}, "Enter valid latitude and longitude"),
        ],
    )
    def test_refused(self, app, client, form, message):
        uid, _tid, _ac = _make_user_and_aircraft(app)
        _login(client, uid)
        resp = _post(client, "/config/airfields/add", **form)
        assert resp.status_code == 400
        html = resp.get_data(as_text=True)
        assert message in html
        # What was typed is kept.
        typed = form.get("name", "Private strip").strip()
        if typed and len(typed) < 20:
            assert f'value="{typed}"' in html
        with app.app_context():
            assert HangarAirfield.query.count() == 0

    def test_code_already_in_the_hangar(self, app, client):
        uid, tid, _ac = _make_user_and_aircraft(app)
        _field(app, tid)
        other = _field(app, tid, code="XTWO", at=ELSEWHERE)
        _login(client, uid)
        resp = _post(client, "/config/airfields/add")
        assert resp.status_code == 400
        assert "This hangar already has an airfield XSTR." in resp.get_data(
            as_text=True
        )
        resp = _post(client, f"/config/airfields/{other}/edit")
        assert resp.status_code == 400
        with app.app_context():
            assert db.session.get(HangarAirfield, other).code == "XTWO"

    def test_another_hangars_field_is_not_found(self, app, client):
        uid, _tid, _ac = _make_user_and_aircraft(app)
        theirs = _field(app, _tenant(app))
        _login(client, uid)
        assert client.get(f"/config/airfields/{theirs}/edit").status_code == 404
        assert _post(client, f"/config/airfields/{theirs}/edit").status_code == 404
        assert client.post(f"/config/airfields/{theirs}/delete").status_code == 404
        with app.app_context():
            assert db.session.get(HangarAirfield, theirs).code == "XSTR"

    @pytest.mark.parametrize(
        ("role", "allowed"),
        [
            (Role.ADMIN, True),
            (Role.OWNER, True),
            (Role.PILOT, False),
            (Role.MAINTENANCE, False),
            (Role.VIEWER, False),
        ],
    )
    def test_admins_and_owners_only(self, app, client, role, allowed):
        _uid, tid, _ac = _make_user_and_aircraft(app)
        fid = _field(app, tid)
        member = _member(app, tid, role, f"{role.value}@example.com")
        _login(client, member)
        expected = 200 if allowed else 403
        assert client.get("/config/airfields/").status_code == expected
        assert client.get("/config/airfields/add").status_code == expected
        resp = _post(client, "/config/airfields/add", code="XNEW")
        assert (resp.status_code == 302) is allowed
        assert (resp.status_code == 403) is not allowed
        resp = client.post(f"/config/airfields/{fid}/delete")
        assert (resp.status_code == 302) is allowed

    def test_instance_admin_without_a_hangar(self, app, client):
        with app.app_context():
            admin = User(
                email="lone@example.com",
                password_hash=_pw_hash.hash("pw"),
                is_instance_admin=True,
            )
            db.session.add(admin)
            db.session.commit()
            admin_id = admin.id
        _login(client, admin_id)
        assert client.get("/config/airfields/").status_code == 403
        assert client.get("/config/airfields/add").status_code == 403
        assert client.get("/config/airfields/1/edit").status_code == 403
        assert client.post("/config/airfields/1/delete").status_code == 403


# ── Data checks ───────────────────────────────────────────────────────────────


def _tracked(app, ac_id, dep, arr, start, end, day, pic=None):
    with app.app_context():
        t = GpsTrack(
            geojson=_line(start, end),
            block_off_utc=_t(9, 5, day=day),
            block_on_utc=_t(10, 50, day=day),
        )
        db.session.add(t)
        db.session.flush()
        f = Flight(
            aircraft_id=ac_id,
            pic_user_id=pic,
            date=date(2025, 3, day),
            departure_icao=dep,
            arrival_icao=arr,
            departure_time=time(9, 0),
            arrival_time=time(11, 0),
            gps_track_id=t.id,
        )
        db.session.add(f)
        db.session.commit()
        return f.id


def _kinds(findings):
    return sorted((f.flight_id, f.kind) for f in findings)


class TestDataChecks:
    def test_a_hangar_field_is_checked_like_a_listed_one(self, app):
        _uid, tid, ac_id = _make_user_and_aircraft(app)
        first = _tracked(app, ac_id, "EBAW", "XSTR", EBAW, STRIP, 18)
        second = _tracked(app, ac_id, "XSTR", "EBAW", ELSEWHERE, EBAW, 19)
        with app.app_context():
            # Not in the list: only compared with the flight before.
            assert _kinds(dc.aircraft_findings(ac_id)) == [(second, dc.UNLISTED_FIELD)]
            db.session.commit()
        _field(app, tid)
        with app.app_context():
            # The cache sees the new field (no forced run needed): now
            # measured against it, and no longer "not in the list".
            found = dc.aircraft_findings(ac_id)
            assert _kinds(found) == [(second, dc.DEPARTURE)]
            (finding,) = found
            assert finding.logged == "XSTR" and finding.distance_km > 5
            assert dc.find(db.session.get(Flight, second), finding.key) == finding
            assert dc.find(db.session.get(Flight, first), finding.key) is None

    def test_a_field_named_from_the_gps_track(self, app):
        _uid, tid, ac_id = _make_user_and_aircraft(app)
        _field(app, tid)
        fid = _tracked(app, ac_id, "EBAW", "", EBAW, STRIP, 18)
        with app.app_context():
            (finding,) = dc.aircraft_findings(ac_id)
            assert (finding.flight_id, finding.kind) == (fid, dc.ARRIVAL)
            assert finding.suggestion == "XSTR"

    def test_a_pilots_own_checks(self, app, client):
        uid, tid, ac_id = _make_user_and_aircraft(app)
        fid = _tracked(app, ac_id, "XSTR", "EBAW", ELSEWHERE, EBAW, 18, pic=uid)
        standalone = _tracked(app, None, "XSTR", "EBAW", ELSEWHERE, EBAW, 19, pic=uid)
        with app.app_context():
            assert dc.pilot_open_findings(uid) == []
            db.session.commit()
        _field(app, tid)
        with app.app_context():
            found = dc.pilot_open_findings(uid)
            db.session.commit()
            assert _kinds(found) == sorted(
                [(fid, dc.DEPARTURE), (standalone, dc.DEPARTURE)]
            )
            key = found[0].key
            # A standalone flight's own lookup is just the list.
            assert dc.find(db.session.get(Flight, standalone), key) is None
        _login(client, uid)
        resp = client.post(
            f"/pilot/logbook/data-checks/{standalone}/dismiss", data={"key": key}
        )
        assert resp.status_code == 302
        with app.app_context():
            assert DataCheckDismissal.query.filter_by(flight_id=standalone).count() == 1


# ── GPS airfield naming ──────────────────────────────────────────────────────


def _points(at, count=8):
    base = datetime(2024, 6, 1, 10, 0, 0, tzinfo=UTC)
    return [
        TrackPoint(
            lat=at[0],
            lon=at[1],
            alt_m=0.0,
            speed_kt=55.0,
            utc_dt=base + timedelta(minutes=minute),
        )
        for minute in range(count)
    ]


class TestGpsNaming:
    def test_by_default_the_list_only(self):
        (segment,) = detect_segments(_points(STRIP))
        assert segment.departure_icao is None
        assert resolve_icao(*STRIP) is None

    def test_a_hangar_field_is_named_when_passed(self, app):
        _uid, tid, _ac = _make_user_and_aircraft(app)
        _field(app, tid)
        points = _points(STRIP)
        with app.app_context():
            airports = af.airfields_for(tid)
        (segment,) = detect_segments(points, airports=airports)
        assert (segment.departure_icao, segment.arrival_icao) == ("XSTR", "XSTR")
        first, second = apply_review_cuts(
            [segment], [points[4].utc_dt.isoformat()], airports
        )
        assert first.arrival_icao == "XSTR" and second.departure_icao == "XSTR"


class TestGpsImportNamesHangarFields:
    """Both GPS imports name a segment's ends with the hangar's own fields."""

    def _upload(self, client, url):
        import io

        from tests.test_gps_import import _gpx_bytes  # pyright: ignore

        client.post(
            url,
            data={
                "gps_files": (
                    io.BytesIO(_gpx_bytes(name="track", speeds_ms=[0, 20, 20, 0])),
                    "track.gpx",
                )
            },
            content_type="multipart/form-data",
        )

    def test_aircraft_and_logbook_imports(self, app, client):
        from tests.test_gps_import import _session_segments  # pyright: ignore

        uid, tid, ac_id = _make_user_and_aircraft(app)
        # The test recording starts at 51.0 N 4.0 E and ends at 51.3 N 4.3 E.
        _field(app, tid, code="XDEP", at=(51.0, 4.0), name="Start strip")
        _field(app, tid, code="XARR", at=(51.3, 4.3), name="End strip")
        _login(client, uid)
        for url, key, review in (
            (
                f"/aircraft/{ac_id}/gps-import",
                "gps_import",
                "/aircraft/{}/gps-import/review",
            ),
            ("/pilot/gps-import", "pilot_gps_import", "/pilot/gps-import/review"),
        ):
            self._upload(client, url)
            client.get(review.format(ac_id))
            with client.session_transaction() as sess:
                (seg,) = _session_segments(sess, key)
            assert (seg["departure_icao"], seg["arrival_icao"]) == ("XDEP", "XARR")
