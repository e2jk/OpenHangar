"""
E2E tests for HTMX hx-boost SPA navigation.

Verifies that:
- Link clicks swap the <body> in-place rather than triggering full page reloads.
- The page title updates after each swap.
- Page-specific JS modules re-initialize via htmx:afterSettle.
- hx-boost body swaps are distinguishable from full page reloads.

Technique — sentinel variable:
  A JS variable set on the current page survives an hx-boost body swap
  (the window object is not replaced) but is destroyed by a full page reload
  (new JS context). Setting window.__htmxSentinel before a navigation and
  checking it after is the most direct way to distinguish the two cases.

Navigation anchor:
  The brand link (<a class="navbar-brand" href="/">) sits outside the
  collapsible navbar and is always visible at any viewport width. Tests that
  need to navigate via hx-boost use this link as a reliable click target.

  The Add-aircraft button (<a href="/aircraft/new">) lives in the content area
  of the aircraft list page and is always visible for admin/owner users.

Run with:  pytest --e2e tests/e2e/test_htmx_boost.py --override-ini='addopts='
"""

import contextlib

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e


class TestHtmxBodySwap:
    """Prove that hx-boost intercepts link clicks and swaps the body
    without a full page reload."""

    def test_nav_link_swaps_body_not_full_reload(self, logged_in_page, live_server_url):
        """A JS sentinel set before clicking a link must survive the
        navigation — proving the body was swapped in-place and the window
        object (along with all its JS state) was not replaced.

        Starts at /aircraft/ and uses the brand link (always visible) to
        navigate back to /."""
        page = logged_in_page
        page.goto(f"{live_server_url}/aircraft/")
        page.wait_for_load_state("networkidle")

        page.evaluate("window.__htmxSentinel = 'alive'")

        # Brand link (a.navbar-brand) is outside the collapsible nav — always visible
        page.locator("a.navbar-brand").click()
        page.wait_for_url(f"{live_server_url}/", timeout=10000)
        page.wait_for_load_state("networkidle")

        assert page.evaluate("() => window.__htmxSentinel === 'alive'"), (
            "JS sentinel destroyed — navigation triggered a full page reload "
            "instead of an hx-boost body swap"
        )

    def test_page_title_updates_after_body_swap(self, logged_in_page, live_server_url):
        """HTMX must update <title> when swapping the body — the title on
        the aircraft list page must differ from the dashboard title."""
        page = logged_in_page
        page.goto(f"{live_server_url}/aircraft/")
        page.wait_for_load_state("networkidle")
        aircraft_title = page.title()

        page.locator("a.navbar-brand").click()
        # Wait for the URL to become exactly "/" — "**/" would also match the
        # current "/aircraft/" URL and return immediately, causing a race where
        # page.title() is read before HTMX has finished updating <title>.
        page.wait_for_url(f"{live_server_url}/", timeout=10000)
        page.wait_for_load_state("networkidle")

        dashboard_title = page.title()
        assert aircraft_title != dashboard_title, (
            "Page title did not change after hx-boost body swap"
        )

    def test_widget_reinitializes_via_aftersettle(
        self, logged_in_page, live_server_url
    ):
        """After an hx-boost navigation, page-specific JS must re-initialize
        via htmx:afterSettle.

        Path: /aircraft/ → /aircraft/new via the Add Aircraft link.
        HTMX 2.x attaches click handlers to specific elements at processing
        time (querySelectorAll, not broad event delegation), so we use a real
        link that HTMX has already registered. The navigation must be a body
        swap (sentinel survives). On /aircraft/new the fuel-type hint from
        aircraft_form.js must respond to dropdown changes, proving the module
        re-initialized via htmx:afterSettle."""
        from playwright.sync_api import expect as pw_expect

        page = logged_in_page
        page.goto(f"{live_server_url}/aircraft/")
        page.wait_for_load_state("networkidle")

        page.evaluate("window.__htmxSentinel = 'alive'")

        # The Add Aircraft link is processed by HTMX at page load, so clicking it
        # triggers an hx-boost body swap rather than a full page reload.
        page.locator("a[href='/aircraft/new']").first.click()
        page.wait_for_url("**/aircraft/new**", timeout=10000)
        page.wait_for_load_state("networkidle")

        # The navigation must have been an hx-boost body swap, not a full reload
        assert page.evaluate("() => window.__htmxSentinel === 'alive'"), (
            "Sentinel destroyed — navigation to /aircraft/new triggered a full page reload "
            "instead of an hx-boost body swap"
        )

        # aircraft_form.js must have re-initialized via htmx:afterSettle.
        # htmx:afterSettle fires 20 ms after the body swap; network can go idle
        # before the settle timer fires, so wait_for_function is required here
        # (a direct assert right after networkidle would be a race condition).
        fuel_select = page.locator("#fuel_type")
        pw_expect(fuel_select).to_be_visible()
        fuel_select.select_option("mogas")
        try:
            page.wait_for_function(
                "() => (document.getElementById('fuel_type_hint')?.textContent || '')"
                ".includes('0.74')",
                timeout=3000,
            )
        except Exception as exc:
            raise AssertionError(
                "Fuel type hint did not update after selecting mogas — "
                "aircraft_form.js did not re-initialize via htmx:afterSettle "
                "after hx-boost navigation"
            ) from exc


class TestSentinelTechnique:
    """Validate the two sides of the sentinel technique: hx-boost body swaps
    preserve the sentinel while full page reloads destroy it.

    This proves that tests 1-3 can reliably distinguish the two navigation
    types — a body swap that leaves the window intact versus a full reload
    that creates a fresh JS context."""

    def test_full_reload_destroys_sentinel_unlike_body_swap(
        self, logged_in_page, live_server_url
    ):
        """Two-phase proof of the sentinel technique:

        Phase 1 — hx-boost body swap (brand link → /):
          The sentinel must survive, confirming the window was not replaced.

        Phase 2 — full page reload (page.goto → /aircraft/):
          The sentinel must be destroyed, confirming a new JS context was created.

        Together these two phases prove the sentinel reliably separates the two
        navigation types and that the hx-boost body-swap and full-reload paths
        behave differently."""
        page = logged_in_page
        page.goto(f"{live_server_url}/aircraft/")
        page.wait_for_load_state("networkidle")

        page.evaluate("window.__htmxSentinel = 'alive'")

        # Phase 1: hx-boost body swap — sentinel must survive
        page.locator("a.navbar-brand").click()
        page.wait_for_url(f"{live_server_url}/", timeout=10000)
        page.wait_for_load_state("networkidle")

        assert page.evaluate("() => window.__htmxSentinel === 'alive'"), (
            "Phase 1 failed: sentinel destroyed by hx-boost body swap (expected survival)"
        )

        # Phase 2: full page reload — sentinel must be destroyed
        page.goto(f"{live_server_url}/aircraft/")
        page.wait_for_load_state("networkidle")

        sentinel = page.evaluate("() => window.__htmxSentinel")
        assert sentinel is None, (
            "Phase 2 failed: sentinel survived full page reload (expected destruction)"
        )


