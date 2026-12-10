"""
Tests for Phase 35 — Progressive Web App (PWA).

Covers:
- /manifest.json endpoint (structure, required fields, icons)
- /sw.js endpoint (served with Service-Worker-Allowed header, correct MIME type)
- CSP worker-src includes 'self' for service worker registration
- camera capture attribute on flight form photo inputs
- PWA assets present (icons, offline page, pwa.js, pwa.css)
- base.html contains manifest link, theme-color, pwa.js load
"""

import json
import os
import re
from pathlib import Path
from typing import ClassVar

_STATIC_DIR = Path(__file__).parent.parent / "app" / "static"
_TEMPLATES_DIR = Path(__file__).parent.parent / "app" / "templates"


class TestManifest:
    def test_manifest_returns_200(self, client):
        r = client.get("/manifest.json")
        assert r.status_code == 200

    def test_manifest_content_type_is_json(self, client):
        r = client.get("/manifest.json")
        assert "application/json" in r.content_type

    def test_manifest_has_required_fields(self, client):
        r = client.get("/manifest.json")
        data = json.loads(r.data)
        assert data["name"] == "OpenHangar"
        assert data["short_name"] == "OpenHangar"
        assert data["display"] == "standalone"
        assert data["start_url"] == "/"
        assert "theme_color" in data
        assert "background_color" in data

    def test_manifest_has_icons(self, client):
        r = client.get("/manifest.json")
        data = json.loads(r.data)
        assert "icons" in data
        icons = data["icons"]
        assert len(icons) >= 2
        srcs = [i["src"] for i in icons]
        assert any("icon.svg" in s for s in srcs)
        maskable = [i for i in icons if i.get("purpose") == "maskable"]
        assert maskable, "manifest must include at least one maskable icon"

    def test_manifest_icons_reference_existing_files(self, client):
        r = client.get("/manifest.json")
        data = json.loads(r.data)
        for icon in data["icons"]:
            # src is e.g. /static/icons/icon.svg — strip /static/ prefix
            src = icon["src"]
            assert src.startswith("/static/"), f"Unexpected icon src: {src}"
            path = _STATIC_DIR / src[len("/static/") :]
            assert path.exists(), f"Icon file missing: {src}"

    def test_manifest_has_shortcuts(self, client):
        r = client.get("/manifest.json")
        data = json.loads(r.data)
        assert "shortcuts" in data
        shortcuts = data["shortcuts"]
        assert len(shortcuts) == 3
        for sc in shortcuts:
            assert "name" in sc
            assert "url" in sc
            assert "icons" in sc
            assert len(sc["icons"]) >= 1

    def test_manifest_shortcut_icons_reference_existing_files(self, client):
        r = client.get("/manifest.json")
        data = json.loads(r.data)
        for sc in data["shortcuts"]:
            for icon in sc["icons"]:
                src = icon["src"]
                assert src.startswith("/static/"), (
                    f"Unexpected shortcut icon src: {src}"
                )
                path = _STATIC_DIR / src[len("/static/") :]
                assert path.exists(), f"Shortcut icon file missing: {src}"


