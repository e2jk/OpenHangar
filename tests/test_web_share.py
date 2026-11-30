"""Share buttons through the device's share sheet (#654): what each page
offers to share (the script shows them only where sharing is supported)."""

import re
from datetime import date

from models import Flight, GpsTrack, db  # pyright: ignore[reportMissingImports]

from tests.test_gps_import import (  # pyright: ignore[reportMissingImports]
    _login,
    _make_user_and_aircraft,
)


def _share(html):
    """The share buttons on a page, as {attribute: value} dicts."""
    return [
        dict(re.findall(r'data-share-([a-z-]+)="([^"]*)"', tag))
        for tag in re.findall(r"<button[^>]*data-oh-share[^>]*>", html)
    ]


def test_a_flight_and_its_track(app, client):
    uid, _tid, ac = _make_user_and_aircraft(app)
    with app.app_context():
        track = GpsTrack(
            source_files=None,
            geojson='{"type": "LineString", "coordinates": [[4, 51], [4.1, 51.1]]}',
        )
        db.session.add(track)
        db.session.flush()
        with_track = Flight(
            aircraft_id=ac,
            date=date(2026, 11, 13),
            departure_icao="EBAW",
            arrival_icao="EBNM",
            flight_time=0.6,
            gps_track_id=track.id,
            pic_user_id=uid,
        )
        without = Flight(aircraft_id=ac, date=date(2026, 11, 14), pic_user_id=uid)
        db.session.add_all([with_track, without])
        db.session.commit()
        ids = with_track.id, without.id
    _login(client, uid)
    [btn] = _share(
        client.get(f"/aircraft/{ac}/flights/{ids[0]}").get_data(as_text=True)
    )
    assert btn["text"] == "OO-GPS · 2026-11-13 · EBAW→EBNM · 0.6 h"
    assert btn["url"].startswith("http") and f"/flights/{ids[0]}" in btn["url"]
    assert btn["file"].endswith(f"/flights/{ids[0]}/track/image.png")
    [btn] = _share(
        client.get(f"/aircraft/{ac}/flights/{ids[1]}").get_data(as_text=True)
    )
    assert "file" not in btn and btn["text"] == "OO-GPS · 2026-11-14 · →"


def test_an_aircraft(app, client):
    uid, _tid, ac = _make_user_and_aircraft(app)
    _login(client, uid)
    [btn] = _share(client.get(f"/aircraft/{ac}").get_data(as_text=True))
    assert btn["title"] == "OO-GPS" and btn["text"] == "OO-GPS — Cessna 172"


def test_tracks_pages_share_their_animation_only_with_tracks(app, client):
    uid, _tid, ac = _make_user_and_aircraft(app)
    _login(client, uid)
    assert _share(client.get(f"/aircraft/{ac}/tracks").get_data(as_text=True)) == []
    assert _share(client.get("/pilot/tracks").get_data(as_text=True)) == []
    with app.app_context():
        track = GpsTrack(
            source_files=None,
            geojson='{"type": "LineString", "coordinates": [[4, 51], [4.1, 51.1]]}',
        )
        db.session.add(track)
        db.session.flush()
        db.session.add(
            Flight(
                aircraft_id=ac,
                date=date(2026, 11, 13),
                gps_track_id=track.id,
                pic_user_id=uid,
            )
        )
        db.session.commit()
    [btn] = _share(client.get(f"/aircraft/{ac}/tracks").get_data(as_text=True))
    assert (
        btn["file"].endswith("/tracks/animation.gif")
        and btn["file-name"] == "tracks.gif"
    )
    [btn] = _share(client.get("/pilot/tracks").get_data(as_text=True))
    assert btn["file"] == "/pilot/tracks/animation.gif"