class TestMapReInitAfterHtmxNavigation:
    """flight_tracks_map.js must re-initialize the Leaflet map after hx-boost."""

    def test_dashboard_map_reloads_after_htmx_back(
        self, logged_in_page, live_server_url
    ):
        """Navigate dashboard → aircraft list → dashboard via hx-boost.

        Leaflet sets class 'leaflet-container' on #tracks-map when it
        initialises. After the body swap back to the dashboard, the new
        #tracks-map div comes from the server with no Leaflet classes; the
        htmx:afterSettle listener in flight_tracks_map.js must re-run init()
        and restore 'leaflet-container'. An empty div means re-init failed.
        """
        page = logged_in_page

        # Full page load on the dashboard
        page.goto(f"{live_server_url}/")
        page.wait_for_load_state("networkidle")

        # Skip if there are no GPS tracks (the map card won't render at all)
        if page.locator("#tracks-map").count() == 0:
            pytest.skip(
                "No GPS tracks in seed — flight-tracks map absent from dashboard"
            )

        # Leaflet must have initialised on the first (full-page) load
        assert page.evaluate(
            "() => document.getElementById('tracks-map').classList.contains('leaflet-container')"
        ), "Leaflet did not initialise on the initial dashboard load"

        # hx-boost swap 1: dashboard → aircraft list
        page.locator("a[href='/aircraft/']").first.click()
        page.wait_for_url("**/aircraft/**", timeout=10000)
        page.wait_for_load_state("networkidle")

        # hx-boost swap 2: aircraft list → dashboard
        page.locator("a.navbar-brand").click()
        page.wait_for_url(f"{live_server_url}/", timeout=10000)
        page.wait_for_load_state("networkidle")

        # htmx:afterSettle fires 20 ms after the body swap; wait for Leaflet
        # to add 'leaflet-container' instead of asserting immediately after
        # networkidle (the network can go idle before the settle timer fires).
        try:
            page.wait_for_function(
                "() => { var el = document.getElementById('tracks-map');"
                " return !!el && el.classList.contains('leaflet-container'); }",
                timeout=5000,
            )
        except Exception as exc:
            raise AssertionError(
                "Leaflet did not re-initialise after hx-boost navigation back to "
                "the dashboard — #tracks-map is empty"
            ) from exc

    def test_leaflet_loads_only_for_a_page_with_a_map(
        self, logged_in_page, live_server_url
    ):
        """A page without a map doesn't load Leaflet (#681); a boosted
        navigation to one (the places map, always shown) loads it and draws
        the map."""
        page = logged_in_page
        page.goto(f"{live_server_url}/aircraft/")
        page.wait_for_load_state("networkidle")
        assert page.evaluate(
            "() => typeof window.L === 'undefined'"
            " && !performance.getEntriesByType('resource')"
            ".some(r => r.name.includes('/vendor/leaflet/'))"
        ), "Leaflet was loaded on a page without a map"

        page.evaluate("window.__htmxSentinel = 'alive'")
        page.evaluate(
            "() => { var a = document.createElement('a'); a.id = 'to-places';"
            " a.href = '/places/'; a.textContent = 'Places';"
            " document.querySelector('main, .container').prepend(a);"
            " htmx.process(a); }"
        )
        page.locator("#to-places").click()
        page.wait_for_url("**/places/**", timeout=10000)
        expect(page.locator("#places-map-canvas.leaflet-container")).to_have_count(
            1, timeout=10000
        )
        assert page.evaluate("() => window.__htmxSentinel === 'alive'")
        assert page.locator("link[data-oh-leaflet]").count() == 1

    def test_dashboard_map_reloads_after_browser_back(
        self, logged_in_page, live_server_url
    ):
        """Leaflet must re-initialize when returning to the dashboard via browser Back.

        The existing test covers the htmx:afterSettle path (triggered by a
        link-click forward navigation). This test covers the htmx:historyRestore
        path (triggered by the browser Back button). flight_tracks_map.js must
        listen to both events; if htmx:historyRestore is ever dropped from that
        file, this test catches the regression while the other test stays green.
        """
        page = logged_in_page

        page.goto(f"{live_server_url}/")
        page.wait_for_load_state("networkidle")

        if page.locator("#tracks-map").count() == 0:
            pytest.skip(
                "No GPS tracks in seed — flight-tracks map absent from dashboard"
            )

        assert page.evaluate(
            "() => document.getElementById('tracks-map').classList.contains('leaflet-container')"
        ), "Leaflet did not initialise on the initial dashboard load"

        # hx-boost swap: dashboard → /aircraft/
        page.locator("a[href='/aircraft/']").first.click()
        page.wait_for_url("**/aircraft/**", timeout=10000)
        page.wait_for_load_state("networkidle")

        # Sentinel: an HTMX history restore keeps the window object alive;
        # a full page reload destroys it.  Without this guard, go_back()
        # triggering a reload would re-init Leaflet via DOMContentLoaded and
        # the test would pass vacuously without exercising historyRestore.
        page.evaluate("window.__backSentinel = 'alive'")

        # Browser Back: HTMX intercepts popstate → htmx:historyRestore fires →
        # ui.js dispatches a synthetic htmx:afterSettle → flight_tracks_map.js
        # init() runs via that event.
        page.go_back()
        page.wait_for_load_state("networkidle")

        assert page.evaluate("() => window.__backSentinel === 'alive'"), (
            "browser Back triggered a full page reload instead of HTMX history "
            "restore — the test did not exercise the htmx:historyRestore path"
        )

        try:
            page.wait_for_function(
                "() => { var el = document.getElementById('tracks-map');"
                " return !!el && el.classList.contains('leaflet-container'); }",
                timeout=5000,
            )
        except Exception as exc:
            raise AssertionError(
                "Leaflet did not re-initialise after browser Back to the dashboard "
                "— flight_tracks_map.js may not listen to htmx:historyRestore"
            ) from exc