class TestServiceWorker:
    def test_sw_js_returns_200(self, client):
        r = client.get("/sw.js")
        assert r.status_code == 200

    def test_sw_js_content_type(self, client):
        r = client.get("/sw.js")
        assert "javascript" in r.content_type

    def test_sw_js_has_service_worker_allowed_header(self, client):
        r = client.get("/sw.js")
        assert r.headers.get("Service-Worker-Allowed") == "/"

    def test_sw_js_contains_cache_install(self, client):
        r = client.get("/sw.js")
        body = r.data.decode()
        assert "install" in body
        assert "caches" in body

    def test_sw_js_cache_version_substituted(self, client):
        r = client.get("/sw.js")
        body = r.data.decode()
        assert "__SW_CACHE_VERSION__" not in body
        assert "openhangar-" in body

    def test_sw_js_dev_cache_version_follows_static_files(
        self, client, monkeypatch, tmp_path
    ):
        # Stable between fetches (no reinstall at each update check), new
        # once a static file changes (no stale script after an edit).
        import init

        monkeypatch.delenv("OPENHANGAR_VERSION", raising=False)
        mtime = {"value": 1}
        monkeypatch.setattr(init, "_newest_static_mtime", lambda _f: mtime["value"])
        body1 = client.get("/sw.js").data.decode()
        assert body1 == client.get("/sw.js").data.decode()
        mtime["value"] = 2
        assert client.get("/sw.js").data.decode() != body1

        (tmp_path / "vendor").mkdir()
        (tmp_path / "a.js").write_text("1")
        (tmp_path / "vendor" / "b.js").write_text("1")
        os.utime(tmp_path / "a.js", (1000, 1000))
        os.utime(tmp_path / "vendor" / "b.js", (5000, 5000))
        monkeypatch.undo()
        assert init._newest_static_mtime(str(tmp_path)) == 1_000_000

    def test_sw_js_file_exists(self):
        assert (_STATIC_DIR / "js" / "sw.js").exists()

    def test_sw_js_swr_covers_expected_routes(self, client):
        # Regression guard: stale-while-revalidate must cover every nav page
        # confirmed to have no CSRF-bearing forms (or, for the pilot pages,
        # protected by WTF_CSRF_TIME_LIMIT=None) so they feel instant.
        r = client.get("/sw.js")
        body = r.data.decode()
        for route in (
            "/aircraft/",
            "/pilot/logbook",
            "/maintenance",
            "/pilot/tracks",
            "/pilot/profile",
            "/pilot/minimums",
        ):
            assert f"'{route}'" in body, f"{route} missing from SWR_ROUTES"

    def test_sw_js_swr_not_gated_on_navigate_mode(self, client):
        # Regression guard: hx-boost never issues a mode:'navigate' request
        # (that mode is reserved for real browser navigations), so gating
        # the SWR branch on it silently disabled caching for every boosted
        # nav-bar click. Route allowlisting (_isSWRRoute) must be the only
        # guard on that branch.
        r = client.get("/sw.js")
        body = r.data.decode()
        assert "_isSWRRoute(url)) return _privateNavigation(request, event)" in body
        assert "req.mode === 'navigate' && _isSWRRoute(url)" not in body

    def test_sw_js_marks_saved_pages_outdated_after_a_save(self, client):
        # Regression guard: the worker itself notices every successful write
        # and marks the saved pages outdated (next visit from the server)
        # instead of deleting them, which also dropped the offline copies.
        r = client.get("/sw.js")
        body = r.data.decode()
        assert "_save(request, event)" in body
        assert "_markChanged(startedAt)" in body
        assert "OH_INVALIDATE_NAV_CACHE" not in body

    def test_sw_js_handles_nav_cache_refresh_message(self, client):
        # Regression guard: the periodic freshness sweep (pwa.js) must
        # refresh cached SWR entries in place (fetch + cache.put), not
        # delete them — deleting would make the *next* navigation to any
        # cached route pay a network wait instead of staying instant.
        r = client.get("/sw.js")
        body = r.data.decode()
        assert "OH_REFRESH_NAV_CACHE') return _refreshSaved(null, null, 0)" in body
        assert "OH_REFRESH_MAIN') return _refreshSaved(_isMainPage" in body


class TestPwaJsRefreshOnResume:
    def test_pwa_js_asks_for_main_pages_refresh_when_opened_or_resumed(self):
        content = (_STATIC_DIR / "js" / "pwa.js").read_text()
        assert "OH_REFRESH_MAIN" in content
        assert "_refreshMainPages();" in content
        assert "visibilitychange" in content
        assert "OH_INVALIDATE_NAV_CACHE" not in content


class TestBannerPoll:
    """pwa.js polls /api/banners so a stale-cached or long-idle page still
    picks up the EE-09/EE-10 banners — see pwa.js's banner-poll comment."""

    def test_pwa_js_polls_banners_endpoint(self):
        content = (_STATIC_DIR / "js" / "pwa.js").read_text()
        assert "/api/banners" in content
        assert "visibilitychange" in content
        assert "setInterval(_pollBanners" in content

    def test_pwa_js_triggers_periodic_nav_cache_refresh(self):
        content = (_STATIC_DIR / "js" / "pwa.js").read_text()
        assert "OH_REFRESH_NAV_CACHE" in content
        assert "_NAV_CACHE_REFRESH_MS" in content

    def test_pwa_js_dedupes_banner_against_ssr_render(self):
        # Regression guard: without this check, the very first page load
        # would show the SSR-rendered banner AND an identical client-side
        # one injected by the immediate on-load poll.
        content = (_STATIC_DIR / "js" / "pwa.js").read_text()
        assert "getElementById('aviation-day-banner')" in content

    def test_pwa_js_skips_poll_when_logged_out(self):
        # Regression guard: the poll used to fire unconditionally, including
        # on pages with no session (e.g. /login, the setup wizard) — /api/
        # banners' 401 there is logged as a browser console error regardless
        # of how the JS handles the response, which broke the e2e setup-flow
        # tests' "zero console errors" assertion.
        content = (_STATIC_DIR / "js" / "pwa.js").read_text()
        assert "getElementById('oh-logout-link')" in content
        assert "getElementById('anniversary-banner')" in content


