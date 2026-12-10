"""Smoke test for demo_seed.seed() — runs the real seeding logic end to
end so schema/model drift (e.g. a seed helper still referencing a
relationship a refactor removed) is caught locally by
run-tests-with-coverage.sh, instead of only surfacing in CI's
"Validate Docker image" smoke-test job. _seed_helpers.py/demo_seed.py
are excluded from the coverage requirement (.coveragerc), so nothing
else in the suite calls this function to completion.
"""

from datetime import date

import demo_seed  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    DemoSlot,
    Passport,
    PassportAirfield,
    PassportAirfieldIdentity,
    PassportSeries,
    TenantUser,
    db,
)
from passports import groups


class TestDemoSeedEndToEnd:
    def test_seed_runs_without_error(self, app, monkeypatch):
        monkeypatch.setenv("OPENHANGAR_ENV", "demo")
        # Full seed() creates OPENHANGAR_DEMO_SLOT_COUNT slots (default 20),
        # each with its own fleet + sole-pilot + sole-operator + shared-
        # ownership sub-tenants — one slot already exercises every code
        # path (including the sole-operator fleet seeding that broke), so
        # keep this fast.
        monkeypatch.setenv("OPENHANGAR_DEMO_SLOT_COUNT", "1")
        with app.app_context():
            demo_seed.seed()
            assert DemoSlot.query.count() == 1
            slot = DemoSlot.query.one()
            assert slot.shared_ownership_tenant_id is not None
            assert slot.shared_ownership_user_id is not None

    def test_seed_can_be_run_twice(self, app, monkeypatch):
        """Re-running seed() wipes and recreates every slot, including the
        shared-ownership sub-tenant (3 co-owner users, tracked by tenant id
        rather than a single user id column) — exercises that cleanup path,
        which a single run never reaches."""
        monkeypatch.setenv("OPENHANGAR_ENV", "demo")
        monkeypatch.setenv("OPENHANGAR_DEMO_SLOT_COUNT", "1")
        with app.app_context():
            demo_seed.seed()
            demo_seed.seed()
            assert DemoSlot.query.count() == 1
            # The wipe removes the first run's passports and airfield
            # identities (referenced by aircraft home airfields) with its
            # tenant: only the new slot's four passports remain.
            slot = DemoSlot.query.one()
            assert {p.title for p in Passport.query} == {
                "Belgian airfields",
                "Lande-Gutscheinheft 2025",
                "Lande-Gutscheinheft 2026",
                "Lande-Gutscheinheft 2027",
            }
            belgian = Passport.query.filter_by(title="Belgian airfields").one()
            codes = (
                db.session.query(PassportAirfieldIdentity.ident)
                .join(PassportAirfield)
                .filter(PassportAirfield.passport_id == belgian.id)
            )
            assert {code for (code,) in codes} == {
                "EBAW",
                "EBBR",
                "EBCI",
                "EBKT",
                "EBLG",
                "EBOS",
                "EBST",
                "EBZR",
                "EBGB",
                "EBBT",
                "EBGG",
                "EBIS",
                "EBKH",
                "EBMO",
                "EBNM",
                "EBSG",
                "EBSH",
                "EBSP",
                "EBTX",
                "EBTY",
                "EBZH",
                "EBZW",
                "EBCF",
                "EBTN",
                "EBHN",
                "EBLE",
                "EBDT",
                "EBBZ",
            }
            editions = Passport.query.filter(Passport.series_id.isnot(None)).all()
            assert {edition.edition_label for edition in editions} == {
                "2025",
                "2026",
                "2027",
            }
            series = PassportSeries.query.one()
            shared = groups.shared_progress(series, editions, slot.user_id)
            for edition in editions:
                assert edition.is_group
                stats = groups.edition_stats(
                    shared["own"][edition.id]["rows"],
                    shared["roster"][edition.id],
                    shared["visited_by"][edition.id],
                    slot.user_id,
                )
                assert len(stats["participants"]) == 2
                if edition.edition_label == "2026" and date.today() >= date(
                    2026, 6, 13
                ):
                    assert stats["anyone"] > stats["everyone"] > 0
            # ...and its single passport-only friend, never the first run's.
            friends = TenantUser.query.filter(TenantUser.access_scope == "personal")
            assert [tu.tenant_id for tu in friends] == [slot.tenant_id]
            assert {p.tenant_id for p in Passport.query} == {slot.tenant_id}
            assert {f.tenant_id for f in PassportAirfieldIdentity.query} == {
                slot.tenant_id
            }

    def test_overflow_is_reserved_reused_and_removed_by_refresh(self, app, monkeypatch):
        from datetime import UTC, datetime, timedelta

        monkeypatch.setenv("OPENHANGAR_ENV", "demo")
        monkeypatch.setenv("OPENHANGAR_DEMO_SLOT_COUNT", "1")
        monkeypatch.setenv("OPENHANGAR_DEMO_MAX_SLOTS", "2")
        window = timedelta(minutes=30)
        with app.app_context():
            demo_seed.seed()
            first, pool_exists = demo_seed.reserve_slot(window)
            assert pool_exists and first.id == 1
            added, pool_exists = demo_seed.reserve_slot(window)
            assert pool_exists and added.id == 2
            assert added.tenant_id != first.tenant_id
            assert added.shared_ownership_tenant_id is not None
            assert added.last_activity_at is not None
            assert demo_seed.reserve_slot(window) == (None, True)
            added.last_activity_at = datetime.now(UTC) - timedelta(hours=2)
            db.session.commit()
            reused, pool_exists = demo_seed.reserve_slot(window)
            assert pool_exists and reused.id == added.id
            demo_seed.seed()
            assert [slot.id for slot in DemoSlot.query] == [1]
            assert DemoSlot.query.one().last_activity_at is None

    def test_failed_provisioning_leaves_no_tenants_or_files(self, app, monkeypatch):
        from datetime import timedelta
        from pathlib import Path

        import pytest
        from models import Tenant

        monkeypatch.setenv("OPENHANGAR_ENV", "demo")
        monkeypatch.setenv("OPENHANGAR_DEMO_SLOT_COUNT", "1")
        with app.app_context():
            demo_seed.seed()
            demo_seed.reserve_slot(timedelta(minutes=30))
            upload_path = Path(app.config["UPLOAD_FOLDER"])
            files = sorted(
                path.relative_to(upload_path) for path in upload_path.rglob("*")
            )
            tenant_count = Tenant.query.count()
            build_slot = demo_seed._build_slot

            def fail_after_seed(*args):
                build_slot(*args)
                raise RuntimeError("seed failed")

            monkeypatch.setattr(demo_seed, "_build_slot", fail_after_seed)
            with pytest.raises(RuntimeError, match="seed failed"):
                demo_seed.reserve_slot(timedelta(minutes=30))
            assert DemoSlot.query.count() == 1
            assert Tenant.query.count() == tenant_count
            assert (
                sorted(path.relative_to(upload_path) for path in upload_path.rglob("*"))
                == files
            )