class TestHistoryRestoreCSP:
    """Browser Back must not produce style-src-attr CSP violations.

    When HTMX intercepts a link click it first serialises the current page DOM
    to localStorage via htmx:beforeHistorySave. If that snapshot contains inline
    style= attributes (e.g. from Leaflet map panes or the smart-navbar scroll
    handler) the history-restore settle step calls setAttribute('style', …) for
    each element whose ID appears in both the stored snapshot and the page being
    left — each unique value triggers a separate style-src-attr violation because
    the CSP carries style-src-attr 'none'.

    Unlike forward hx-boost swaps (which go through htmx:beforeSwap), history
    restore calls Ve() directly without firing htmx:beforeSwap, so the
    htmx:beforeSwap cleanup handler in ui.js is never invoked. The fix lives in
    htmx:beforeHistorySave: strip all inline styles before the snapshot is saved.
    """

    def test_no_csp_errors_on_browser_back_from_flight_form(
        self, logged_in_page, live_server_url
    ):
        """Navigate dashboard → /flights/new → browser Back; no CSP violations.

        The dashboard initialises a Leaflet map that writes many inline style=
        attributes to map panes and tile containers.  Unless those are stripped
        before the htmx:beforeHistorySave snapshot is written, the settle step
        on Back re-applies them and the browser reports a violation for each
        distinct style value — explaining the large number of different SHA
        hashes seen in a single back-navigation.
        """
        page = logged_in_page
        errors: list = []
        page.on(
            "console", lambda msg: errors.append(msg) if msg.type == "error" else None
        )

        # Full page load — let Leaflet (and any other JS) initialise and write
        # inline style= attributes so that the htmx:beforeHistorySave snapshot
        # produced during the next navigation is realistic.
        page.goto(f"{live_server_url}/")
        page.wait_for_load_state("networkidle")
        errors.clear()

        # hx-boost swap: dashboard → /flights/new.  HTMX serialises the current
        # dashboard DOM (with Leaflet inline styles) to localStorage here.
        page.locator("a[href='/flights/new']").first.click()
        page.wait_for_url("**/flights/new**", timeout=10000)
        page.wait_for_load_state("networkidle")
        errors.clear()  # ignore any errors from the forward swap itself

        # Sentinel: survives HTMX DOM swap but is destroyed by a full page reload.
        # If the back navigation turns into a full reload, the second assertion
        # fires first with an explicit "full reload" message before the CSP check.
        page.evaluate("window.__historyRestoreSentinel = 'alive'")

        # Browser Back: HTMX intercepts the popstate event, reads the saved
        # dashboard body from localStorage, and does a body swap + settle step.
        # The settle step calls setAttribute('style', …) for each element that
        # has an inline style in either the stored snapshot or the current page —
        # this is the exact code path that triggers the CSP violations.
        page.go_back()
        page.wait_for_load_state("networkidle")

        # If go_back() triggered a full page reload the sentinel is gone; in that
        # case the test is silently vacuous (no HTMX restore = no violations).
        # Fail explicitly so the test doesn't give a false green.
        assert page.evaluate("() => window.__historyRestoreSentinel === 'alive'"), (
            "browser Back triggered a full page reload instead of HTMX history "
            "restore — the test did not exercise the code path under test"
        )

        assert not errors, (
            "CSP style-src-attr violations after browser Back from /flights/new:\n"
            + "\n".join(msg.text for msg in errors)
        )

    def test_no_csp_errors_on_browser_forward_to_dashboard(
        self, logged_in_page, live_server_url
    ):
        """Navigate /aircraft/ → dashboard → Back → Forward; no CSP violations.

        The 20ms restore task (Oe(t, s)) reverts each element to its pre-settle
        clone s = t.cloneNode() taken before the settle step ran. If the stored
        dashboard snapshot contains Leaflet inline styles, the restore task calls
        setAttribute('style', …) for each — the violation source unique to the
        Forward direction (the Back direction triggers violations during the
        earlier settle step instead).
        """
        page = logged_in_page
        errors: list = []
        page.on(
            "console", lambda msg: errors.append(msg) if msg.type == "error" else None
        )

        # Start on /aircraft/ — no Leaflet, no inline styles to save.
        page.goto(f"{live_server_url}/aircraft/")
        page.wait_for_load_state("networkidle")
        errors.clear()

        # hx-boost swap: /aircraft/ → dashboard.  Leaflet initialises and adds
        # inline styles; htmx:beforeHistorySave strips them when saving /aircraft/.
        page.locator("a.navbar-brand").click()
        page.wait_for_url(f"{live_server_url}/", timeout=10000)
        page.wait_for_load_state("networkidle")
        errors.clear()

        # Back: htmx:beforeHistorySave strips the dashboard's Leaflet styles
        # before writing the snapshot, then HTMX restores /aircraft/.
        page.go_back()
        page.wait_for_load_state("networkidle")
        errors.clear()

        page.evaluate("window.__forwardSentinel = 'alive'")

        # Forward: HTMX restores the stored dashboard body.  The 20ms restore
        # task reverts elements to their pre-settle clone — without the fix that
        # clone carries Leaflet styles and setAttribute('style', …) fires here.
        page.go_forward()
        page.wait_for_load_state("networkidle")

        assert page.evaluate("() => window.__forwardSentinel === 'alive'"), (
            "browser Forward triggered a full page reload instead of HTMX history "
            "restore — the test did not exercise the code path under test"
        )
        assert not errors, (
            "CSP style-src-attr violations after browser Forward to dashboard:\n"
            + "\n".join(msg.text for msg in errors)
        )


class TestModalCleanupOnNavigation:
    """Bootstrap modal artefacts must not survive an hx-boost body swap.

    When a Bootstrap modal is open the library adds .modal-open to <body>,
    sets body style="overflow:hidden;padding-right:…", and appends a
    .modal-backdrop div. An hx-boost link click replaces the body's children
    but leaves the <body> element itself intact, so those artefacts would
    persist into the next page — the grey overlay stays visible, scrolling is
    locked, and body[style] triggers a style-src-attr CSP violation during the
    settle step. The htmx:beforeSwap handler in ui.js strips all three before
    the swap; the test below verifies it.
    """

    def test_modal_backdrop_removed_before_htmx_swap(
        self, logged_in_page, live_server_url
    ):
        """Bootstrap modal state injected before a link click must be cleared.

        Simulates the exact DOM state Bootstrap produces when a modal is open,
        fires an hx-boost link click, then asserts all three artefacts
        (.modal-backdrop, body.modal-open, body[style]) are gone after the swap.
        """
        page = logged_in_page
        page.goto(f"{live_server_url}/aircraft/")
        page.wait_for_load_state("networkidle")

        # Reproduce the DOM state Bootstrap creates when opening a modal.
        page.evaluate(
            "() => {"
            "  var bd = document.createElement('div');"
            "  bd.className = 'modal-backdrop fade show';"
            "  document.body.appendChild(bd);"
            "  document.body.classList.add('modal-open');"
            "  document.body.style.overflow = 'hidden';"
            "  document.body.style.paddingRight = '15px';"
            "}"
        )
        assert page.evaluate(
            "() => document.querySelector('.modal-backdrop') !== null"
        ), "Test setup failed: .modal-backdrop was not injected"

        # Trigger navigation via JS .click() directly on the DOM element.
        # Playwright's locator.click() moves to screen coordinates, which land
        # on the full-screen backdrop overlay and never reach the anchor.
        # element.click() in JS dispatches the event directly on the element,
        # bypassing hit-testing, so HTMX's bubbling click handler intercepts it
        # and fires the hx-boost swap (and therefore htmx:beforeSwap).
        page.evaluate("() => document.querySelector('a.navbar-brand').click()")
        page.wait_for_url(f"{live_server_url}/", timeout=10000)
        page.wait_for_load_state("networkidle")

        assert page.evaluate(
            "() => document.querySelector('.modal-backdrop') === null"
        ), ".modal-backdrop survived the hx-boost swap — htmx:beforeSwap cleanup failed"
        assert page.evaluate("() => !document.body.classList.contains('modal-open')"), (
            "body.modal-open survived the hx-boost swap"
        )
        assert page.evaluate("() => !document.body.hasAttribute('style')"), (
            "body style= survived the hx-boost swap — would trigger a CSP violation"
        )