class TestRootCaching:
    # / renders different content depending on auth state (landing vs.
    # dashboard) on the same URL — these guard the two edges that make it
    # safe to cache anyway: a bypass-and-recache signal on login, and an
    # explicit cache-clear on logout.

    def test_sw_js_swr_covers_root(self, client):
        r = client.get("/sw.js")
        body = r.data.decode()
        assert "var SWR_ROUTES = [\n  '/',\n" in body

    def test_sw_js_has_swr_fresh_bypass_for_root(self, client):
        r = client.get("/sw.js")
        body = r.data.decode()
        assert "_swr_fresh" in body
        assert "url.searchParams.delete('_swr_fresh')" in body

    def test_logout_retires_the_whole_private_namespace(self):
        identity_js = (_STATIC_DIR / "js" / "offline_identity.js").read_text()
        worker = (_STATIC_DIR / "js" / "sw.js").read_text()
        assert "oh-logout-link" in identity_js
        assert "OH_CLEAR_PRIVATE" in identity_js
        assert "url.pathname === '/logout'" in worker
        assert "_changeIdentity({ owner: '', session: '' })" in worker

    def test_pwa_js_scrubs_swr_fresh_marker_from_url(self):
        content = (_STATIC_DIR / "js" / "pwa.js").read_text()
        assert "_swr_fresh" in content
        assert "history.replaceState" in content

    def test_login_success_redirects_with_swr_fresh_marker(self, app, client):
        import pw_hash as _pw_hash
        from models import Role, Tenant, TenantUser, User, db

        with app.app_context():
            tenant = Tenant(name="Root Cache Test")
            db.session.add(tenant)
            db.session.flush()
            user = User(
                email="rootcache@test.com",
                password_hash=_pw_hash.hash("TestPassword1!"),
                is_active=True,
            )
            db.session.add(user)
            db.session.flush()
            db.session.add(
                TenantUser(user_id=user.id, tenant_id=tenant.id, role=Role.OWNER)
            )
            db.session.commit()

        r = client.post(
            "/login",
            data={"email": "rootcache@test.com", "password": "TestPassword1!"},
        )
        assert r.status_code == 302
        assert r.headers["Location"].endswith("/?_swr_fresh=1")


class TestCSPWorkerSrc:
    def test_csp_worker_src_includes_self(self, client):
        csp = client.get("/health").headers.get("Content-Security-Policy", "")
        worker_src = (
            csp.split("worker-src")[1].split(";")[0] if "worker-src" in csp else ""
        )
        assert "'self'" in worker_src, (
            "worker-src must include 'self' for SW registration"
        )


class TestPWAAssets:
    def test_icon_svg_exists(self):
        assert (_STATIC_DIR / "icons" / "icon.svg").exists()

    def test_icon_maskable_svg_exists(self):
        assert (_STATIC_DIR / "icons" / "icon-maskable.svg").exists()

    def test_offline_html_exists(self):
        assert (_STATIC_DIR / "pwa" / "offline.html").exists()

    def test_pwa_js_exists(self):
        assert (_STATIC_DIR / "js" / "pwa.js").exists()

    def test_pwa_css_exists(self):
        assert (_STATIC_DIR / "css" / "pwa.css").exists()

    def test_shortcut_log_flight_icon_exists(self):
        assert (_STATIC_DIR / "icons" / "shortcut-log-flight.svg").exists()

    def test_shortcut_aircraft_icon_exists(self):
        assert (_STATIC_DIR / "icons" / "shortcut-aircraft.svg").exists()

    def test_shortcut_documents_icon_exists(self):
        assert (_STATIC_DIR / "icons" / "shortcut-documents.svg").exists()

    def test_offline_html_has_no_inline_style_attr(self):
        content = (_STATIC_DIR / "pwa" / "offline.html").read_text()

        assert not re.search(r'\bstyle\s*=\s*["\']', content), (
            "offline.html must not use style= attributes (CSP: style-src-attr 'none')"
        )

    def test_offline_html_has_no_inline_js(self):
        content = (_STATIC_DIR / "pwa" / "offline.html").read_text()

        assert not re.search(r'\bon\w+\s*=\s*["\']', content), (
            "offline.html must not use JS event handler attributes (blocked by CSP)"
        )


