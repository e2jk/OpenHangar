#!/usr/bin/env python3
"""
Take documentation screenshots of the OpenHangar UI.

Reads docs/screenshots/manifest.yml, drives a headless Chromium browser via
Playwright, and writes PNGs into docs/screenshots/.

Requirements (included in requirements/dev.txt):
    pip install -r requirements/dev.txt
    playwright install chromium

Usage:
    python scripts/take_screenshots.py
    python scripts/take_screenshots.py --base-url http://localhost:5000
    python scripts/take_screenshots.py --id dashboard --id landing  # specific shots only
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

try:
    import pyotp
    import yaml
    from playwright.sync_api import (
        Browser,
        BrowserContext,
        Page,
        sync_playwright,
    )
except ImportError as e:
    print(f"Missing dependency: {e}")
    print("Run:  pip install -r requirements/dev.txt && playwright install chromium")
    sys.exit(1)

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST_PATH = REPO_ROOT / "docs" / "screenshots" / "manifest.yml"
OUTPUT_DIR = REPO_ROOT / "docs" / "screenshots"


# ── Auth ──────────────────────────────────────────────────────────────────────


def _login(page: Page, base_url: str, creds: dict) -> None:
    """Complete the two-step login (credentials → TOTP)."""
    page.goto(f"{base_url}/login")
    page.wait_for_load_state("networkidle")

    page.fill('input[name="email"]', creds["email"])
    page.fill('input[name="password"]', creds["password"])
    page.click('button[type="submit"]')
    page.wait_for_load_state("networkidle")

    # If TOTP step appears, fill in the current code
    if "step=totp" in page.url or page.locator('input[name="totp_code"]').count():
        totp_code = pyotp.TOTP(creds["totp_secret"]).now()
        page.fill('input[name="totp_code"]', totp_code)
        # Entering the last digit submits automatically. Wait for the form to
        # disappear rather than racing that navigation with another submit.
        page.wait_for_function("!document.querySelector('input[name=\"totp_code\"]')")
        page.wait_for_load_state("networkidle")


# ── ID resolution helpers ─────────────────────────────────────────────────────


def _resolve_aircraft_id(page: Page, base_url: str, registration: str) -> str:
    """Return the URL segment of the aircraft with the given registration,
    as linked from /aircraft/: its registration (``/aircraft/OO-PNH``, the
    form the list links now use) or its numeric ID. Aircraft routes accept
    either (AircraftRefConverter), so the result fits every
    ``/aircraft/{aircraft_id}/…`` template."""
    page.goto(f"{base_url}/aircraft/")
    page.wait_for_load_state("networkidle")

    aircraft_id: str | None = page.evaluate(
        """(reg) => {
            const links = document.querySelectorAll('a[href^="/aircraft/"]');
            for (const link of links) {
                const m = link.getAttribute('href').match(/^\\/aircraft\\/([^/?#]+)$/);
                if (!m) continue;
                const segment = decodeURIComponent(m[1]);
                if (/^\\d+$/.test(segment)) {
                    const section = link.closest('tr, .card, li, .aircraft-row')
                                    || link.parentElement;
                    if (section && section.textContent.includes(reg)) return segment;
                } else if (segment.toUpperCase() === reg.toUpperCase()) {
                    return segment;
                }
            }
            return null;
        }""",
        registration,
    )

    if not aircraft_id:
        raise ValueError(
            f"Could not find aircraft with registration {registration!r} on /aircraft/"
        )
    return aircraft_id


def _resolve_reservation_id(
    page: Page, base_url: str, aircraft_id: str, notes_contains: str
) -> str:
    """Return the DB ID of a reservation on this aircraft's calendar whose
    chip title contains `notes_contains` (matched against the reservation's
    notes, shown in the chip's title attribute)."""
    page.goto(f"{base_url}/aircraft/{aircraft_id}/reservations/")
    page.wait_for_load_state("networkidle")

    reservation_id: str | None = page.evaluate(
        """(needle) => {
            const links = document.querySelectorAll('a.res-chip[href*="/reservations/"]');
            for (const link of links) {
                const title = link.getAttribute('title') || '';
                if (!title.includes(needle)) continue;
                const m = link.getAttribute('href').match(/\\/reservations\\/(\\d+)/);
                if (m) return m[1];
            }
            return null;
        }""",
        notes_contains,
    )

    if not reservation_id:
        raise ValueError(
            f"Could not find a reservation containing {notes_contains!r} on "
            f"aircraft {aircraft_id}'s calendar"
        )
    return reservation_id


def _resolve_renter_user_id(page: Page, base_url: str, name_contains: str) -> str:
    """Return the DB user ID of a renter whose row on /config/renters/
    contains `name_contains` (matched against the "Account" link's row)."""
    page.goto(f"{base_url}/config/renters/")
    page.wait_for_load_state("networkidle")

    user_id: str | None = page.evaluate(
        """(needle) => {
            const links = document.querySelectorAll('a[href*="/renters/"][href$="/account"]');
            for (const link of links) {
                const row = link.closest('tr');
                if (row && row.textContent.includes(needle)) {
                    const m = link.getAttribute('href').match(/\\/renters\\/(\\d+)\\/account/);
                    if (m) return m[1];
                }
            }
            return null;
        }""",
        name_contains,
    )

    if not user_id:
        raise ValueError(
            f"Could not find a renter row containing {name_contains!r} on /config/renters/"
        )
    return user_id


def _resolve_passport_id(page: Page, base_url: str, title_prefix: str) -> str:
    """Return the DB ID of the passport on /passports/ whose title starts
    with `title_prefix` (a prefix, so a dated edition's year needn't be
    hard-coded)."""
    page.goto(f"{base_url}/passports/")
    page.wait_for_load_state("networkidle")

    passport_id: str | None = page.evaluate(
        """(prefix) => {
            const links = document.querySelectorAll('a[href^="/passports/"]');
            for (const link of links) {
                const m = link.getAttribute('href').match(/^\\/passports\\/(\\d+)\\/$/);
                if (m && link.textContent.trim().startsWith(prefix)) return m[1];
            }
            return null;
        }""",
        title_prefix,
    )

    if not passport_id:
        raise ValueError(
            f"Could not find a passport titled {title_prefix!r}… on /passports/"
        )
    return passport_id


def _resolve_place_id(page: Page, base_url: str, title: str) -> str:
    """Find a seeded place by its displayed name, without assuming its DB ID."""
    page.goto(f"{base_url}/places/")
    page.wait_for_load_state("networkidle")
    place_id: str | None = page.evaluate(
        r"""(title) => {
            for (const link of document.querySelectorAll('#places-list a')) {
                const match = link.getAttribute('href').match(/^\/places\/(\d+)$/);
                if (match && link.textContent.trim() === title) return match[1];
            }
            return null;
        }""",
        title,
    )
    if not place_id:
        raise ValueError(f"Could not find a place named {title!r} on /places/")
    return place_id


# ── Screenshot ────────────────────────────────────────────────────────────────


def _page_url(page: Page, base_url: str, entry: dict, id_cache: dict[str, str]) -> str:
    """The address of a manifest entry, looking up the ids its template needs."""
    if "url" in entry:
        return base_url + entry["url"]
    elif "url_template" in entry:
        fmt_args: dict[str, str] = {}

        reg = entry.get("resolve_aircraft")
        if reg:
            if reg not in id_cache:
                id_cache[reg] = _resolve_aircraft_id(page, base_url, reg)
            fmt_args["aircraft_id"] = id_cache[reg]

        notes = entry.get("resolve_reservation_notes")
        if notes:
            if "aircraft_id" not in fmt_args:
                raise ValueError(
                    f"resolve_reservation_notes requires resolve_aircraft in "
                    f"entry {entry['id']!r}"
                )
            cache_key = f"{reg}:{notes}"
            if cache_key not in id_cache:
                id_cache[cache_key] = _resolve_reservation_id(
                    page, base_url, fmt_args["aircraft_id"], notes
                )
            fmt_args["reservation_id"] = id_cache[cache_key]

        renter_name = entry.get("resolve_renter_name")
        if renter_name:
            cache_key = f"renter:{renter_name}"
            if cache_key not in id_cache:
                id_cache[cache_key] = _resolve_renter_user_id(
                    page, base_url, renter_name
                )
            fmt_args["renter_user_id"] = id_cache[cache_key]

        passport_title = entry.get("resolve_passport_title")
        if passport_title:
            cache_key = f"passport:{passport_title}"
            if cache_key not in id_cache:
                id_cache[cache_key] = _resolve_passport_id(
                    page, base_url, passport_title
                )
            fmt_args["passport_id"] = id_cache[cache_key]

        place_title = entry.get("resolve_place_title")
        if place_title:
            cache_key = f"place:{place_title}"
            if cache_key not in id_cache:
                id_cache[cache_key] = _resolve_place_id(page, base_url, place_title)
            fmt_args["place_id"] = id_cache[cache_key]

        if not fmt_args:
            raise ValueError(
                f"url_template requires a resolve_aircraft / "
                f"resolve_renter_name / resolve_passport_title / resolve_place_title "
                f"key in entry "
                f"{entry['id']!r}"
            )
        return base_url + entry["url_template"].format(**fmt_args)
    raise ValueError(f"Entry {entry['id']!r} has no 'url' or 'url_template'")


def _take(
    context: BrowserContext,
    base_url: str,
    entry: dict,
    id_cache: dict[str, str],
) -> None:
    page = context.new_page()

    page.goto(_page_url(page, base_url, entry, id_cache))
    page.wait_for_load_state("networkidle")

    # Optional: wait for an additional selector to be visible before shooting
    if "wait_for" in entry:
        page.wait_for_selector(entry["wait_for"])

    out_path = OUTPUT_DIR / entry["output"]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(out_path), full_page=entry.get("full_page", False))
    print(f"  ✓  {entry['id']:30s}  →  docs/screenshots/{entry['output']}")

    page.close()


# ── Main ──────────────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--base-url", default=None, help="Override base URL from manifest"
    )
    parser.add_argument(
        "--id",
        dest="ids",
        action="append",
        metavar="ID",
        help="Only take the screenshot(s) with this id (repeatable)",
    )
    parser.add_argument(
        "--ignore-https-errors",
        action="store_true",
        help="Ignore TLS certificate errors (useful for self-signed dev certs)",
    )
    args = parser.parse_args()

    manifest = yaml.safe_load(MANIFEST_PATH.read_text())
    base_url = (
        args.base_url or manifest.get("base_url", "http://localhost:5000")
    ).rstrip("/")
    auth_configs: dict = manifest.get("auth", {})
    entries: list[dict] = manifest.get("screenshots", [])

    if args.ids:
        entries = [e for e in entries if e["id"] in args.ids]
        if not entries:
            print(f"No screenshots found with id(s): {args.ids}")
            sys.exit(1)

    print(f"Taking {len(entries)} screenshot(s) against {base_url}")

    # Group entries by auth profile so we reuse the same browser context
    # (avoids re-logging in for every screenshot)
    by_auth: dict[str, list[dict]] = {}
    for entry in entries:
        key = entry.get("auth", "none")
        by_auth.setdefault(key, []).append(entry)

    with sync_playwright() as pw:
        browser: Browser = pw.chromium.launch()
        id_cache: dict[str, str] = {}

        for auth_name, group in by_auth.items():
            context = browser.new_context(
                viewport={"width": 1440, "height": 900},
                ignore_https_errors=args.ignore_https_errors,
            )

            # Pre-login once for the whole group
            if auth_name != "none":
                if auth_name not in auth_configs:
                    raise ValueError(
                        f"Auth profile {auth_name!r} not defined in manifest"
                    )
                setup_page = context.new_page()
                _login(setup_page, base_url, auth_configs[auth_name])
                setup_page.close()

            for entry in group:
                _take(context, base_url, entry, id_cache)

            context.close()

        browser.close()

    print(f"\nDone. {len(entries)} screenshot(s) written to docs/screenshots/")


if __name__ == "__main__":
    main()