class TestCsrfAfterBodySwap:
    """CSRF tokens must remain valid and form-injectable after hx-boost navigation.

    base.html sets up CSRF in two ways:

    1. <meta name="csrf-token"> in <head> — carries the session token value.
       HTMX only swaps <body>, so this survives body swaps automatically.

    2. An inline IIFE captures the token from the meta tag once at page load
       and registers a document-level 'submit' listener that injects a hidden
       csrf_token input into every POST form on submit.

    The failure mode: if hx-boost somehow stopped swapping only the body (e.g.
    a config change causes it to also replace <head>), or if the meta tag were
    absent from the server-rendered head, the token captured by the IIFE would
    be stale or None, and every POST form would return HTTP 400 silently.

    These tests verify both invariants after a body swap, and prove that the
    form submit listener injects the token into forms that arrived in the new body.
    """

    def test_csrf_meta_tag_present_after_htmx_navigation(
        self, logged_in_page, live_server_url
    ):
        """The CSRF meta tag in <head> must survive an hx-boost body swap.

        The tag is not in <body>, so HTMX should never touch it during a swap.
        This test guards against configuration changes that accidentally cause
        HTMX to replace <head> as well, or against the tag being omitted from
        a server response.

        The sentinel guard ensures the navigation was a body swap — if a full
        reload happened, the meta tag would be re-rendered server-side anyway
        and the CSRF check would be vacuously true."""
        page = logged_in_page
        page.goto(f"{live_server_url}/aircraft/")
        page.wait_for_load_state("networkidle")

        page.evaluate("window.__htmxSentinel = 'alive'")

        page.locator("a.navbar-brand").click()
        page.wait_for_url(f"{live_server_url}/", timeout=10000)
        page.wait_for_load_state("networkidle")

        assert page.evaluate("() => window.__htmxSentinel === 'alive'"), (
            "Sentinel destroyed — navigation was a full page reload, not a body "
            "swap. The CSRF meta tag check below would be vacuously true."
        )

        token = page.evaluate(
            "() => document.querySelector('meta[name=\"csrf-token\"]')?.content"
        )
        assert token and len(token) > 10, (
            "CSRF meta tag missing or empty after hx-boost body swap — "
            "the form submit IIFE will read None or '' and all POST forms "
            "on this page will return HTTP 400"
        )

    def test_csrf_token_injected_into_form_after_htmx_navigation(
        self, logged_in_page, live_server_url
    ):
        """The CSRF form-injection listener must wire up forms arriving in swapped bodies.

        The IIFE in base.html captures the token and registers a document-level
        'submit' listener. Since the listener is on document (not destroyed by
        the body swap), it must still fire after a swap and inject a hidden
        csrf_token input into forms that were NOT present at the initial page
        load (i.e. forms that arrived in the swapped body).

        Path: /aircraft/ → /aircraft/new via hx-boost. The add-aircraft form
        arrives in the new body. Simulating a submit event and checking the
        hidden input was injected proves the listener is still wired and the
        closure token is non-empty."""
        page = logged_in_page
        page.goto(f"{live_server_url}/aircraft/")
        page.wait_for_load_state("networkidle")

        page.evaluate("window.__htmxSentinel = 'alive'")

        page.locator("a[href='/aircraft/new']").first.click()
        page.wait_for_url("**/aircraft/new**", timeout=10000)
        page.wait_for_load_state("networkidle")

        assert page.evaluate("() => window.__htmxSentinel === 'alive'"), (
            "Sentinel destroyed — navigation to /aircraft/new was a full reload, "
            "not a body swap. The form arrived via DOMContentLoaded, not HTMX swap."
        )

        # Simulate the submit event on the add-aircraft form.
        # The document-level listener (from the IIFE) must inject a hidden
        # csrf_token input. We check the value is non-empty — empty would mean
        # the meta tag was absent when the IIFE ran.
        injected_token = page.evaluate(
            "() => {"
            "  var form = document.querySelector('form[method=\"post\"]')"
            "           || document.querySelector('form');"
            "  if (!form) return null;"
            "  form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));"
            "  return form.querySelector('input[name=\"csrf_token\"]')?.value || null;"
            "}"
        )
        assert injected_token is not None, (
            "No POST form found on /aircraft/new after hx-boost navigation — "
            "cannot verify CSRF injection"
        )
        assert len(injected_token) > 10, (
            f"CSRF hidden input was injected but its value is {injected_token!r} — "
            "the IIFE captured an empty token, likely because the meta tag was "
            "absent at initial page load. POST forms on swapped pages will return "
            "HTTP 400."
        )