class TestBaseTemplateIntegration:
    def test_base_html_has_manifest_link(self):
        content = (_TEMPLATES_DIR / "base.html").read_text()
        assert 'rel="manifest"' in content
        assert "manifest.json" in content

    def test_base_html_has_theme_color(self):
        content = (_TEMPLATES_DIR / "base.html").read_text()
        assert 'name="theme-color"' in content

    def test_base_html_loads_pwa_js(self):
        content = (_TEMPLATES_DIR / "base.html").read_text()
        assert "pwa.js" in content

    def test_base_html_loads_pwa_css(self):
        content = (_TEMPLATES_DIR / "base.html").read_text()
        assert "pwa.css" in content

    def test_base_html_has_offline_badge(self):
        content = (_TEMPLATES_DIR / "base.html").read_text()
        assert "oh-pwa-offline-badge" in content

    def test_base_html_has_install_bar(self):
        content = (_TEMPLATES_DIR / "base.html").read_text()
        assert "oh-pwa-install-bar" in content

    def test_base_html_prefetches_maintenance_and_pilot_subpages(self):
        content = (_TEMPLATES_DIR / "base.html").read_text()
        assert "maintenance.fleet_overview" in content
        for endpoint in (
            "pilots.pilot_tracks",
            "pilots.profile",
            "pilots.minimums_view",
        ):
            assert endpoint in content

    def test_base_html_prefetches_config_for_owners(self):
        content = (_TEMPLATES_DIR / "base.html").read_text()
        assert "is_owner" in content
        assert "config.index" in content


class TestAircraftAndOtherNavCaching:
    def test_aircraft_detail_prefetches_sibling_tabs(self):
        content = (_TEMPLATES_DIR / "aircraft" / "detail.html").read_text()
        for endpoint in (
            "aircraft.wb_list",
            "aircraft.flight_tracks",
            "documents.list_documents",
            "expenses.list_expenses",
            "expenses.cost_dashboard",
            "snags.list_snags",
            "maintenance.list_triggers",
            "airworthiness.dashboard",
            "reservations.calendar_view",
        ):
            assert endpoint in content

    def test_dashboard_prefetches_fleet_reservations_when_rental_allowed(self):
        content = (_TEMPLATES_DIR / "dashboard.html").read_text()
        assert "reservations.fleet_reservations" in content
        assert "allows_rental" in content

    def test_config_settings_prefetches_users_list(self):
        content = (_TEMPLATES_DIR / "config" / "settings.html").read_text()
        assert "users.list_users" in content

    def test_sw_js_swr_covers_aircraft_tabs_and_extra_hubs(self, client):
        r = client.get("/sw.js")
        body = r.data.decode()
        # The aircraft slot matches a numeric id OR a registration (e.g.
        # OO-GRN) — see AircraftRefConverter (app/utils.py).
        _AC = "[A-Z0-9][A-Z0-9-]*"
        for literal in (
            f"/^\\/aircraft\\/{_AC}$/",
            f"/^\\/aircraft\\/{_AC}\\/wb\\/$/",
            f"/^\\/aircraft\\/{_AC}\\/tracks$/",
            f"/^\\/aircraft\\/{_AC}\\/documents$/",
            f"/^\\/aircraft\\/{_AC}\\/expenses$/",
            f"/^\\/aircraft\\/{_AC}\\/costs$/",
            f"/^\\/aircraft\\/{_AC}\\/snags$/",
            f"/^\\/aircraft\\/{_AC}\\/airworthiness\\/$/",
            f"/^\\/aircraft\\/{_AC}\\/reservations\\/$/",
        ):
            assert literal in body, f"{literal} missing from sw.js SWR_PATTERNS"
        for route in (
            "/reservations/fleet/",
            "/flights",
            "/config/",
            "/config/users/",
            "/config/notifications/",
            "/config/renters/",
            "/config/tenants",
        ):
            assert f"'{route}'" in body, f"{route} missing from sw.js SWR_ROUTES"
        assert f"/^\\/aircraft\\/{_AC}\\/maintenance$/" in body, (
            "aircraft maintenance tab missing from sw.js SWR_PATTERNS"
        )