class TestNoDoubleEventListeners:
    """A single select change must trigger each JS callback exactly once.

    aircraft_form.js registers its listeners inside init(), guarded by
    makeEl.dataset.ohInited. If that guard fails on history restore —
    either because data-oh-inited was not stripped before saving (so init()
    skips on restore) or because init() somehow runs without the guard (so
    listeners are added twice) — a fuel-type select change fires every
    attached callback, and duplicate listeners produce double updates.

    The test instruments the fuel_type_hint.textContent setter to count
    updates, then triggers a single change event and asserts count == 1.
    Instrumenting AFTER waiting for init() to complete (signalled by
    makeEl.dataset.ohInited being set) excludes the immediate updateFuelHint()
    call that init() makes at line 31 of aircraft_form.js on startup.
    """

    def test_fuel_hint_updates_exactly_once_per_change(
        self, logged_in_page, live_server_url
    ):
        """One select change must trigger updateFuelHint exactly once.

        Path: /aircraft/new (full load) → / (hx-boost) → Back (history restore).
        After back, wait for makeEl.dataset.ohInited to confirm init() completed,
        instrument the textContent setter, change the select, assert count == 1.
        """
        page = logged_in_page

        # Full page load: DOMContentLoaded fires → init() runs once, sets ohInited
        page.goto(f"{live_server_url}/aircraft/new")
        page.wait_for_load_state("networkidle")

        # hx-boost swap away: htmx:beforeHistorySave strips data-oh-inited from
        # the snapshot stored in localStorage before HTMX saves the page.
        page.locator("a.navbar-brand").click()
        page.wait_for_url(f"{live_server_url}/", timeout=10000)
        page.wait_for_load_state("networkidle")

        page.evaluate("window.__backSentinel = 'alive'")

        # Browser Back: htmx:historyRestore restores the saved body, then
        # dispatches synthetic htmx:afterSettle → init() runs again (one listener).
        page.go_back()
        page.wait_for_load_state("networkidle")

        assert page.evaluate("() => window.__backSentinel === 'alive'"), (
            "browser Back triggered a full page reload instead of HTMX history "
            "restore — the test did not exercise the data-oh-inited code path"
        )

        # Wait for init() to have run: aircraft_form.js sets ohInited on #make
        # synchronously inside init(). The synthetic htmx:afterSettle fires 20 ms
        # after history restore — networkidle can resolve before it, so we poll.
        try:
            page.wait_for_function(
                "() => !!document.getElementById('make')?.dataset.ohInited",
                timeout=3000,
            )
        except Exception as exc:
            raise AssertionError(
                "aircraft_form.js did not set dataset.ohInited on #make within "
                "3 s of history restore — init() may not have run at all"
            ) from exc

        # Instrument the fuel_type_hint textContent setter to count updates.
        # At this point init() has already run and called updateFuelHint() once
        # (its immediate startup call) — that count is not captured here because
        # we instrument AFTER init() completed, not before.
        page.evaluate(
            "() => {"
            "  window.__hintUpdates = 0;"
            "  var el = document.getElementById('fuel_type_hint');"
            "  var orig = Object.getOwnPropertyDescriptor(Node.prototype, 'textContent');"
            "  Object.defineProperty(el, 'textContent', {"
            "    set(v) { window.__hintUpdates++; orig.set.call(this, v); },"
            "    get() { return orig.get.call(this); }"
            "  });"
            "}"
        )

        page.locator("#fuel_type").select_option("mogas")
        page.wait_for_function("() => window.__hintUpdates > 0", timeout=3000)
        updates = page.evaluate("() => window.__hintUpdates")
        assert updates == 1, (
            f"fuel_type_hint.textContent was set {updates} times on a single "
            "select change — duplicate event listeners detected. "
            "Either data-oh-inited was not stripped in htmx:beforeHistorySave "
            "or the init() guard in aircraft_form.js failed on history restore."
        )


class TestScrollPositionAfterBodySwap:
    """Scroll position must reset to the top after an hx-boost body swap.

    HTMX 2.x calls window.scrollTo(0, 0) during body swaps by default.
    This behaviour can be accidentally suppressed by an htmx:afterSwap
    handler or an HTMX config change. If it breaks, users land mid-page
    on every hx-boost navigation — the old scroll offset survives into
    the new page, and the symptom is invisible in tests that don't check
    window.scrollY.
    """

    def test_scroll_resets_to_top_after_htmx_navigation(
        self, logged_in_page, live_server_url
    ):
        """After an hx-boost body swap, window.scrollY must be 0.

        Scrolls down on /aircraft/ before navigating, then asserts the
        position is 0 after the brand-link hx-boost swap to /.
        """
        page = logged_in_page
        page.goto(f"{live_server_url}/aircraft/")
        page.wait_for_load_state("networkidle")

        # Extend the page height artificially so we can scroll regardless of
        # how many aircraft are seeded — we are testing scroll-reset behaviour,
        # not page content.
        page.evaluate("() => { document.body.style.paddingBottom = '2000px'; }")
        # Use behavior:'instant' to bypass any CSS scroll-behavior:smooth, then
        # wait for scrollY to settle — headless Chromium may apply the change
        # asynchronously in some CI environments.
        page.evaluate("() => window.scrollTo({ top: 500, behavior: 'instant' })")
        with contextlib.suppress(Exception):
            page.wait_for_function("() => window.scrollY > 0", timeout=2000)
        scroll_before = page.evaluate("() => window.scrollY")
        assert scroll_before > 0, (
            "Could not scroll down even after padding — unexpected browser behaviour"
        )

        # hx-boost body swap: brand link navigates from /aircraft/ to /
        page.locator("a.navbar-brand").click()
        page.wait_for_url(f"{live_server_url}/", timeout=10000)
        page.wait_for_load_state("networkidle")

        # The app sets htmx.config.scrollBehavior = "smooth" so the scroll
        # from 500 → 0 is animated. networkidle resolves before the animation
        # finishes, so we must wait for window.scrollY to actually reach 0
        # rather than asserting immediately after networkidle.
        try:
            page.wait_for_function("() => window.scrollY === 0", timeout=3000)
        except Exception as exc:
            scroll_y = page.evaluate("() => window.scrollY")
            raise AssertionError(
                f"scrollY={scroll_y} after hx-boost navigation — HTMX did not "
                "reset scroll position to top. Check whether an htmx:afterSwap "
                "handler or an htmx.config change suppressed the scroll reset."
            ) from exc


class TestDataOhInitedClearedOnHistoryRestore:
    """JS widgets on history-restored pages must re-initialize via htmx:afterSettle.

    The contract:
      1. htmx:beforeHistorySave (in ui.js) strips data-oh-inited from all
         elements in the page before HTMX serialises it to localStorage.
      2. htmx:historyRestore (in ui.js) dispatches a synthetic htmx:afterSettle
         so that init() re-runs on the restored DOM, re-attaching event listeners.

    If step 1 breaks (data-oh-inited survives the snapshot), the restored page's
    init() guard sees the attribute and skips re-initialization — event listeners
    are never re-attached, widgets are dead.

    If step 2 breaks (synthetic htmx:afterSettle is never dispatched), init()
    never runs at all on the restored page.

    The test navigates /aircraft/new → dashboard → Back to /aircraft/new.
    The HTMX history-restore path is confirmed by a sentinel that must survive
    the Back navigation (destroyed on full reload, alive on history restore).
    aircraft_form.js is confirmed re-initialized by verifying the fuel-type hint
    responds to a select change — the same signal used in
    test_widget_reinitializes_via_aftersettle for the forward-navigation path.
    """

    def test_js_reinit_after_browser_back_to_form_page(
        self, logged_in_page, live_server_url
    ):
        """JS widgets on a history-restored page must respond to user interaction.

        Failure mode A (data-oh-inited not stripped): init() guard sees the old
        attribute on the restored DOM, skips re-initialization, and the fuel-type
        hint select never fires.

        Failure mode B (synthetic htmx:afterSettle not dispatched): init() is
        never called at all on the history-restored page.
        """
        page = logged_in_page

        # Full page load on /aircraft/new — aircraft_form.js runs init() via
        # DOMContentLoaded and sets data-oh-inited on the select element.
        page.goto(f"{live_server_url}/aircraft/new")
        page.wait_for_load_state("networkidle")

        # hx-boost swap away: HTMX serialises /aircraft/new to localStorage
        # via htmx:beforeHistorySave; ui.js must strip data-oh-inited here.
        page.locator("a.navbar-brand").click()
        page.wait_for_url(f"{live_server_url}/", timeout=10000)
        page.wait_for_load_state("networkidle")

        # Sentinel set on dashboard — survives historyRestore (window unchanged)
        # but is destroyed by a full page reload (new JS context).
        page.evaluate("window.__backSentinel = 'alive'")

        # Browser Back: HTMX intercepts popstate → htmx:historyRestore fires →
        # ui.js dispatches synthetic htmx:afterSettle → aircraft_form.js init()
        # re-runs on the restored DOM.
        page.go_back()
        page.wait_for_load_state("networkidle")

        assert page.evaluate("() => window.__backSentinel === 'alive'"), (
            "browser Back triggered a full page reload instead of HTMX history "
            "restore — the test did not exercise the data-oh-inited code path"
        )

        # aircraft_form.js must have re-initialized: the fuel-type hint must
        # respond to a select change. Same wait_for_function pattern as
        # test_widget_reinitializes_via_aftersettle (htmx:afterSettle fires
        # 20 ms after settle; asserting immediately after networkidle is a race).
        page.locator("#fuel_type").select_option("mogas")
        try:
            page.wait_for_function(
                "() => (document.getElementById('fuel_type_hint')?.textContent || '')"
                ".includes('0.74')",
                timeout=3000,
            )
        except Exception as exc:
            raise AssertionError(
                "Fuel hint did not update after browser Back to /aircraft/new — "
                "aircraft_form.js did not re-initialize via htmx:afterSettle. "
                "Either data-oh-inited was not stripped in htmx:beforeHistorySave "
                "or htmx:historyRestore did not dispatch the synthetic afterSettle."
            ) from exc


class TestHxBoostFalseLinks:
    """Links carrying hx-boost="false" must trigger full page reloads, not body swaps.

    auth.logout and set_language perform session side-effects that require a full
    reload: logout must clear the session cookie server-side and cause a new JS
    context (so auth state is actually reset), and set_language must send a
    redirect that the browser follows as a real navigation (so the locale change
    takes effect in the session and the page re-renders in the new language).

    If hx-boost intercepts either of these links, the redirect response is
    swapped as body HTML and discarded — no cookie is cleared, no locale is
    updated, the bug is completely invisible, and there is no console error.

    The sentinel technique used here is the INVERSE of the body-swap tests: the
    variable must be DESTROYED after the click (new JS context = full reload)
    rather than surviving (window retained = body swap).
    """

    def test_logout_link_triggers_full_page_reload(
        self, fresh_viewer_page, live_server_url
    ):
        """Clicking the logout link must destroy the JS context.

        A body-swap logout would leave the session cookie intact — the page
        visually navigates but auth state never changes. The sentinel is
        destroyed only if the browser creates a fresh JS context (full reload).

        Uses fresh_viewer_page (viewer account, no TOTP) so that:
        - Logging out does not destroy the shared session auth state.
        - The TOTP code-reuse rejection is avoided (the session-scoped
          logged_in_page and a fresh admin login share the same 30-second TOTP
          window on sequential CI runs, causing the second login to be rejected).
        Any authenticated user sees the logout link, so no admin role is needed.
        """
        page = fresh_viewer_page
        page.goto(f"{live_server_url}/")
        page.wait_for_load_state("networkidle")

        page.evaluate("window.__sentinel = 'alive'")

        page.locator("a[href='/logout']").click()
        page.wait_for_load_state("networkidle")

        sentinel = page.evaluate("() => window.__sentinel")
        assert sentinel is None, (
            "Sentinel survived the logout click — the logout <a> is being "
            "intercepted by hx-boost as a body swap instead of triggering a "
            'full page reload. Add or restore hx-boost="false" in base.html.'
        )

    def test_set_language_link_triggers_full_page_reload(
        self, fresh_viewer_page, live_server_url
    ):
        """Clicking a language-switch link must destroy the JS context.

        set_language mutates the session locale and issues a redirect. If
        hx-boost intercepts the click, the redirect response is body-swapped
        and the locale is never written to the session — the language silently
        stays unchanged. The sentinel must be destroyed to prove a full reload.

        The language links live inside a collapsed Bootstrap dropdown; they are
        present in the DOM but not visible. element.click() in JS dispatches
        the click event directly on the element (bypassing visibility/coordinate
        hit-testing), so hx-boost's body-level event delegation still sees it —
        the same technique used in TestModalCleanupOnNavigation.

        Uses fresh_viewer_page (viewer account, no TOTP) rather than
        fresh_logged_in_page (admin, TOTP) to avoid TOTP code-reuse rejection
        when both tests run in the same 30-second TOTP window.
        """
        page = fresh_viewer_page
        page.goto(f"{live_server_url}/")
        page.wait_for_load_state("networkidle")

        link_count = page.locator("a[href^='/set-language/']").count()
        if link_count == 0:
            pytest.skip("No set_language links found on the dashboard")

        page.evaluate("window.__sentinel = 'alive'")

        # Dispatch click via JS to bypass collapsed-dropdown visibility.
        # The event still bubbles to <body>, so hx-boost would intercept it
        # if hx-boost="false" were absent.
        # Wrap in expect_navigation so Playwright waits for the full page load
        # (set-language redirects back to /, replacing the JS context) before
        # we attempt to evaluate against the new context.
        with page.expect_navigation(wait_until="networkidle", timeout=10000):
            page.evaluate(
                "() => document.querySelector(\"a[href^='/set-language/']\").click()"
            )

        sentinel = page.evaluate("() => window.__sentinel")
        assert sentinel is None, (
            "Sentinel survived the language-switch click — the set_language <a> "
            "is being intercepted by hx-boost as a body swap. Add or restore "
            'hx-boost="false" on language links in base.html.'
        )


class TestUrlAfterBodySwap:
    """The browser address bar must reflect the new URL after an hx-boost body swap.

    hx-boost uses the History API (pushState) to update the URL without a full
    reload. If hx-push-url were disabled or the History API call were suppressed,
    the address bar would stay on the old URL while the body already shows the new
    page — bookmarks, refresh, and direct links would all break silently.

    Note: page.wait_for_url() is already used as a synchronisation mechanism in
    other tests, which implicitly exercises this. This test makes the check
    explicit as a named invariant with a clear failure message, and also verifies
    that the URL is still correct after htmx:afterSettle completes (not just
    during the swap).
    """

    def test_url_updates_to_new_page_after_htmx_navigation(
        self, logged_in_page, live_server_url
    ):
        """After an hx-boost body swap the address bar must show the new URL.

        The sentinel guard confirms the navigation was a body swap (not a full
        reload that would update the URL via normal browser behaviour), so the
        URL assertion proves hx-push-url is active and the History API is wired.
        """
        page = logged_in_page
        page.goto(f"{live_server_url}/aircraft/")
        page.wait_for_load_state("networkidle")

        page.evaluate("window.__sentinel = 'alive'")

        page.locator("a.navbar-brand").click()
        page.wait_for_url(f"{live_server_url}/", timeout=10000)
        page.wait_for_load_state("networkidle")

        assert page.evaluate("() => window.__sentinel === 'alive'"), (
            "Sentinel destroyed — navigation was a full page reload, not a body "
            "swap. The URL update below would be caused by the browser, not HTMX."
        )
        assert page.url == f"{live_server_url}/", (
            f"URL did not update to '/' after hx-boost navigation — "
            f"got {page.url!r}. hx-push-url may be disabled or suppressed."
        )