class TestFlightFormCameraCapture:
    def test_photo_inputs_have_capture_attribute(self):
        content = (_TEMPLATES_DIR / "flights" / "flight_form.html").read_text()
        assert 'name="flight_counter_photo"' in content
        assert 'name="engine_counter_photo"' in content
        assert 'name="fuel_photo"' in content
        # Verify capture= attribute is present near photo inputs
        photo_inputs = re.findall(
            r"<input[^>]+(?:flight_counter_photo|engine_counter_photo|fuel_photo)[^>]*>",
            content,
        )
        assert len(photo_inputs) == 5, (
            f"Expected 5 photo inputs, found {len(photo_inputs)}"
        )
        for inp in photo_inputs:
            assert 'capture="environment"' in inp, (
                f"Photo input missing capture attribute: {inp[:120]}"
            )


class TestShareTargetEdgeCases:
    """Cover edge-case branches in pwa/routes.py not reached by main share tests."""

    def _setup_admin(self, app):
        import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
        from models import Aircraft, Role, Tenant, TenantUser, User, db

        with app.app_context():
            t = Tenant(name="ST-Test")
            db.session.add(t)
            db.session.flush()
            u = User(
                email="st_admin@test.com",
                password_hash=_pw_hash.hash("x"),
                is_active=True,
            )
            db.session.add(u)
            db.session.flush()
            db.session.add(TenantUser(tenant_id=t.id, user_id=u.id, role=Role.ADMIN))
            ac = Aircraft(tenant_id=t.id, registration="OO-ST1", make="T", model="M")
            db.session.add(ac)
            db.session.commit()
            return u.id, t.id, ac.id

    def test_get_user_aircraft_returns_empty_for_orphan_user(self, app, client):
        """Line 98: _get_user_aircraft() → [] when user has no TenantUser."""
        from io import BytesIO

        import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
        from models import User, db

        with app.app_context():
            u = User(
                email="orphan_st@test.com",
                is_instance_admin=True,
                password_hash=_pw_hash.hash("x"),
                is_active=True,
            )
            db.session.add(u)
            db.session.commit()
            uid = u.id

        with client.session_transaction() as sess:
            sess["user_id"] = uid

        pdf = BytesIO(b"%PDF-1.4 fake")
        resp = client.post(
            "/pwa/shared",
            data={"files": (pdf, "test.pdf"), "title": ""},
            content_type="multipart/form-data",
        )
        # share_target renders template with _get_user_aircraft() == [] for orphan
        assert resp.status_code == 200

    def test_ensure_tenant_slug_deduplication(self, app):
        """Lines 114-115: slug collision loop increments suffix until unique."""
        from documents.routes import (
            _ensure_tenant_slug,  # pyright: ignore[reportMissingImports]
        )
        from models import Tenant, db

        with app.app_context():
            # Simulate two tenants that would derive the same base slug
            t1 = Tenant(name="Clash Club", slug="clash-club")
            t2 = Tenant(name="Clash Club")
            db.session.add(t1)
            db.session.add(t2)
            db.session.commit()
            slug = _ensure_tenant_slug(t2)

        assert slug != "clash-club"
        assert slug.startswith("clash-club")