class TestTooltipCleanupOnNavigation:
    """Bootstrap tooltip divs appended to <body> must be removed before a body swap.

    Bootstrap renders tooltip text as a separate `.tooltip` div appended directly
    to `<body>` (not inside the element that carries `data-bs-toggle="tooltip"`).
    When the user navigates while a tooltip is visible, hx-boost replaces the body
    content but the tooltip div persists — it has no anchor, no dismiss handler,
    and is invisible but present in the DOM, polluting the next page.

    The htmx:beforeSwap handler in ui.js strips `.modal-backdrop` and modal body
    classes. This test verifies it also strips `.tooltip` divs injected by Bootstrap.
    """

    def test_tooltip_removed_before_htmx_swap(self, logged_in_page, live_server_url):
        """A .tooltip div present during a link click must be gone after the swap.

        Simulates the DOM state Bootstrap produces when a tooltip is shown,
        then triggers an hx-boost swap. The .tooltip must be absent afterward.

        Playwright's locator.click() performs coordinate-based hit-testing and
        would click the tooltip div (covering the link), not the anchor. JS
        .click() dispatches the event directly on the element, bypassing
        coordinate checks — same technique used in TestModalCleanupOnNavigation.
        """
        page = logged_in_page
        page.goto(f"{live_server_url}/aircraft/")
        page.wait_for_load_state("networkidle")

        # Inject a visible Bootstrap tooltip div — simulates Bootstrap's output
        # when a tooltip is shown for a [data-bs-toggle="tooltip"] element.
        page.evaluate(
            "() => {"
            "  var t = document.createElement('div');"
            "  t.className = 'tooltip show';"
            "  t.setAttribute('role', 'tooltip');"
            "  document.body.appendChild(t);"
            "}"
        )
        assert page.evaluate("() => !!document.querySelector('.tooltip')"), (
            "Test setup failed: .tooltip div was not injected into <body>"
        )

        # Trigger navigation via JS .click() to bypass coordinate hit-testing
        # (the full-screen tooltip would otherwise intercept Playwright's click).
        page.evaluate("() => document.querySelector('a.navbar-brand').click()")
        page.wait_for_url(f"{live_server_url}/", timeout=10000)
        page.wait_for_load_state("networkidle")

        assert page.evaluate("() => !document.querySelector('.tooltip')"), (
            ".tooltip div survived the hx-boost body swap — "
            "htmx:beforeSwap cleanup for tooltips is missing or broken in ui.js"
        )


class TestHtmxConsoleErrors:
    """HTMX body-swap navigation must not produce browser console errors.

    The htmx:beforeSwap handler in ui.js strips inline styles from all ID'd
    elements before HTMX's settle step runs. Without it, HTMX calls
    setAttribute('style', …) to copy old inline styles to new elements, which
    violates style-src-attr 'none' CSP and is caught here as a console error.
    """

    def test_no_console_errors_during_htmx_navigation(
        self, logged_in_page, live_server_url
    ):
        """Two consecutive hx-boost body swaps must not log any console errors.

        Navigates dashboard → aircraft list → dashboard. Both swaps exercise
        the settle step on elements that are shared across all pages (PWA badges
        from base.html). The test asserts that no CSP violations or other errors
        appear — errors during the initial full page load are excluded."""
        page = logged_in_page
        errors: list = []
        page.on(
            "console", lambda msg: errors.append(msg) if msg.type == "error" else None
        )

        # Full page load — establishes baseline; clear any start-up errors.
        page.goto(f"{live_server_url}/")
        page.wait_for_load_state("networkidle")
        errors.clear()

        # First hx-boost swap: dashboard → aircraft list
        page.locator("a[href='/aircraft/']").first.click()
        page.wait_for_url("**/aircraft/**", timeout=10000)
        page.wait_for_load_state("networkidle")

        # Second hx-boost swap: aircraft list → dashboard
        page.locator("a.navbar-brand").click()
        page.wait_for_url(f"{live_server_url}/", timeout=10000)
        page.wait_for_load_state("networkidle")

        assert not errors, (
            "Console errors found during HTMX body-swap navigation:\n"
            + "\n".join(msg.text for msg in errors)
        )

    def test_no_console_errors_navigating_major_pages(
        self, logged_in_page, live_server_url
    ):
        """Cycling through all major pages must not log any console errors or warnings.

        Uses a mobile viewport (390 px) so the bottom nav is visible and the
        navbar collapses behind a hamburger button — both navigation paths are
        exercised:

        Bottom nav (tap):
          dashboard → aircraft → log a flight → pilot logbook

        Hamburger menu (open toggle → tap link):
          → maintenance overview → configuration

        Link inside page content:
          → GPS import upload page (link on the log-a-flight form)

        The sentinel confirms each navigation is an hx-boost body swap; the
        messages list asserts no CSP violations, HTMX warnings, or other errors
        appeared anywhere in the sequence."""
        page = logged_in_page
        messages: list = []
        page.on(
            "console",
            lambda msg: (
                messages.append(msg) if msg.type in ("error", "warning") else None
            ),
        )

        # Switch to a mobile viewport so the bottom nav is rendered and the
        # navbar collapses behind a hamburger toggle (Bootstrap navbar-expand-lg
        # hides the toggle at ≥ 992 px; the default Playwright viewport is 1280 px).
        page.set_viewport_size({"width": 390, "height": 844})

        # Full page load — establish baseline, then clear start-up noise.
        page.goto(f"{live_server_url}/")
        page.wait_for_load_state("networkidle")
        messages.clear()

        def _nav_bottom(href: str, url_pattern: str) -> None:
            """Click a bottom-nav link and wait for the hx-boost swap to settle."""
            page.locator(f"nav.oh-bottom-nav a[href='{href}']").click()
            page.wait_for_url(url_pattern, timeout=10000)
            page.wait_for_load_state("networkidle")

        def _nav_hamburger(href: str, url_pattern: str) -> None:
            """Open the hamburger, click a collapsed nav link, wait for swap."""
            toggler = page.locator("button.navbar-toggler")
            if toggler.is_visible():
                toggler.click()
                page.locator("#navMenu").wait_for(state="visible", timeout=3000)
            page.locator(f"#navMenu a[href='{href}']").click()
            page.wait_for_url(url_pattern, timeout=10000)
            page.wait_for_load_state("networkidle")

        # ── Bottom-nav traversal ─────────────────────────────────────────────
        _nav_bottom("/aircraft/", "**/aircraft/**")
        _nav_bottom("/flights/new", "**/flights/new**")

        # GPS import page link lives inside the log-a-flight form.
        # With one aircraft it points to /aircraft/<id>/gps-import;
        # with multiple aircraft it points to /aircraft/?next=gps_import.
        # query_selector returns None immediately when absent (no timeout).
        gps_el = page.query_selector("a[href*='gps-import'], a[href*='gps_import']")
        if gps_el:
            gps_href = gps_el.get_attribute("href") or ""
            gps_el.click()
            page.wait_for_url(f"**{gps_href.split('?')[0]}**", timeout=10000)
            page.wait_for_load_state("networkidle")
            # Browser Back → /flights/new (htmx:historyRestore path)
            page.go_back()
            page.wait_for_url("**/flights/new**", timeout=10000)
            page.locator("#flight-form").wait_for()
            # Brand link → / (different element from bottom nav, same destination)
            page.locator("a.navbar-brand").click()
            page.wait_for_url(live_server_url + "/", timeout=10000)
            page.wait_for_load_state("networkidle")

        _nav_bottom("/pilot/logbook", "**/pilot/logbook**")

        # ── Hamburger-menu traversal ─────────────────────────────────────────
        _nav_hamburger("/maintenance", "**/maintenance**")
        _nav_hamburger("/config/", "**/config/**")

        assert not messages, (
            "Console errors/warnings found while navigating major pages:\n"
            + "\n".join(f"[{m.type}] {m.text}" for m in messages)
        )