class TestSWRRouteCoverage:
    """Every navigable GET page must be classified in sw.js: either cached
    (SWR_ROUTES/SWR_PATTERNS) or deliberately excluded with a reason
    (NOT_CACHED_ROUTES/NOT_CACHED_PATTERNS). A new page that's in neither
    fails here instead of silently going unclassified — see the sw.js
    comment above SWR_ROUTES."""

    # Routes that aren't real navigable pages (JSON/API, images, CSV/binary
    # downloads, redirect-only utility endpoints, the SW/manifest/health
    # infrastructure itself) — out of scope for cache classification.
    _NOT_A_PAGE: ClassVar[set[str]] = {
        "/favicon.ico",
        "/robots.txt",
        "/.well-known/security.txt",
        "/manifest.json",
        "/sw.js",
        "/health",
        "/health/ready",
        "/logout",
        "/config/upgrade-status",
        "/aircraft-type-search",
        "/airport-search",
        "/documents/title-suggestions",
        "/flights/registration-lookup",
        "/set-language/<lang>",
        "/set-theme/<theme>",
        "/aircraft/<aircraft_ref:aircraft_id>/gps-import/prefill-segment/<int:seg_idx>",
        "/aircraft/<aircraft_ref:aircraft_id>/photos/<int:photo_id>/img",
        "/aircraft/<aircraft_ref:aircraft_id>/photos/<int:photo_id>/thumb",
        "/aircraft/<aircraft_ref:aircraft_id>/share/<int:token_id>/qr",
        "/aircraft/<aircraft_ref:aircraft_id>/documents/download-all",
        "/config/gatus-badge/<path:badge_path>",
        # Original GPS file downloads (services.gps_archive).
        "/flights/<int:flight_id>/gps-file/<int:index>",
        "/aircraft/<aircraft_ref:aircraft_id>/gps-logs.zip",
        "/pilot/gps-logs.zip",
    }

    @staticmethod
    def _is_not_a_page(rule: str) -> bool:
        if rule.startswith(("/static/", "/uploads/", "/api/")):
            return True
        if rule.endswith((".gif", ".png", ".csv", ".ico")):
            return True
        return rule in TestSWRRouteCoverage._NOT_A_PAGE

    @staticmethod
    def _concrete_path(rule: str) -> str:
        """Build a representative concrete path from a Flask rule template,
        e.g. '/aircraft/<int:aircraft_id>/edit' -> '/aircraft/1/edit'."""

        def repl(m: "re.Match[str]") -> str:
            segment = m.group(1)
            converter = segment.split(":", 1)[0] if ":" in segment else "string"
            if converter == "int":
                return "1"
            if converter == "aircraft_ref":
                # sw.js's SWR_PATTERNS require upper-case (registrations are
                # always stored upper-case) — "x" alone wouldn't match.
                return "OO-TST"
            return "x"

        return re.sub(r"<([^>]+)>", repl, rule)

    @staticmethod
    def _parse_js_string_array(block: str) -> list[str]:
        return re.findall(r"'([^']*)'", block)

    @staticmethod
    def _parse_js_object_keys(block: str) -> list[str]:
        return re.findall(r"'([^']*)'\s*:", block)

    @staticmethod
    def _parse_js_regexes(block: str) -> list["re.Pattern[str]"]:
        # A bracket expression like [^/]  can contain an unescaped '/' — it
        # must be consumed as one atomic unit before the plain "not a slash"
        # fallback, or extraction stops dead at the '/' inside the brackets.
        # The fallback excludes '\' and '[' (the lead characters of the other
        # two branches) so each position matches exactly one alternative —
        # without that, the ambiguous overlap lets the engine backtrack
        # through exponentially many equivalent splits on unterminated input.
        sources = re.findall(r"/((?:\\.|\[[^\]]*\]|[^/\n\\\[])*)/", block)
        return [re.compile(s.replace("\\/", "/")) for s in sources]

    @classmethod
    def _extract_block(cls, sw_js: str, var_name: str) -> str:
        start = sw_js.index(f"var {var_name} = ")
        end = sw_js.index("\n];", start)
        return sw_js[start:end]

    def test_every_navigable_get_route_is_classified(self, app):
        sw_js = (_STATIC_DIR / "js" / "sw.js").read_text()
        swr_routes = set(
            self._parse_js_string_array(self._extract_block(sw_js, "SWR_ROUTES"))
        )
        swr_patterns = self._parse_js_regexes(
            self._extract_block(sw_js, "SWR_PATTERNS")
        )
        not_cached_routes = set(
            self._parse_js_object_keys(self._extract_block(sw_js, "NOT_CACHED_ROUTES"))
        )
        not_cached_patterns = self._parse_js_regexes(
            self._extract_block(sw_js, "NOT_CACHED_PATTERNS")
        )
        # Sanity: these must not come back empty due to a parsing bug —
        # an empty list would make every route "pass" the checks below
        # vacuously, silently defeating the whole point of this test.
        assert len(swr_routes) >= 10
        assert len(swr_patterns) >= 10
        assert len(not_cached_routes) >= 5
        assert len(not_cached_patterns) >= 10

        unclassified = []
        conflicting = []
        for rule_obj in app.url_map.iter_rules():
            if "GET" not in rule_obj.methods:
                continue
            rule = rule_obj.rule
            if self._is_not_a_page(rule):
                continue
            path = self._concrete_path(rule)
            is_cached = path in swr_routes or any(p.search(path) for p in swr_patterns)
            is_excluded = path in not_cached_routes or any(
                p.search(path) for p in not_cached_patterns
            )
            if is_cached and is_excluded:
                conflicting.append(rule)
            elif not is_cached and not is_excluded:
                unclassified.append(rule)

        assert not conflicting, (
            f"routes matched both cached and excluded: {conflicting}"
        )
        assert not unclassified, (
            "these navigable GET routes aren't classified in sw.js "
            f"(add to SWR_ROUTES/SWR_PATTERNS, NOT_CACHED_ROUTES/"
            f"NOT_CACHED_PATTERNS, or _NOT_A_PAGE if not a real page): "
            f"{unclassified}"
        )