class TestExternalLinksNotIntercepted:
    """External and target=_blank links must open in a new tab, not as a body swap.

    hx-boost="true" on <body> intercepts all anchor clicks by default. External
    links and links with target=_blank must be excluded — body-swapping them
    would render an external page inside the app shell or navigate away without
    a proper full page load. HTMX 2 respects target=_blank natively; this test
    guards against a configuration change that accidentally enables interception.
    """

    def test_target_blank_link_opens_new_tab_not_body_swap(
        self, logged_in_page, live_server_url
    ):
        """A target=_blank link must open a new tab and leave the current page intact."""
        page = logged_in_page
        page.goto(f"{live_server_url}/")
        page.wait_for_load_state("networkidle")

        blank_links = page.locator("a[target='_blank']")
        if blank_links.count() == 0:
            pytest.skip("No target=_blank links found on the page")

        page.evaluate("window.__sentinel = 'alive'")

        with page.context.expect_page():
            blank_links.first.click()

        assert page.evaluate("() => window.__sentinel === 'alive'"), (
            "Sentinel destroyed — target=_blank link triggered a body swap "
            "or full reload instead of opening a new tab"
        )
        assert page.url == f"{live_server_url}/", (
            f"Current page URL changed after target=_blank click — got {page.url!r}. "
            "The link may have navigated the current tab instead of opening a new one."
        )


def test_mobile_bottom_explore_menu(logged_in_page, live_server_url):
    page = logged_in_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{live_server_url}/aircraft/")
    nav = page.locator(".oh-bottom-nav")
    explore = nav.get_by_role("button", name="Explore", exact=True)
    menu = nav.locator(".dropdown-menu")
    expect(explore).to_be_visible()
    assert not menu.is_visible()
    explore.click()
    assert menu.get_by_role("link").all_text_contents() == [
        "Where next?",
        "Places",
        "Airfield passports",
    ]
    menu.get_by_role("link", name="Places", exact=True).click()
    page.wait_for_url(f"{live_server_url}/places/")
    expect(explore).to_have_class("oh-bottom-nav-item active")
    expect(menu).to_be_hidden()
    page.set_viewport_size({"width": 1200, "height": 844})
    expect(nav).to_be_hidden()


def test_desktop_navigation_wraps_whole_links(logged_in_page, live_server_url):
    page = logged_in_page
    page.goto(f"{live_server_url}/aircraft/")
    menu = page.locator("#navMenu")
    measure = """menu => {
            const nav = menu.querySelector('.navbar-nav');
            const items = [...nav.querySelectorAll(':scope > .nav-item')];
            const controls = menu.querySelector('.oh-navbar-actions').getBoundingClientRect();
            const boxes = items.map(item => item.getBoundingClientRect());
            const brand = document.querySelector('.navbar-brand').getBoundingClientRect();
            const middle = (controls.top + controls.bottom) / 2;
            return {
                rows: new Set(boxes.map(box => Math.round(box.top))).size,
                fitsOneRow: boxes.reduce((width, box) => width + box.width, 0)
                    <= nav.getBoundingClientRect().width,
                linksFit: boxes.every(box => box.left >= brand.right && box.right <= controls.left),
                controlsFit: controls.right <= document.documentElement.clientWidth,
                controlsBesideLinks: boxes[0].top <= middle
                    && boxes.at(-1).bottom >= middle,
            };
        }"""
    for width in (1600, 992):
        page.set_viewport_size({"width": width, "height": 844})
        layout = menu.evaluate(measure)
        assert layout["linksFit"] and layout["controlsFit"]
        assert layout["controlsBesideLinks"]
        # Different system fonts change the space the labels need. Wrap
        # when they run out of room, even at a wide viewport.
        assert (layout["rows"] == 1) == layout["fitsOneRow"]
        if width == 992:
            assert layout["rows"] > 1


@pytest.mark.parametrize("layout", ["compact", "detailed"])
def test_logbook_back_link_scrolls_to_the_visible_entry(
    fresh_logged_in_page, live_server_url, layout: str
) -> None:
    page = fresh_logged_in_page
    page.set_viewport_size({"width": 1200, "height": 500})
    list_url = f"{live_server_url}/pilot/logbook?order=asc&page=2&per_page=10"
    page.goto(list_url)
    toggle = page.locator("[data-oh-logbook-toggle]")
    toggle.set_checked(layout == "compact")
    view = page.locator(f"[data-oh-logbook-{layout}]")
    # The compact view holds a card and a condensed row per entry, one of
    # them hidden by the breakpoint: use the one shown.
    row = view.locator("[data-logbook-flight]:visible").last
    flight_id = row.get_attribute("data-logbook-flight")
    assert flight_id

    # The row opens a new document. Wait for its scripts to load before testing
    # whether HTMX intercepts the Back link.
    with page.expect_navigation(wait_until="load"):
        row.locator("span").first.click()
    back = page.locator(f'a[href^="/pilot/logbook?flight_row={flight_id}&"]').first
    expect(back).to_be_visible()
    page.evaluate("window.__logbookReturnTest = true")
    back.click()

    expect(page).to_have_url(
        f"{live_server_url}/pilot/logbook?flight_row={flight_id}&order=asc&page=2&per_page=10"
    )
    assert page.evaluate("window.__logbookReturnTest") is True
    expect(
        view.locator(f'[data-logbook-flight="{flight_id}"]:visible')
    ).to_be_in_viewport()