class TestServerErrorIsNotASignOut:
    def test_a_5xx_answer_never_changes_the_login(self):
        # A failed request may lack its identity headers; reading that as a
        # sign-out would retire the saved pages and lock every open tab.
        worker = (_STATIC_DIR / "js" / "sw.js").read_text()
        identity_read = worker.index("var next = { owner: response.headers")
        for guard in (
            "if (response.status >= 500) return response;",
            "if (response.type === 'opaqueredirect') return response;",
            "throw new Error('offline-unverified-response');",
        ):
            assert worker.index(guard) < identity_read


class TestReplacedLoginAnswerIsNotASignOut:
    def test_worker_and_page_leave_the_newer_login_alone(self):
        # A signed-out answer to a request sent with a just-replaced login
        # (password change) used to end the new login: its first page was
        # then refused as a retired account's (a flaky browser test).
        worker = (_STATIC_DIR / "js" / "sw.js").read_text()
        guard = "if (response.headers.get('X-OH-Login-Replaced')) return response;"
        assert guard in worker
        assert worker.index(guard) < worker.index(
            "var next = { owner: response.headers"
        )
        page = (_STATIC_DIR / "js" / "offline_identity.js").read_text()
        check = "if (response.headers.get('X-OH-Login-Replaced')) throw"
        assert page.index(check) < page.index("quarantine();\n        throw")


class TestStaleSignedOutPageIsShown:
    def test_a_stale_answer_without_an_owner_is_passed_through(self):
        # Right after a sign-out, the sign-in page could arrive while the
        # stored identity was still changing: discarded as "retired", it
        # became the offline page and the next account could not sign in.
        worker = (_STATIC_DIR / "js" / "sw.js").read_text()
        network = worker[worker.index("function _network(request)") :]
        network = network[: network.index("\n}\n")]
        assert network.count("if (!next.owner) return response;") == 2
        assert network.count("throw new Error('offline-identity-retired');") == 2


def test_share_sheet_post_needs_no_form_token_but_another_site_is_refused(app, client):
    """The phone's share sheet posts with no CSRF token: that one POST is
    exempt, refused when the browser marks it cross-site, and every other
    form still needs its token."""
    from io import BytesIO

    from models import User, db

    with app.app_context():
        u = User(email="share_csrf@test.com", password_hash="x", is_active=True)
        u.is_instance_admin = True
        db.session.add(u)
        db.session.commit()
        uid = u.id
    with client.session_transaction() as sess:
        sess["user_id"] = uid
    app.config["WTF_CSRF_ENABLED"] = True
    try:

        def share(headers):
            return client.post(
                "/pwa/shared",
                data={"files": (BytesIO(b"%PDF-1.4 x"), "a.pdf"), "title": ""},
                content_type="multipart/form-data",
                headers=headers,
            )

        assert share({"Sec-Fetch-Site": "none"}).status_code == 200
        assert share({"Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert client.post("/pwa/shared/discard").status_code == 400
    finally:
        app.config["WTF_CSRF_ENABLED"] = False
